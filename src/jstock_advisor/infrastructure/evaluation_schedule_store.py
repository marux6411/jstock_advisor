"""評価の予定の行の永続化の契約と、ローカル実装(Issue #52)。

契約(`EvaluationScheduleStore`)は、Lambda では DynamoDB(`aws/evaluation_schedule_dynamodb.py`)、
ローカル・テストでは本モジュールの `LocalEvaluationScheduleStore` が満たす。

## 済みの印と数の行(MANAGER の判断 #52 issuecomment-7994585332)

`mark_completed()` は、予定の行を「未評価 → 済み」へ 1 回だけ遷移させ、**同じ書込の中で**
数の行(`completed`)を 1 つ増やす。遷移の条件(未評価であること)が成り立たなければ、
どちらも書かない。これで、再試行・重複の配信でも二重には数えない。
`force_complete()` は数を増やさない遷移で、補いの CLI(移し替え)が、評価済みなのに
未評価のまま残った行を片付けるときだけに使う(その後に数の行を数え直して書く)。
"""

from __future__ import annotations

import datetime as dt
import enum
import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

from jstock_advisor.domain.entities.enums import RecommendationType
from jstock_advisor.domain.entities.evaluation_schedule import (
    EvaluationScheduleEntry,
    due_key_upper_bound,
)
from jstock_advisor.infrastructure.collection_store import running_on_lambda

#: ローカルの保存先の file 名。DynamoDB の表名は `resolve_table_name()` で同じ名前から作る。
SCHEDULE_FILE_NAME = "evaluation_schedule.json"

#: 予定の行を書く・済みにするかどうか(template の parameter `EvaluationScheduleWriteEnabled`)。
#: "true" のときだけ、推奨の保存の後に予定の行を書き、評価の保存の後に済みにする。
WRITE_ENABLED_ENV = "EVALUATION_SCHEDULE_WRITE_ENABLED"


def schedule_write_enabled() -> bool:
    return os.environ.get(WRITE_ENABLED_ENV, "").strip().lower() == "true"


#: 評価の取り出し方を選ぶ環境変数(template の parameter `EvaluationSelectionMode`)。
SELECTION_MODE_ENV = "EVALUATION_SELECTION_MODE"


class SelectionMode(enum.StrEnum):
    """評価の取り出し方(設計 #52 issuecomment-7983757568 の 3 節)。既定は FULL_SCAN。

    FULL_SCAN  今と同じ(2 つの表の全件の読取)。評価した組の予定の行は済みにする
    SHADOW     FULL_SCAN と同じ集合を評価し、加えて予定の行から集めた集合との差を数える
    INDEXED    予定の行の Query だけで集める(全件の読取をしない)
    """

    FULL_SCAN = "FULL_SCAN"
    SHADOW = "SHADOW"
    INDEXED = "INDEXED"


def selection_mode_from_env() -> SelectionMode:
    """環境変数から取り出し方を読む。未設定・空は FULL_SCAN。**未知の値は例外**(黙って選ばない)。"""
    raw = os.environ.get(SELECTION_MODE_ENV, "").strip()
    if not raw:
        return SelectionMode.FULL_SCAN
    try:
        return SelectionMode(raw)
    except ValueError:
        raise ValueError(
            f"{SELECTION_MODE_ENV} の値が不正です(FULL_SCAN / SHADOW / INDEXED のどれか)"
        ) from None


class EvaluationScheduleStore(Protocol):
    def put_if_absent(self, entry: EvaluationScheduleEntry) -> bool:
        """同じ key の行が無いときだけ、未評価の行として書いて True。既にあれば False。"""
        ...

    def iter_pending(self, until: dt.date | None = None) -> Iterator[EvaluationScheduleEntry]:
        """未評価の行を due_key の順に返す。`until` を渡すと `due_date <= until` の行だけ。"""
        ...

    def mark_completed(self, schedule_id: str, now: dt.datetime) -> bool:
        """未評価なら済みにして数の行を 1 増やし True。行が無い・既に済みなら何も書かず False。"""
        ...

    def force_complete(self, schedule_id: str, now: dt.datetime) -> bool:
        """未評価なら済みにして True(数の行は変えない)。補いの CLI 専用。"""
        ...

    def get_completed_count(self) -> int:
        """数の行の値。まだ無ければ 0。"""
        ...

    def set_completed_count(self, count: int, now: dt.datetime) -> None:
        """数の行を、数え直した値で上書きする。補いの CLI 専用。"""
        ...


def _entry_to_json(entry: EvaluationScheduleEntry) -> dict[str, Any]:
    return {
        "recommendation_id": entry.recommendation_id,
        "axis": entry.axis,
        "horizon": entry.horizon,
        "due_date": entry.due_date.isoformat(),
        "recommended_at": entry.recommended_at.isoformat(),
        "recommendation_type": entry.recommendation_type.value,
        "stock_code": entry.stock_code,
    }


def entry_from_json(raw: dict[str, Any]) -> EvaluationScheduleEntry:
    axis = raw["axis"]
    if axis not in ("business", "calendar"):
        raise ValueError(f"unknown schedule axis: {axis!r}")
    return EvaluationScheduleEntry(
        recommendation_id=str(raw["recommendation_id"]),
        axis=axis,
        horizon=int(raw["horizon"]),
        due_date=dt.date.fromisoformat(str(raw["due_date"])),
        recommended_at=dt.datetime.fromisoformat(str(raw["recommended_at"])),
        recommendation_type=RecommendationType(str(raw["recommendation_type"])),
        stock_code=str(raw["stock_code"]),
    )


class LocalEvaluationScheduleStore:
    """ローカル・テスト用の実装(単一プロセス前提。`path` が None なら in-memory)。

    ★ DynamoDB の条件付き書込・Transaction の代替ではない。挙動の契約(1 回だけ遷移・
      条件が成り立たなければ何も書かない)を、同じテストで確かめるために置く。
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._entries: dict[str, EvaluationScheduleEntry] = {}
        self._pending: set[str] = set()
        self._evaluated_at: dict[str, str] = {}
        self._completed = 0
        if path is not None and path.exists():
            self._load(path)

    def put_if_absent(self, entry: EvaluationScheduleEntry) -> bool:
        with self._lock:
            if entry.schedule_id in self._entries:
                return False
            self._entries[entry.schedule_id] = entry
            self._pending.add(entry.schedule_id)
            self._save()
            return True

    def iter_pending(self, until: dt.date | None = None) -> Iterator[EvaluationScheduleEntry]:
        with self._lock:
            entries = [self._entries[sid] for sid in self._pending]
        upper = due_key_upper_bound(until) if until is not None else None
        for entry in sorted(entries, key=lambda e: e.due_key):
            if upper is None or entry.due_key <= upper:
                yield entry

    def mark_completed(self, schedule_id: str, now: dt.datetime) -> bool:
        with self._lock:
            if schedule_id not in self._pending:
                return False
            self._pending.discard(schedule_id)
            self._evaluated_at[schedule_id] = now.isoformat()
            self._completed += 1
            self._save()
            return True

    def force_complete(self, schedule_id: str, now: dt.datetime) -> bool:
        with self._lock:
            if schedule_id not in self._pending:
                return False
            self._pending.discard(schedule_id)
            self._evaluated_at[schedule_id] = now.isoformat()
            self._save()
            return True

    def get_completed_count(self) -> int:
        with self._lock:
            return self._completed

    def set_completed_count(self, count: int, now: dt.datetime) -> None:
        if count < 0:
            raise ValueError("count must be >= 0")
        with self._lock:
            self._completed = count
            self._save()

    # --- テスト・照合用(契約の外) ----------------------------------------

    def is_pending(self, schedule_id: str) -> bool:
        with self._lock:
            return schedule_id in self._pending

    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    # --- 内部 ---------------------------------------------------------------

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {
            "entries": [_entry_to_json(e) for e in self._entries.values()],
            "pending": sorted(self._pending),
            "evaluated_at": self._evaluated_at,
            "completed": self._completed,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _load(self, path: Path) -> None:
        payload = json.loads(path.read_text(encoding="utf-8"))
        for raw in payload.get("entries", []):
            entry = entry_from_json(raw)
            self._entries[entry.schedule_id] = entry
        self._pending = set(payload.get("pending", []))
        self._evaluated_at = dict(payload.get("evaluated_at", {}))
        self._completed = int(payload.get("completed", 0))


def build_evaluation_schedule_store(local_path: Path | None = None) -> EvaluationScheduleStore:
    """Lambda では DynamoDB、それ以外はローカル実装を返す(`build_collection_store` と同じ規約)。

    既定の保存先は `json_store.DEFAULT_STORE_DIR` で、**モジュール属性を都度読む**
    (`build_weekly_evaluation_aggregate_store` と同じ理由。Issue #229)。
    """
    if running_on_lambda():
        from jstock_advisor.infrastructure.aws.evaluation_schedule_dynamodb import (
            DynamoEvaluationScheduleStore,
        )

        return DynamoEvaluationScheduleStore.from_environment()
    from jstock_advisor.infrastructure.local_repository import json_store

    return LocalEvaluationScheduleStore(
        local_path or (json_store.DEFAULT_STORE_DIR / SCHEDULE_FILE_NAME)
    )
