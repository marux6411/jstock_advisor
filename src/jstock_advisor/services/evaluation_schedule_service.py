"""評価の予定の行を作る・補う(Issue #52。#48 の案 3 の (i))。

* `build_schedule_entries()` — 推奨 1 件の予定の行(営業日の期間ごと + 暦日の期間)。
  期日の計算は評価の側と同じ関数(`recommendation_evaluation_service` の
  `evaluation_horizons_for` / `iter_business_evaluation_dates` / `calendar_evaluation_date`)を使う。
* `EvaluationScheduleWriter` — 推奨の保存の直後に呼ばれる hook(S-03)。**best-effort** であり、
  失敗しても推奨の保存の成否・戻り値・例外を変えない(MANAGER の判断 #52
  issuecomment-7983789624 (y))。失敗は固定の文言の WARNING と件数で残し、移し替えの CLI と
  SHADOW の差の数で補う。
* `EvaluationScheduleBackfillService` — 移し替え(既存の推奨の予定の行を作り、数の行を数える)。
  冪等である(何度実行しても同じ状態になる)。
"""

from __future__ import annotations

import datetime as dt
import logging
import math
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.business_calendar import BusinessCalendar
from jstock_advisor.domain.datetime_normalization import normalize_to_aware_utc
from jstock_advisor.domain.entities.evaluation_schedule import (
    EvaluationScheduleEntry,
    ScheduleAxis,
)
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.domain.jst import to_jst
from jstock_advisor.infrastructure.evaluation_schedule_store import (
    EvaluationScheduleStore,
    build_evaluation_schedule_store,
)
from jstock_advisor.infrastructure.local_repository.evaluation_repository import (
    CompletedHorizonIndex,
)
from jstock_advisor.services.recommendation_evaluation_service import (
    calendar_evaluation_date,
    evaluation_horizons_for,
    iter_business_evaluation_dates,
)

logger = logging.getLogger(__name__)

#: 予定の行を書けなかったときの WARNING の固定の文言。template の metric filter
#: (EvaluationScheduleWriteFailure)がこの文言で数える(Issue #52 F1。変えるときは両方)。
SCHEDULE_WRITE_FAILED_LOG = "evaluation schedule write failed"


def build_schedule_entries(
    recommendation: Recommendation,
    config: AppConfig,
    calendar: BusinessCalendar,
) -> list[EvaluationScheduleEntry]:
    """推奨 1 件の予定の行。営業日の期間は `config/schedule.yaml`、暦日の期間は
    `review_improvement.evaluation_horizon_days`(評価の側と同じ設定)から作る。"""
    recommended_at = normalize_to_aware_utc(recommendation.recommended_at)

    def entry(axis: ScheduleAxis, horizon: int, due_date: dt.date) -> EvaluationScheduleEntry:
        return EvaluationScheduleEntry(
            recommendation_id=recommendation.recommendation_id,
            axis=axis,
            horizon=horizon,
            due_date=due_date,
            recommended_at=recommended_at,
            recommendation_type=recommendation.recommendation_type,
            stock_code=recommendation.stock_code,
        )

    entries = [
        entry("business", horizon, due_date)
        for horizon, due_date in iter_business_evaluation_dates(
            recommended_at,
            evaluation_horizons_for(config, recommendation.recommendation_type),
            calendar,
        )
    ]
    calendar_days = config.review_improvement.evaluation_horizon_days
    entries.append(
        entry("calendar", calendar_days, calendar_evaluation_date(recommended_at, calendar_days))
    )
    return entries


class EvaluationScheduleWriter:
    """推奨の保存の直後に、その推奨の予定の行を書く(best-effort)。

    `__call__` は例外を外へ出さない。失敗は WARNING(推奨の識別子と例外の型だけ)で残し、
    `failure_count` を増やす。
    """

    def __init__(
        self,
        store_factory: Callable[[], EvaluationScheduleStore],
        config_factory: Callable[[], AppConfig],
    ) -> None:
        self._store_factory = store_factory
        self._config_factory = config_factory
        self._store: EvaluationScheduleStore | None = None
        self._config: AppConfig | None = None
        self._calendar: BusinessCalendar | None = None
        self.failure_count = 0

    def __call__(self, recommendation: Recommendation) -> None:
        try:
            store, config, calendar = self._resolve()
            for entry in build_schedule_entries(recommendation, config, calendar):
                store.put_if_absent(entry)
        except Exception as exc:  # noqa: BLE001 - best-effort。推奨の保存は済んでいる
            self.failure_count += 1
            logger.warning(
                "%s; recommendation is saved recommendation_id=%s exception=%s",
                SCHEDULE_WRITE_FAILED_LOG,
                recommendation.recommendation_id,
                type(exc).__name__,
            )

    def _resolve(self) -> tuple[EvaluationScheduleStore, AppConfig, BusinessCalendar]:
        # Lambda の 1 実行は推奨を逐次に保存する。競合しても、同じ値を 2 回作るだけで害は無い
        # (threading を足さない。Issue #17 の外部への手段の一覧を増やさないため)。
        if self._config is None:
            self._config = self._config_factory()
        if self._calendar is None:
            self._calendar = BusinessCalendar.from_config(self._config.holiday_calendar)
        if self._store is None:
            self._store = self._store_factory()
        return self._store, self._config, self._calendar


_default_writer: EvaluationScheduleWriter | None = None


def default_schedule_writer() -> EvaluationScheduleWriter:
    """process ごとに 1 つ(Lambda の warm start で使い回す)。設定と表は初回の書込の時に読む。"""
    global _default_writer
    if _default_writer is None:
        from jstock_advisor.config.loader import load_config

        _default_writer = EvaluationScheduleWriter(build_evaluation_schedule_store, load_config)
    return _default_writer


# --- 移し替え(backfill) ------------------------------------------------------


#: 銘柄ごとの組の数の分布の区間(上限を含む。最後は上限なし)。
_DISTRIBUTION_BUCKETS: tuple[tuple[str, int | None], ...] = (
    ("1", 1),
    ("2-5", 5),
    ("6-10", 10),
    ("11-20", 20),
    ("21-50", 50),
    ("51-100", 100),
    ("101+", None),
)
_TOP_COUNT = 10


@dataclass(frozen=True)
class PairDistribution:
    """銘柄ごとの組の数の分布(#53 の MANAGER 判断 issuecomment-7995175625 の (ii))。

    **数だけを持つ。銘柄コードは持たない**(上位も件数の列だけ)。
    """

    stocks: int
    total: int
    max: int
    p50: int
    p90: int
    p99: int
    top: tuple[int, ...]
    histogram: tuple[tuple[str, int], ...]

    @classmethod
    def from_counts(cls, counts: Iterable[int]) -> PairDistribution:
        values = sorted((c for c in counts if c > 0), reverse=True)
        ascending = values[::-1]

        def percentile(q: float) -> int:
            if not ascending:
                return 0
            # nearest-rank(小さい方から ceil(n × q) 番目)
            index = min(len(ascending), max(1, math.ceil(len(ascending) * q))) - 1
            return ascending[index]

        histogram = []
        lower = 0
        for label, upper in _DISTRIBUTION_BUCKETS:
            histogram.append(
                (label, sum(1 for v in values if v > lower and (upper is None or v <= upper)))
            )
            lower = upper if upper is not None else lower
        return cls(
            stocks=len(values),
            total=sum(values),
            max=values[0] if values else 0,
            p50=percentile(0.5),
            p90=percentile(0.9),
            p99=percentile(0.99),
            top=tuple(values[:_TOP_COUNT]),
            histogram=tuple(histogram),
        )


@dataclass(frozen=True)
class ScheduleBackfillPlan:
    """移し替えの計画・結果(件数だけ。識別子は持たない)。"""

    recommendations_scanned: int
    schedule_pairs: int
    evaluated_pairs: int
    unevaluated_pairs: int
    rows_written: int
    stale_pending_rows: int
    stale_pending_completed: int
    completed_count_before: int
    completed_count_after: int
    # 未評価の組の、銘柄ごとの数の分布(全部 / 今日までに期日が来たもの)。
    unevaluated_pairs_by_stock: PairDistribution
    due_unevaluated_pairs_by_stock: PairDistribution


class EvaluationScheduleBackfillService:
    """既存の推奨の予定の行を作り、数の行を数え直す(冪等)。

    数える部品は評価の側と同じ(推奨の全件の読取 + 評価済みの索引 + 同じ期日の計算)。
      * 未評価の組 → 予定の行を `put_if_absent`(既にあれば何もしない)
      * 評価済みなのに未評価のまま残った行 → `force_complete`(数の行は増やさない)
      * 数の行 → 評価済みの組の数で上書き
    ★ 評価のバッチと同時に実行しない(#52 は逐次の実行を前提にする。並行の扱いは #53)。
    """

    def __init__(
        self,
        store: EvaluationScheduleStore,
        recommendations: Callable[[], Iterable[Recommendation]],
        completed_index: Callable[[], CompletedHorizonIndex],
        config: AppConfig,
        calendar: BusinessCalendar,
    ) -> None:
        self._store = store
        self._recommendations = recommendations
        self._completed_index = completed_index
        self._config = config
        self._calendar = calendar

    def plan(self, now: dt.datetime | None = None) -> ScheduleBackfillPlan:
        return self._run(now or dt.datetime.now(dt.UTC), execute=False)

    def execute(self, now: dt.datetime) -> ScheduleBackfillPlan:
        return self._run(now, execute=True)

    def _run(self, now: dt.datetime, *, execute: bool) -> ScheduleBackfillPlan:
        index = self._completed_index()
        pending_ids = {entry.schedule_id for entry in self._store.iter_pending()}
        before = self._store.get_completed_count()
        scanned = pairs = evaluated = unevaluated = written = 0
        stale: list[str] = []
        today_jst = to_jst(now).date()
        unevaluated_by_stock: Counter[str] = Counter()
        due_by_stock: Counter[str] = Counter()
        for recommendation in self._recommendations():
            scanned += 1
            for entry in build_schedule_entries(recommendation, self._config, self._calendar):
                pairs += 1
                if _is_evaluated(index, entry):
                    evaluated += 1
                    if entry.schedule_id in pending_ids:
                        stale.append(entry.schedule_id)
                    continue
                unevaluated += 1
                unevaluated_by_stock[entry.stock_code] += 1
                if entry.due_date <= today_jst:
                    due_by_stock[entry.stock_code] += 1
                if entry.schedule_id in pending_ids:
                    continue
                if execute and self._store.put_if_absent(entry) or not execute:
                    written += 1
        stale_completed = 0
        if execute:
            for schedule_id in stale:
                if self._store.force_complete(schedule_id, now):
                    stale_completed += 1
            self._store.set_completed_count(evaluated, now)
        return ScheduleBackfillPlan(
            recommendations_scanned=scanned,
            schedule_pairs=pairs,
            evaluated_pairs=evaluated,
            unevaluated_pairs=unevaluated,
            rows_written=written,
            stale_pending_rows=len(stale),
            stale_pending_completed=stale_completed,
            completed_count_before=before,
            completed_count_after=evaluated if execute else before,
            unevaluated_pairs_by_stock=PairDistribution.from_counts(unevaluated_by_stock.values()),
            due_unevaluated_pairs_by_stock=PairDistribution.from_counts(due_by_stock.values()),
        )


def _is_evaluated(index: CompletedHorizonIndex, entry: EvaluationScheduleEntry) -> bool:
    if entry.axis == "business":
        return index.has_business_horizon(entry.recommendation_id, entry.horizon)
    return index.has_calendar_horizon(entry.recommendation_id, entry.horizon)
