"""評価の fan-out の run の状態の契約と、ローカル実装(Issue #53)。

設計: #53 issuecomment-7995057539(5 節)・改訂 7995254906(F2〜F4)・追補 7995379546(G2)。

評価の run(1 日 1 回)を、銘柄ごとのメッセージに分けて行列へ送り、並列の worker で処理する。
その途中の状態を、次の行で持つ(Lambda では DynamoDB の小さな表。
`aws/evaluation_fanout_dynamodb.py`)。

```
run の行        配った数・終えた数・遮断器の数・状態(DISPATCHING → RUNNING → FINALIZING → FINALIZED)
結果の行        メッセージ 1 つの結果(件数だけ)。条件付きの put で 1 回だけ書く
印の行          取得先の障害を、メッセージ 1 つにつき 1 回だけ数えるための印(F2)
最新の run      救済・翌日の dispatcher が、前の run を見つけるための 1 行
失敗の状態の行  銘柄ごとの「続けて失敗した評価の日の数」(G2)。key は銘柄コードの hash
```

★ 銘柄コードは、どの行にも持たない(結果の行の key は銘柄コードの hash で作る)。ログ・通知・
  run summary にも出さない。
★ 行の削除はしない(IAM に DeleteItem を付けない)。失敗の状態は 0 に戻す。古い行は TTL で消える。
"""

from __future__ import annotations

import datetime as dt
import enum
import hashlib
from dataclasses import dataclass, field, replace
from typing import Protocol


class RunStatus(enum.StrEnum):
    DISPATCHING = "DISPATCHING"
    RUNNING = "RUNNING"
    FINALIZING = "FINALIZING"
    FINALIZED = "FINALIZED"


class MessageState(enum.StrEnum):
    """メッセージ 1 つの終わり方。"""

    DONE = "DONE"  # 評価した(予算で止まった組は未評価のまま残る)
    DEFERRED = "DEFERRED"  # 遮断器が入っていたので、取得をせずに見送った(F2)
    FAILED = "FAILED"  # 再試行できない取得の失敗。組は未評価のまま翌日へ(G2)
    TERMINAL_FAILED = "TERMINAL_FAILED"  # 3 回の再試行を使い切った(終端の失敗の handler が書く)


def stock_key(stock_code: str) -> str:
    """銘柄コードの代わりに行の key へ入れる、決定的な短い hash(16 桁)。"""
    return hashlib.sha256(stock_code.encode("utf-8")).hexdigest()[:16]


def build_message_id(run_id: str, stock_code: str, part: int) -> str:
    """メッセージの決定的な識別子(`{run_id}#{銘柄の hash}#{分けた番号}`)。"""
    if part < 0:
        raise ValueError("part must be >= 0")
    return f"{run_id}#{stock_key(stock_code)}#{part}"


@dataclass(frozen=True)
class RunState:
    run_id: str
    status: RunStatus
    started_at: dt.datetime
    completed_baseline: int
    previous_run_id: str | None = None
    total_messages: int | None = None
    #: 配った時点で期日が来ていた組・推奨の数(C1。終わらなかったメッセージの分も含む)。
    #: None = 配り終えていない(dispatcher が途中で止まった)。
    dispatched_due_pairs: int | None = None
    dispatched_due_recommendations: int | None = None
    completed_messages: int = 0
    provider_failure_count: int = 0
    late_completed_messages: int = 0
    late_evaluated_count: int = 0
    finalized_with_inflight: bool = False


@dataclass(frozen=True)
class MessageResult:
    """メッセージ 1 つの結果(件数だけ。銘柄コード・推奨の識別子を持たない)。"""

    message_id: str
    state: MessageState
    due_pairs: int = 0
    recommendations: int = 0
    recommendations_scanned: int = 0
    evaluated: int = 0
    business_evaluated: int = 0
    calendar_evaluated: int = 0
    skipped: int = 0
    business_skipped: int = 0
    calendar_skipped: int = 0
    concurrent_conflicts: int = 0
    aggregate_commit_failures: int = 0
    unexpected_failures: int = 0
    invalid_base_prices: int = 0
    missing: int = 0
    provider_calls: int = 0
    schedule_mark_failures: int = 0
    budget_exhausted: bool = False
    # G2: FAILED のときの、続けて失敗した評価の日の数(その日を含む)。それ以外は 0。
    failure_streak: int = 0
    # G2: 前の評価の日まで失敗していて、この日に成功した(失敗の状態を 0 に戻した)。
    recovered: bool = False


class EvaluationFanoutStore(Protocol):
    def create_run(self, state: RunState) -> bool:
        """run の行が無いときだけ書いて True。既にあれば何も書かず False(同じ日の 2 回目の起動)。"""
        ...

    def get_run(self, run_id: str) -> RunState | None: ...

    def set_dispatched(
        self, run_id: str, total_messages: int, *, due_pairs: int, due_recommendations: int
    ) -> RunState | None:
        """`DISPATCHING` のときだけ、配った数(と、配った時点で期日が来ていた組・推奨の数)を書いて
        `RUNNING` にする。書いた後の値を返す。

        状態が `DISPATCHING` でなければ何も書かず None(F3: 戻り値で「終えた数」と比べる)。
        """
        ...

    def put_result(self, run_id: str, result: MessageResult) -> bool:
        """結果の行が無いときだけ書いて True。既にあれば False(重複の配信)。"""
        ...

    def add_completed(self, run_id: str, *, evaluated: int) -> RunState | None:
        """終えた数に 1 を足し、足した後の値を返す(F3)。run が `FINALIZING` / `FINALIZED` なら、
        代わりに遅れて終えた数(`late_*`)へ足す(F4 の B)。run の行が無ければ何も書かず None。"""
        ...

    def mark_provider_failure_once(self, run_id: str, message_id: str) -> bool:
        """印の行が無いときだけ書き、遮断器の数に 1 を足して True。既にあれば False(F2)。"""
        ...

    def try_begin_finalize(self, run_id: str, allowed: frozenset[RunStatus]) -> bool:
        """状態が `allowed` のどれかなら `FINALIZING` にして True(集計に入るのは 1 本だけ)。"""
        ...

    def complete_finalize(self, run_id: str, *, finalized_with_inflight: bool) -> None:
        """`FINALIZING` を `FINALIZED` にする。"""
        ...

    def list_results(self, run_id: str) -> list[MessageResult]: ...

    def get_latest_run_id(self) -> str | None: ...

    def set_latest_run_id(self, run_id: str) -> None: ...

    def record_failure(self, stock_code: str, run_id: str, category: str) -> int:
        """失敗の状態の行を更新し、続けて失敗した評価の日の数を返す(G2)。

        同じ run_id で 2 回呼んでも 1 回分(重複の配信)。
        """
        ...

    def clear_failure(self, stock_code: str) -> bool:
        """続いた日数を 0 に戻す。0 より大きかったら True(回復)。行は消さない。"""
        ...


@dataclass
class _FailureState:
    consecutive_failed_days: int = 0
    first_failed_on: str | None = None
    last_failed_on: str | None = None
    failure_category: str | None = None


@dataclass
class LocalEvaluationFanoutStore:
    """ローカル・テスト用(単一プロセス・in-memory)。DynamoDB の条件付きの書込と同じ契約を持つ。"""

    runs: dict[str, RunState] = field(default_factory=dict)
    results: dict[str, dict[str, MessageResult]] = field(default_factory=dict)
    provider_failure_marks: set[tuple[str, str]] = field(default_factory=set)
    failures: dict[str, _FailureState] = field(default_factory=dict)
    latest_run_id: str | None = None

    def create_run(self, state: RunState) -> bool:
        if state.run_id in self.runs:
            return False
        self.runs[state.run_id] = state
        return True

    def get_run(self, run_id: str) -> RunState | None:
        return self.runs.get(run_id)

    def set_dispatched(
        self, run_id: str, total_messages: int, *, due_pairs: int, due_recommendations: int
    ) -> RunState | None:
        run = self.runs.get(run_id)
        if run is None or run.status is not RunStatus.DISPATCHING:
            return None
        run = replace(
            run,
            total_messages=total_messages,
            dispatched_due_pairs=due_pairs,
            dispatched_due_recommendations=due_recommendations,
            status=RunStatus.RUNNING,
        )
        self.runs[run_id] = run
        return run

    def put_result(self, run_id: str, result: MessageResult) -> bool:
        bucket = self.results.setdefault(run_id, {})
        if result.message_id in bucket:
            return False
        bucket[result.message_id] = result
        return True

    def add_completed(self, run_id: str, *, evaluated: int) -> RunState | None:
        run = self.runs.get(run_id)
        if run is None:
            return None
        if run.status in (RunStatus.FINALIZING, RunStatus.FINALIZED):
            run = replace(
                run,
                late_completed_messages=run.late_completed_messages + 1,
                late_evaluated_count=run.late_evaluated_count + evaluated,
            )
        else:
            run = replace(run, completed_messages=run.completed_messages + 1)
        self.runs[run_id] = run
        return run

    def mark_provider_failure_once(self, run_id: str, message_id: str) -> bool:
        key = (run_id, message_id)
        if key in self.provider_failure_marks:
            return False
        self.provider_failure_marks.add(key)
        run = self.runs.get(run_id)
        if run is not None:
            self.runs[run_id] = replace(run, provider_failure_count=run.provider_failure_count + 1)
        return True

    def try_begin_finalize(self, run_id: str, allowed: frozenset[RunStatus]) -> bool:
        run = self.runs.get(run_id)
        if run is None or run.status not in allowed:
            return False
        self.runs[run_id] = replace(run, status=RunStatus.FINALIZING)
        return True

    def complete_finalize(self, run_id: str, *, finalized_with_inflight: bool) -> None:
        run = self.runs[run_id]
        self.runs[run_id] = replace(
            run, status=RunStatus.FINALIZED, finalized_with_inflight=finalized_with_inflight
        )

    def list_results(self, run_id: str) -> list[MessageResult]:
        return list(self.results.get(run_id, {}).values())

    def get_latest_run_id(self) -> str | None:
        return self.latest_run_id

    def set_latest_run_id(self, run_id: str) -> None:
        self.latest_run_id = run_id

    def record_failure(self, stock_code: str, run_id: str, category: str) -> int:
        state = self.failures.setdefault(stock_key(stock_code), _FailureState())
        if state.last_failed_on == run_id and state.consecutive_failed_days > 0:
            return state.consecutive_failed_days
        if state.consecutive_failed_days == 0:
            state.first_failed_on = run_id
        state.consecutive_failed_days += 1
        state.last_failed_on = run_id
        state.failure_category = category
        return state.consecutive_failed_days

    def clear_failure(self, stock_code: str) -> bool:
        state = self.failures.get(stock_key(stock_code))
        if state is None or state.consecutive_failed_days == 0:
            return False
        state.consecutive_failed_days = 0
        return True


class EvaluationQueue(Protocol):
    """評価の行列(主の行列と、終端の失敗の行列)への口。"""

    def send(self, bodies: list[str]) -> None:
        """主の行列へ送る(順に送る。全部を送れなければ例外)。"""
        ...

    def depth(self) -> int:
        """主の行列と終端の失敗の行列の、待ち + 処理中のメッセージの数の和(概数)。"""
        ...


@dataclass
class LocalEvaluationQueue:
    """ローカル・テスト用の行列(送ったメッセージを溜めるだけ)。"""

    sent: list[str] = field(default_factory=list)
    inflight: int = 0

    def send(self, bodies: list[str]) -> None:
        self.sent.extend(bodies)

    def depth(self) -> int:
        return self.inflight
