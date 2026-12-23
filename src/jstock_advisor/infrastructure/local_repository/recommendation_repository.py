"""推奨記録のローカルリポジトリ(要求仕様26節)。Recommendationは不変スナップショットのため上書きしない。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from jstock_advisor.domain.datetime_normalization import normalize_to_aware_utc
from jstock_advisor.domain.entities.enums import RecommendationType
from jstock_advisor.domain.entities.execution_context import ExecutionContext
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.infrastructure.collection_store import (
    CollectionStore,
    build_collection_store,
    running_on_lambda,
)

logger = logging.getLogger(__name__)

#: Issue #52: 推奨を新しく保存した直後に呼ぶ hook の型(評価の予定の行を書く)。
InsertedHook = Callable[[Recommendation], None]

#: hook が例外を出したときの WARNING の固定の文言。template の metric filter
#: (EvaluationScheduleWriteFailure)がこの文言で数える(Issue #52 F1。変えるときは両方)。
INSERTED_HOOK_FAILED_LOG = "recommendation inserted hook failed"

#: `on_inserted` を省略したときの既定(Lambda で本番の表のときだけ、既定の hook を付ける)。
_DEFAULT_HOOK = object()

PRODUCTION_FILE_NAME = "recommendations.json"
# 通知検証モード機能(2026-08追加)。BUY候補のfan-out(_process_single_candidate→
# _finalize_batch)は複数のLambda呼び出しをまたいでRecommendationを実際に
# 保存・再取得する必要があるため単純なno-op化ができない(functional_spec.md
# §通知検証モード参照)。本番RecommendationsTableを汚さないよう、VALIDATION専用の
# 使い捨てテーブルへ向ける。
VALIDATION_FILE_NAME = "validation_recommendations.json"
_VALIDATION_TTL_SECONDS = 2 * 60 * 60  # 異常終了時の安全網(正常完了時は明示的に削除する)


class RecommendationRepository:
    def __init__(
        self,
        store_dir: Path | None = None,
        file_name: str = PRODUCTION_FILE_NAME,
        ttl_seconds: int | None = None,
        on_inserted: InsertedHook | None | object = _DEFAULT_HOOK,
    ) -> None:
        self._store: CollectionStore[Recommendation] = build_collection_store(
            Recommendation, file_name, "recommendation_id", store_dir, ttl_seconds=ttl_seconds
        )
        self._file_name = file_name
        # Issue #52: 既定では、Lambda の上で本番の表(recommendations)を使い、かつ
        # EVALUATION_SCHEDULE_WRITE_ENABLED=true のときだけ、評価の予定の行を書く hook を付ける。
        # VALIDATION(validation_recommendations)・ローカルの CLI・テストには付けない。
        if on_inserted is _DEFAULT_HOOK:
            on_inserted = _default_inserted_hook(file_name)
        self._on_inserted: InsertedHook | None = on_inserted  # type: ignore[assignment]

    @property
    def file_name(self) -> str:
        return self._file_name

    @classmethod
    def for_execution_context(
        cls, execution_context: ExecutionContext, store_dir: Path | None = None
    ) -> RecommendationRepository:
        """NORMALは必ず本番テーブル、VALIDATIONは必ず検証用テーブルへ向ける唯一の生成経路。

        呼び出し側はこのファクトリだけを使い、RecommendationRepository()を
        直接VALIDATION分岐で呼ばない(生成経路を1本化し切替漏れを構造的に防ぐ)。
        """
        if execution_context.is_validation:
            return cls(
                store_dir=store_dir,
                file_name=VALIDATION_FILE_NAME,
                ttl_seconds=_VALIDATION_TTL_SECONDS,
            )
        return cls(store_dir=store_dir, file_name=PRODUCTION_FILE_NAME, ttl_seconds=None)

    def delete(self, recommendation_id: str) -> bool:
        """通知検証モード専用の後始末(functional_spec.md参照)。既存のsave()の
        上書き禁止は「不変スナップショット」の原則(内容を書き換えない)を指すもので
        あり、検証専用の使い捨てレコードを完全に削除するこの操作とは矛盾しない。
        """
        return self._store.delete(recommendation_id)

    def list_all(self) -> list[Recommendation]:
        return self._store.list_all()

    def iter_all(self) -> Iterator[Recommendation]:
        """全Recommendationを1件ずつ遅延生成する(Issue #113)。

        1件あたり約20KBあり本番で6,000件規模へ育っているため、`list_all()`で
        全件materializeするとLambda(512MB)のメモリ上限を超える
        (実測: 118MB の生JSON → pydantic 保持で約527MB)。定点評価のように
        全件を1回走査するだけの用途では必ずこちらを使うこと。
        """
        return self._store.iter_all()

    def list_by_stock(self, stock_code: str) -> list[Recommendation]:
        items = self._store.find(lambda r: r.stock_code == stock_code)
        # Issue #576: naive値混入時のTypeErrorに対する防御(normalize_to_aware_utc)。
        return sorted(items, key=lambda r: normalize_to_aware_utc(r.recommended_at))

    def get(self, recommendation_id: str) -> Recommendation | None:
        return self._store.get(recommendation_id)

    def get_many(self, recommendation_ids: Iterable[str]) -> dict[str, Recommendation]:
        """複数のrecommendation_idを一括取得する(対象確認機能2026-08、N+1回避)。

        戻り値には実際に存在したIDのみを含める(get()と同じ意味)。DynamoDB
        実装はBatchGetItemで一括取得するため、1件ずつGetItemを呼ぶ実装には
        ならない(infrastructure/aws/dynamodb_store.py::get_many()参照)。
        """
        return self._store.get_many(recommendation_ids)

    def save(self, recommendation: Recommendation) -> None:
        if self._store.get(recommendation.recommendation_id) is not None:
            raise ValueError(
                f"recommendation_id={recommendation.recommendation_id} は既に保存済みです"
                "(推奨スナップショットは変更不可のため上書きできません)"
            )
        self._store.upsert(recommendation)
        self._notify_inserted(recommendation)

    def insert_if_absent(self, recommendation: Recommendation) -> bool:
        """recommendation_idが未存在の場合のみ原子的に追加してTrue、
        既に存在すればFalse(既存の値は変更しない)。

        Issue #71 F-D2/F-C8: 非同期fan-outの再試行で同一(batch_id, stock_code)が
        2回処理されても、recommendation_idを決定的にした呼び出し元と組み合わせる
        ことで判定履歴が複製されないようにする(save()の既存契約は変更しない。
        呼び出し元がget→raiseの例外を望まない場合にこちらを使う)。
        DecisionSnapshotに対するinsert_if_absent()(decision_snapshot_repository.py)
        と同じ設計方針。
        """
        inserted = self._store.insert_if_absent(recommendation)
        if inserted:
            self._notify_inserted(recommendation)
        return inserted

    def _notify_inserted(self, recommendation: Recommendation) -> None:
        """Issue #52: 保存の後の hook。**保存の成否・戻り値・例外を変えない**(契約テストで固定)。

        hook が例外を出しても握りつぶし、WARNING だけを残す(保存は済んでいる)。
        保存が失敗した(例外・False)ときは呼ばない。
        """
        if self._on_inserted is None:
            return
        try:
            self._on_inserted(recommendation)
        except Exception as exc:  # noqa: BLE001 - 保存の契約を変えないため
            logger.warning(
                "%s; recommendation is saved recommendation_id=%s exception=%s",
                INSERTED_HOOK_FAILED_LOG,
                recommendation.recommendation_id,
                type(exc).__name__,
            )

    def latest_by_stock(self, stock_code: str) -> Recommendation | None:
        items = self.list_by_stock(stock_code)
        return items[-1] if items else None

    def get_latest_by_type(self, recommendation_type: RecommendationType) -> Recommendation | None:
        """振り返り機能改修: 「現在有効なrule_version」の解決(resolve_current_rule_version)で、
        正式なRuleVersion.ACTIVE版が無い場合のfallbackとして使う。当該
        RecommendationTypeのうちrecommended_atが最新の1件を返す(無ければNone)。
        """
        items = self._store.find(lambda r: r.recommendation_type == recommendation_type)
        return max(items, key=lambda r: normalize_to_aware_utc(r.recommended_at)) if items else None


def _default_inserted_hook(file_name: str) -> InsertedHook | None:
    if file_name != PRODUCTION_FILE_NAME or not running_on_lambda():
        return None
    from jstock_advisor.infrastructure.evaluation_schedule_store import schedule_write_enabled

    if not schedule_write_enabled():
        return None
    # 循環の import を避けるため、ここで読む(services → この module の向き)。
    from jstock_advisor.services.evaluation_schedule_service import default_schedule_writer

    return default_schedule_writer()
