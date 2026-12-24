"""推奨の定点評価サービス(要求仕様29〜36節)。

推奨(Recommendation)ごとに、config/schedule.yamlのevaluation_horizons_business_daysで
定義された営業日数が経過した時点の株価実績を計測し、EvaluationResultとして保存する。
未経過のホライズンはスキップし、既に評価済みのホライズンは再評価しない。

振り返り機能改修(週次改善レビュー)で、営業日ベースとは別軸のJST暦日ベース
ホライズン(既定7暦日、run_due_calendar_evaluations)を追加した。EvaluationResultの
horizon_business_days/horizon_calendar_daysはどちらか一方のみが設定される。

配当・手数料等を含む正確な総合リターン(total_return_pct)の算出には、期間中の
配当受取実績の追跡が必要となるため、MVPでは株価ベースのリターンのみを算出する
(total_return_amount/total_return_pctはNoneのまま。要求仕様12節「推測で補完しない」
原則により、根拠のない値は入れない)。

## Issue #113: リソース枯渇の解消(2026-08-31)

本番で定点評価Lambdaが毎回タイムアウトし、2026-08-31時点で処理能力が0件/日へ
悪化していた。原因は単一ではなく次の3点の合成であったため、3点すべてを是正する。

1. **時間の支配項**: `exists_for_horizon()`を評価ループの内側で呼んでおり、
   dueな(recommendation, horizon)の組ごとにevaluation_resultsのフルテーブルScanが
   発生していた(1実行あたり最大9,663回 = 約270万RCU)。
   → run開始時に`load_completed_horizon_index()`で**1回だけ**索引を作る。
2. **メモリの支配項**: `list_all()`で全Recommendation(本番5,943件・約118MB)を
   materializeし、しかも営業日/暦日で2回走査していた(pydantic保持で約527MBとなり
   Lambdaの512MBを超える)。
   → `iter_all()`によるストリーミングと、**1 runにつきRecommendation 1パス**へ変更。
3. **外部I/O**: 評価1件ごとに株価とTOPIXを取り直していた。
   → `RunScopedMarketDataCache`でrunスコープのメモ化を行う
   (look-ahead biasを作らないことは同モジュールのdocstringを参照)。

加えて、Lambdaのタイムアウトをbacklog処理の打ち切り機構として使わないよう、
`TimeBudget`により**残時間に余裕を残して自主的に正常終了**し、
必ずrun summaryを出力する。backlogは「古い評価をskipせず」
「dueが古いものから順に」消化する。
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.business_calendar import BusinessCalendar
from jstock_advisor.domain.entities.enums import RecommendationType
from jstock_advisor.domain.entities.evaluation import (
    EVALUATION_SEMANTICS_V1,
    EVALUATION_SEMANTICS_V2,
    EvaluationResult,
    build_evaluation_id,
)
from jstock_advisor.domain.entities.evaluation_schedule import (
    ScheduleAxis,
    build_schedule_id,
)
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.domain.evaluation_rules import determine_evaluation_label
from jstock_advisor.domain.jst import evaluation_date_jst, require_timezone_aware, to_jst
from jstock_advisor.infrastructure.evaluation_schedule_store import (
    EvaluationScheduleStore,
    SelectionMode,
    build_evaluation_schedule_store,
    schedule_write_enabled,
    selection_mode_from_env,
)
from jstock_advisor.infrastructure.local_repository.evaluation_repository import (
    CompletedHorizonIndex,
    EvaluationResultRepository,
)
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    RecommendationRepository,
)
from jstock_advisor.infrastructure.weekly_evaluation_aggregate_store import (
    WeeklyEvaluationAggregateStore,
    aggregate_write_enabled,
    build_weekly_evaluation_aggregate_store,
)
from jstock_advisor.interfaces.market_data import MarketDataProvider
from jstock_advisor.interfaces.types import PriceBar, PriceHistory
from jstock_advisor.services.run_scoped_market_data import RunScopedMarketDataCache

logger = logging.getLogger(__name__)
# Issue #413: INFO を CloudWatch Logs へ出力する(Lambda の root logger の既定は WARNING で、
# module が宣言しないと INFO は出ない)。出力する値に、生の owner / holding_id 等を含めない
# (#135 / #416)。有効化の時点の PII 確認は PR に記録した。
logger.setLevel(logging.INFO)

DEFAULT_BENCHMARK_SYMBOL = "TOPIX"

# Issue #389(#66 F-L3): 営業日ホライズン評価のday-zero(start_date)意味論の
# 切替境界。recommendation.recommended_at >= V2_CUTOVER_AT のRecommendationは
# "v2"(JST暦日起点)、それ未満は"v1"(UTC暦日起点、既存仕様のまま)で評価する。
#
# ★ 評価実行時刻・deploy時刻・wall clockからは動的に決めない(コード上の
#   明示定数)。境界は`recommendation.recommended_at`という不変値のみで
#   決まるため、同一Recommendationは何度re-run/retryしても必ず同じ
#   semanticsへ解決される。
# = 2026-09-22T00:00:00+09:00(JST)
V2_CUTOVER_AT = dt.datetime(2026, 9, 21, 15, 0, 0, tzinfo=dt.UTC)


def resolve_business_day_zero(recommended_at: dt.datetime) -> tuple[dt.date, str]:
    """営業日ホライズン評価のday-zero(start_date)と適用semanticsを解決する。

    V2_CUTOVER_AT以降のRecommendationはJST暦日起点("v2")、それより前は
    従来どおりUTC暦日起点("v1")。呼び出し側(recommendation_evaluation_service.py
    自身とcalibration_dataset_service.py)は両方ともこの関数を正本として使い、
    day-zeroの算出式を重複定義しない。
    """
    if recommended_at >= V2_CUTOVER_AT:
        return to_jst(recommended_at).date(), EVALUATION_SEMANTICS_V2
    return recommended_at.date(), EVALUATION_SEMANTICS_V1


def evaluation_horizons_for(
    config: AppConfig, recommendation_type: RecommendationType
) -> list[int]:
    """推奨の種類ごとの営業日の評価の期間(`config/schedule.yaml`)。昇順・重複なし。

    評価の側(`_horizons_for`)と、評価の予定の行を作る側(Issue #52)の両方の正本。
    """
    horizons_cfg = config.schedule.evaluation_horizons_business_days
    specific = horizons_cfg.get(recommendation_type.value, [])
    common = horizons_cfg.get("all_types_common", [])
    return sorted(set(specific) | set(common))


def iter_business_evaluation_dates(
    recommended_at: dt.datetime, horizons: Sequence[int], calendar: BusinessCalendar
) -> Iterator[tuple[int, dt.date]]:
    """営業日の期間ごとの評価基準日を、期間の昇順に返す(打ち切りは呼び出し側が決める)。

    day-zero は `resolve_business_day_zero()`。Issue #113: 直前の期間からの**差分だけ**
    `add_business_days()` で進める(期間ごとに起点から数え直さない)。評価の側と、評価の
    予定の行を作る側(Issue #52)の両方がこの関数を使い、期日の計算を 2 か所に書かない。
    """
    cursor_date, _semantics = resolve_business_day_zero(recommended_at)
    cursor_horizon = 0
    for horizon in horizons:
        cursor_date = calendar.add_business_days(cursor_date, horizon - cursor_horizon)
        cursor_horizon = horizon
        yield horizon, cursor_date


def calendar_evaluation_date(recommended_at: dt.datetime, horizon_days: int) -> dt.date:
    """暦日の期間の評価基準日(推奨の JST 暦日 + 期間)。評価の側と予定の行を作る側の正本。"""
    return to_jst(recommended_at).date() + dt.timedelta(days=horizon_days)


# 振り返り機能改修(週次改善レビュー)で使うJST暦日ベースの既定ホライズン。
# config/review_improvement.yamlのevaluation_horizon_daysと一致させること。
_CALENDAR_HORIZON_DAYS = 7

# Issue #113: 対象Recommendationの再取得はBatchGetItem(最大100件/リクエスト)で行う。
# 1件約20KBあるため、まとめて取り過ぎるとピークメモリが跳ねる。
_FETCH_CHUNK_SIZE = 100

# Issue #113: 進捗ログを出す間隔(Recommendation件数)。本番でSTART〜REPORT間の
# アプリログが0行だったため「どこまで進んだか」を追跡できなかった。
_PROGRESS_LOG_INTERVAL = 500

# Issue #113: 残時間がこれを下回ったら新しいRecommendationの評価を始めない。
# 1件のRecommendationは最大6horizon × (株価 + ベンチマーク)の取得を行うため、
# 「開始した1件を必ず最後まで終える」ための余裕として十分な幅を取る。
DEFAULT_BUDGET_RESERVE_MS = 60_000

# Issue #52: INDEXED / SHADOW で予定の行を読むとき、`due_date` が今日より先の行も
# この日数ぶんだけ候補に含める。期日は「行を書いた時」の営業日の数え方で計算してあり、
# 休業日の file の更新などで評価の時の計算と前後しうるため(評価してよいかの判定は、
# 候補を読んだ後に今と同じ計算で改めて行う)。
SCHEDULE_LOOKAHEAD_DAYS = 14


class RemainingTimeSource(Protocol):
    """残実行時間(ミリ秒)を返すもの。AWS Lambdaのcontextがそのまま適合する。"""

    def get_remaining_time_in_millis(self) -> int: ...


@dataclass(frozen=True)
class TimeBudget:
    """Lambdaのタイムアウトで殺される前に自主的に切り上げるための時間予算。

    `source`がNone(CLI・テスト等)の場合は無制限として扱う。
    **タイムアウトそのものをbacklog処理の打ち切り機構として使わない**ことが目的で、
    予算切れ時は処理中のRecommendationを最後まで終えてから正常終了する。
    """

    source: RemainingTimeSource | None = None
    reserve_ms: int = DEFAULT_BUDGET_RESERVE_MS

    def exhausted(self) -> bool:
        if self.source is None:
            return False
        return self.source.get_remaining_time_in_millis() <= self.reserve_ms


@dataclass(frozen=True)
class EvaluationRunSummary:
    """run summary(Issue #113の可観測性要件)。

    「一度も成功していない」ことに11日以上気づけなかったため、
    部分実行でも必ずこのsummaryを出力できるようにする。
    """

    # due_count / already_evaluated_count / pending_count / backlog_remaining は
    # すべて**(recommendation, horizon)の組**を単位とする。
    # pending_recommendation_count だけがRecommendation件数を単位とする。
    due_count: int = 0
    already_evaluated_count: int = 0
    pending_count: int = 0
    pending_recommendation_count: int = 0
    evaluated_count: int = 0
    skipped_due_to_data_error_count: int = 0
    business_evaluated_count: int = 0
    calendar_evaluated_count: int = 0
    business_skipped_count: int = 0
    calendar_skipped_count: int = 0
    backlog_remaining: int = 0
    budget_exhausted: bool = False
    recommendations_scanned: int = 0
    missing_recommendation_count: int = 0
    provider_call_count: int = 0
    duration_ms: int = 0
    # Issue #71 F-C12: 事前確認を通ったのに条件付き insert が弾かれた件数
    # (= 別実行が同じ評価を先に保存していた)。★ 0 でないこと自体は異常ではなく、
    # 並行実行が起きた事実を見えるようにするための計数である。
    concurrent_conflict_count: int = 0
    # Issue #537: 週次評価集計(Aggregate)の更新に失敗したため、EvaluationResult を保存しなかった件数
    # (Aggregate と raw の原子的整合を優先する = USER 決定 Q-2)。保存していないので、
    # 翌日の日次実行で
    # 再試行される。0 でなければ、Aggregate 側の障害(権限・テーブル・競合)を調べること。
    aggregate_commit_failed_count: int = 0
    # Issue #52: 評価の取り出し方(FULL_SCAN / SHADOW / INDEXED)。INDEXED のときも、
    # due_count / already_evaluated_count は今と同じ意味(数の行 `completed` から出す。
    # MANAGER の判断 #52 issuecomment-7994585332)。recommendations_scanned は
    # 「その実行で読んだ推奨の数」で、INDEXED では予定の行に現れた推奨の数になる。
    selection_mode: str = SelectionMode.FULL_SCAN.value
    # 評価を保存した組の予定の行を「済み」にできなかった件数(best-effort。翌日に再び済みにする)。
    schedule_mark_failed_count: int = 0
    # SHADOW のときだけ値を持つ(それ以外は None)。全件の読取の集合と、予定の行から集めた
    # 集合の差。missing = 全件の読取にあって予定の行に無い組(漏れ)、extra = その逆。
    # indexed_* は、予定の行と数の行から出した due_count / already_evaluated_count。
    shadow_missing_count: int | None = None
    shadow_extra_count: int | None = None
    shadow_indexed_due_count: int | None = None
    shadow_indexed_already_evaluated_count: int | None = None
    # Issue #53: 評価の実行の形(SERIAL = 1 本の Lambda〔今と同じ〕/ FANOUT = 銘柄ごとの行列)。
    # 以下の 6 項目は FANOUT の run の集計だけが値を持つ(SERIAL では既定値のまま)。
    # failed_message_count     再試行できない失敗・終端の失敗・行方不明で終えたメッセージの数
    # deferred_message_count   遮断器が入っていたため、取得をせずに見送ったメッセージの数
    # persistent_failed_message_count  失敗のうち、同じ銘柄が 2 日以上続けて失敗しているもの
    # recovered_message_count  前の評価の日まで失敗していた銘柄が、この日に成功した数
    # finalized_with_inflight  行列にメッセージが残ったまま集計した(翌日の dispatcher の救済)
    # previous_run_late_evaluated_count  前の run の集計の後に保存された評価の数(件数の差の説明)
    execution_mode: str = "SERIAL"
    failed_message_count: int = 0
    deferred_message_count: int = 0
    persistent_failed_message_count: int = 0
    recovered_message_count: int = 0
    finalized_with_inflight: bool = False
    previous_run_late_evaluated_count: int = 0


@dataclass(frozen=True)
class EvaluationRunOutcome:
    evaluated: list[EvaluationResult] = field(default_factory=list)
    skipped_due_to_data_error: list[tuple[str, int, str]] = field(default_factory=list)
    # Issue #113で追加。既存の呼び出し側(CLI・テスト)は上2つだけを参照するため、
    # 既定値付きで後方互換を保つ。
    summary: EvaluationRunSummary = field(default_factory=EvaluationRunSummary)
    # Issue #26: 予期しない例外で評価を止めた推奨の数(推奨1件ごとに数える)。例外が出ても
    # 残りの推奨の評価は続ける。0 でなければ evaluation_handler が run の最後(監査の記録の
    # 後)に例外を出し、Errors alarm を保つ。
    # ★ `EvaluationRunSummary` ではなくここに置く: summary は「全項目を監査の記録へ残す」
    # 契約(#113。tests/unit/test_evaluation_run_audit.py)を持ち、監査の記録は変えない
    # (MANAGER の判断)ため。
    unexpected_failure_count: int = 0
    # Issue #26: 推奨時点の株価が 0 以下で、評価できずに飛ばした推奨の数(推奨1件ごと)。
    # 保存しないため翌日以降も対象になり、毎回数える(上限を設けない。MANAGER の判断)。
    invalid_base_price_count: int = 0


class _MarketDataFetchError(Exception):
    """Issue #26: 株価の取得の失敗を、推奨1件に固有の例外と見分けるための内部の包み。

    `_run()` は推奨1件ごとの例外を受け止めて評価を続けるが、株価の取得の失敗
    (provider の障害)は受け止めず、元の例外のまま run から外へ伝える
    (Issue #59 Phase B2 の契約)。この型は service の外へ出ない。
    """

    def __init__(self, original: Exception) -> None:
        super().__init__(type(original).__name__)
        self.original = original


class MarketDataFetchFailedError(Exception):
    """Issue #53: 銘柄の単位の評価(`evaluate_stock_entries`)で、株価の取得に失敗したこと。

    `original` は provider の元の例外。分類(再試行できるか)は呼び出し側が F-40 の
    `classify_provider_failure()` で行う。本文は型名だけ(銘柄・金額を含めない)。
    """

    def __init__(self, original: Exception) -> None:
        super().__init__(type(original).__name__)
        self.original = original


@dataclass(frozen=True)
class StockEvaluationEntry:
    """Issue #53: 1 銘柄のメッセージに載る、推奨 1 件の未評価の期間(予定の行から作る)。"""

    recommendation_id: str
    recommended_at: dt.datetime
    recommendation_type: RecommendationType
    business_horizons: tuple[int, ...] = ()
    calendar_horizons: tuple[int, ...] = ()


def _pending_pair_count(pending: Sequence[_PendingWork]) -> int:
    return sum(
        len(work.business_horizons) + (1 if work.calendar_horizon is not None else 0)
        for work in pending
    )


@dataclass(frozen=True)
class StockEvaluationOutcome:
    """Issue #53: 1 銘柄の評価の結果(件数だけ)。"""

    due_pairs: int
    recommendations: int
    recommendations_scanned: int
    evaluated: int
    business_evaluated: int
    calendar_evaluated: int
    skipped: int
    business_skipped: int
    calendar_skipped: int
    concurrent_conflicts: int
    aggregate_commit_failures: int
    unexpected_failures: int
    invalid_base_prices: int
    missing: int
    provider_calls: int
    schedule_mark_failures: int
    budget_exhausted: bool


@dataclass
class _RunAccumulator:
    """run中に積み上げる結果。軸(営業日/暦日)ごとの内訳も保持する。"""

    evaluated: list[EvaluationResult] = field(default_factory=list)
    skipped: list[tuple[str, int, str]] = field(default_factory=list)
    business_evaluated: int = 0
    calendar_evaluated: int = 0
    business_skipped: int = 0
    calendar_skipped: int = 0
    concurrent_conflicts: int = 0
    aggregate_commit_failures: int = 0
    unexpected_failures: int = 0
    invalid_base_prices: int = 0
    schedule_mark_failures: int = 0


@dataclass(frozen=True)
class _PendingWork:
    """1 Recommendationについて「dueかつ未評価」のホライズンだけを保持する軽量な作業単位。

    Recommendation本体(1件約20KB)は保持しない。本番6,000件規模でも
    この一覧のメモリは数MB以下に収まる。
    """

    recommendation_id: str
    recommended_at: dt.datetime
    # (horizon, evaluation_date)。評価日はPhase 1で算出済みの値をそのまま使い、
    # Phase 2で再計算しない(BusinessCalendar.add_business_days()は
    # count日ぶんの逐日走査であり、再計算はそのままCPUコストになる)。
    business_horizons: tuple[tuple[int, dt.date], ...]
    calendar_horizon: tuple[int, dt.date] | None

    @property
    def oldest_pending_evaluation_date(self) -> dt.date:
        """このRecommendationが持つ**未評価**horizonの中で最も古い評価基準日。

        backlogの消化順に使う。`recommended_at`(推奨日)で並べると
        「古い推奨から」にはなるが「**最も古い未処理horizonから**」にはならない。
        両者は backlog recovery 中に食い違う:

          推奨A: 推奨日は古いが 1/5/20日horizonは評価済みで、
                 未評価は60日horizonのみ(その評価基準日は最近)
          推奨B: 推奨日は新しいが 1日horizonが未評価
                 (その評価基準日はAの60日horizonより古い)

        この場合に先に処理すべきはBである。営業日軸と暦日軸の**両方**を
        対象に最小値を取る(暦日horizonだけが未評価というケースがあるため)。

        `_PendingWork`は「dueかつ未評価のhorizonが1つ以上ある」場合にのみ
        生成されるため、候補は必ず1つ以上ある。
        """
        dates = [evaluation_date for _, evaluation_date in self.business_horizons]
        if self.calendar_horizon is not None:
            dates.append(self.calendar_horizon[1])
        return min(dates)


@dataclass
class _ScheduleGroup:
    """Issue #52 INDEXED: 予定の行を推奨ごとにまとめたもの(推奨の本体は読まない)。"""

    recommended_at: dt.datetime
    recommendation_type: RecommendationType
    business: set[int] = field(default_factory=set)
    calendar: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class _ShadowComparison:
    missing: int
    extra: int
    indexed_due: int
    indexed_already_evaluated: int


def _pair_set(pending: Sequence[_PendingWork]) -> set[tuple[str, str, int]]:
    pairs: set[tuple[str, str, int]] = set()
    for work in pending:
        for horizon, _date in work.business_horizons:
            pairs.add((work.recommendation_id, "business", horizon))
        if work.calendar_horizon is not None:
            pairs.add((work.recommendation_id, "calendar", work.calendar_horizon[0]))
    return pairs


def _latest_bar_on_or_before(bars: list[PriceBar], target: dt.date) -> PriceBar | None:
    candidates = [b for b in bars if b.date <= target]
    if not candidates:
        return None
    return max(candidates, key=lambda b: b.date)


def _return_pct(base: Decimal, current: Decimal) -> float:
    return float((current - base) / base * 100)


def _chunked(values: Sequence[_PendingWork], size: int) -> Iterator[Sequence[_PendingWork]]:
    for i in range(0, len(values), size):
        yield values[i : i + size]


class _StockGuardedRepository:
    """Issue #53: 銘柄の単位の評価で、メッセージの銘柄と違う推奨を評価しないための薄い包み。

    `get_many()` の結果から、銘柄コードの違う推奨を除く(除いた数を `mismatched` に数える)。
    評価の側では「読めなかった」推奨として missing に 1 回だけ数えられ、組は未評価のまま残る。
    """

    def __init__(self, inner: RecommendationRepository, stock_code: str) -> None:
        self._inner = inner
        self._stock_code = stock_code
        self.fetched = 0
        self.mismatched = 0

    def get_many(self, recommendation_ids: Sequence[str]) -> dict[str, Recommendation]:
        found = self._inner.get_many(list(recommendation_ids))
        self.fetched += len(found)
        kept: dict[str, Recommendation] = {}
        for recommendation_id, recommendation in found.items():
            if recommendation.stock_code == self._stock_code:
                kept[recommendation_id] = recommendation
            else:
                self.mismatched += 1
        return kept


class RecommendationEvaluationService:
    def __init__(
        self,
        market_data_provider: MarketDataProvider,
        config: AppConfig,
        business_calendar: BusinessCalendar,
        recommendation_repository: RecommendationRepository | None = None,
        evaluation_repository: EvaluationResultRepository | None = None,
        benchmark_symbol: str = DEFAULT_BENCHMARK_SYMBOL,
        aggregate_store: WeeklyEvaluationAggregateStore | None = None,
        aggregate_write: bool | None = None,
        schedule_store: EvaluationScheduleStore | None = None,
        selection_mode: SelectionMode | None = None,
    ) -> None:
        self._market_data = market_data_provider
        self._config = config
        self._calendar = business_calendar
        self._recommendations = recommendation_repository or RecommendationRepository()
        self._evaluations = evaluation_repository or EvaluationResultRepository()
        self._benchmark_symbol = benchmark_symbol
        # Issue #537: 既定は環境変数(WEEKLY_AGGREGATE_WRITE_ENABLED)。未設定 = 従来どおり
        # insert_if_absent。
        self._aggregate_write = (
            aggregate_write_enabled() if aggregate_write is None else aggregate_write
        )
        self._aggregate_store = aggregate_store
        # Issue #52: 既定は環境変数(EVALUATION_SELECTION_MODE)。未設定 = FULL_SCAN(今と同じ)。
        # 予定の表(schedule_store)を渡さず、EVALUATION_SCHEDULE_WRITE_ENABLED も true でない
        # FULL_SCAN では、済みの印を付けない(今と同じ動作)。SHADOW / INDEXED と、書込が
        # 有効な FULL_SCAN は予定の表が要るので、渡されなければ既定の工場で作る。
        self._selection_mode = (
            selection_mode_from_env() if selection_mode is None else selection_mode
        )
        if schedule_store is None and (
            self._selection_mode is not SelectionMode.FULL_SCAN or schedule_write_enabled()
        ):
            schedule_store = build_evaluation_schedule_store()
        self._schedule_store = schedule_store

    # --- 公開エントリポイント --------------------------------------------

    def run_due_evaluations(
        self, now: dt.datetime, budget: TimeBudget | None = None
    ) -> EvaluationRunOutcome:
        """営業日ベースホライズンのみを評価する(既存API・CLI互換)。

        Lambdaからは`run_due_evaluations_single_pass()`を使うこと
        (営業日と暦日でRecommendationを2回走査しないため)。
        """
        return self._run(
            now,
            include_business=True,
            calendar_horizon_days=None,
            budget=budget or TimeBudget(),
        )

    def run_due_calendar_evaluations(
        self,
        now: dt.datetime,
        horizon_days: int = _CALENDAR_HORIZON_DAYS,
        budget: TimeBudget | None = None,
    ) -> EvaluationRunOutcome:
        """振り返り機能改修: JST暦日ベースの定点評価(既定7暦日後)を実行する。

        既存の営業日ベース評価(run_due_evaluations)とは別軸のホライズンであり、
        週次改善レビュー(weekly_improvement_review_service)の分析対象データを
        作る目的で全RecommendationTypeを対象に実行する。JST境界バグ(now.date()を
        UTC-aware datetimeへ直接呼ぶと深夜0時〜9時の間に前日扱いされる不具合、
        決算日修正で確立済みの原則)を避けるため、domain.jstのto_jst/
        evaluation_date_jst経由でのみ暦日を扱う。
        """
        return self._run(
            now,
            include_business=False,
            calendar_horizon_days=horizon_days,
            budget=budget or TimeBudget(),
        )

    def run_due_evaluations_single_pass(
        self,
        now: dt.datetime,
        calendar_horizon_days: int = _CALENDAR_HORIZON_DAYS,
        budget: TimeBudget | None = None,
    ) -> EvaluationRunOutcome:
        """営業日ホライズンと暦日ホライズンを**Recommendationの1パス**で処理する。

        Issue #113: 従来はハンドラが`run_due_evaluations()`と
        `run_due_calendar_evaluations()`を順に呼び、1回のLambda実行で
        `jstock-recommendations`(約118MB)を**2回**フルScanしていた。
        さらに暦日評価が後段にあったため、前段のコスト増大に伴って
        暦日評価へ到達しなくなり、2026-08-13以降1件も生成されていなかった
        (12.4節の週次改善レビューが入力ゼロで空回りしていた直接原因)。

        本メソッドは1回の走査で両軸を収集するため、どちらか一方だけが
        飢餓状態になることが構造的に起こらない。
        """
        return self._run(
            now,
            include_business=True,
            calendar_horizon_days=calendar_horizon_days,
            budget=budget or TimeBudget(),
        )

    # --- 実行本体 ----------------------------------------------------------

    def _run(
        self,
        now: dt.datetime,
        *,
        include_business: bool,
        calendar_horizon_days: int | None,
        budget: TimeBudget,
    ) -> EvaluationRunOutcome:
        require_timezone_aware(now)
        started_at = time.monotonic()
        today_jst = evaluation_date_jst(now)

        shadow: _ShadowComparison | None = None
        if self._selection_mode is SelectionMode.INDEXED:
            # Issue #52: 2 つの表の全件を読まない。未評価で期日の来た予定の行だけを Query で
            # 読み、評価してよいかは今と同じ計算で判定する。評価済みの索引は空で始める
            # (run の中で保存した分の二重保存の防止にだけ使う)。
            index = CompletedHorizonIndex()
            pending, scanned, due_count, already_evaluated = self._collect_indexed_pending_work(
                today_jst,
                include_business=include_business,
                calendar_horizon_days=calendar_horizon_days,
            )
        else:
            # Phase 0: 評価済み索引をrun開始時に1回だけ構築する(Issue #113 原因1)。
            index = self._evaluations.load_completed_horizon_index()

            # Phase 1: Recommendationを1回だけストリーミング走査し、
            # 「dueかつ未評価」の軽量な作業一覧を作る(本体は保持しない。原因2)。
            pending, scanned, due_count, already_evaluated = self._collect_pending_work(
                today_jst,
                index,
                include_business=include_business,
                calendar_horizon_days=calendar_horizon_days,
            )
            if self._selection_mode is SelectionMode.SHADOW:
                shadow = self._compare_with_schedule(
                    pending,
                    today_jst,
                    include_business=include_business,
                    calendar_horizon_days=calendar_horizon_days,
                )
        # backlogは「最も古い未処理horizonを持つRecommendation」から消化する
        # (古い評価をskipしない)。**推奨日順ではない**——推奨日が古くても
        # 未評価horizonの評価基準日が新しいことがあり、両者は
        # backlog recovery中に食い違う(_PendingWork.oldest_pending_evaluation_date参照)。
        # 同着は recommended_at → recommendation_id で決定的に解決する。
        pending.sort(
            key=lambda work: (
                work.oldest_pending_evaluation_date,
                work.recommended_at,
                work.recommendation_id,
            )
        )

        logger.info(
            "evaluation scan done: scanned=%d due_horizons=%d already_evaluated=%d "
            "pending_horizons=%d pending_recommendations=%d elapsed_ms=%d",
            scanned,
            due_count,
            already_evaluated,
            due_count - already_evaluated,
            len(pending),
            int((time.monotonic() - started_at) * 1000),
        )

        # Phase 2: 予算の許す範囲で古い順に評価する。
        market_data = RunScopedMarketDataCache(self._market_data, upper_bound=today_jst)
        acc = _RunAccumulator()
        try:
            missing, budget_exhausted = self._evaluate_pending_list(
                pending, now, index, market_data, acc, budget, started_at
            )
        except _MarketDataFetchError as failure:
            # Issue #59 Phase B2 の契約: 株価の取得の失敗は、元の例外のまま run から外へ伝える。
            raise failure.original from None

        summary = EvaluationRunSummary(
            due_count=due_count,
            already_evaluated_count=already_evaluated,
            pending_count=due_count - already_evaluated,
            pending_recommendation_count=len(pending),
            evaluated_count=len(acc.evaluated),
            skipped_due_to_data_error_count=len(acc.skipped),
            business_evaluated_count=acc.business_evaluated,
            calendar_evaluated_count=acc.calendar_evaluated,
            concurrent_conflict_count=acc.concurrent_conflicts,
            aggregate_commit_failed_count=acc.aggregate_commit_failures,
            selection_mode=self._selection_mode.value,
            schedule_mark_failed_count=acc.schedule_mark_failures,
            shadow_missing_count=shadow.missing if shadow is not None else None,
            shadow_extra_count=shadow.extra if shadow is not None else None,
            shadow_indexed_due_count=shadow.indexed_due if shadow is not None else None,
            shadow_indexed_already_evaluated_count=(
                shadow.indexed_already_evaluated if shadow is not None else None
            ),
            business_skipped_count=acc.business_skipped,
            calendar_skipped_count=acc.calendar_skipped,
            backlog_remaining=(due_count - already_evaluated) - len(acc.evaluated),
            budget_exhausted=budget_exhausted,
            recommendations_scanned=scanned,
            missing_recommendation_count=missing,
            provider_call_count=market_data.provider_call_count,
            duration_ms=int((time.monotonic() - started_at) * 1000),
        )
        return EvaluationRunOutcome(
            evaluated=acc.evaluated,
            skipped_due_to_data_error=acc.skipped,
            summary=summary,
            unexpected_failure_count=acc.unexpected_failures,
            invalid_base_price_count=acc.invalid_base_prices,
        )

    def _evaluate_pending_list(
        self,
        pending: Sequence[_PendingWork],
        now: dt.datetime,
        index: CompletedHorizonIndex,
        market_data: RunScopedMarketDataCache,
        acc: _RunAccumulator,
        budget: TimeBudget,
        started_at: float,
        repository: RecommendationRepository | _StockGuardedRepository | None = None,
    ) -> tuple[int, bool]:
        """予算の許す範囲で `pending` を順に評価する。戻り値: (missing, budget_exhausted)。

        Issue #53: SERIAL の run と、銘柄の単位の評価(FANOUT の worker)の両方が使う
        (評価の内容を 2 か所に書かない)。株価の取得の失敗は `_MarketDataFetchError` のまま外へ
        出す(包みを外すのは呼び出し側)。
        """
        missing = 0
        processed = 0
        budget_exhausted = False
        reader = repository or self._recommendations

        for chunk in _chunked(pending, _FETCH_CHUNK_SIZE):
            if budget.exhausted():
                budget_exhausted = True
                break
            recommendations = reader.get_many([work.recommendation_id for work in chunk])
            for work in chunk:
                # 予算判定はRecommendation単位で行う。開始した1件は
                # 全horizonを終えてから次の判定へ進む(中途半端な状態で切らない)。
                if budget.exhausted():
                    budget_exhausted = True
                    break
                recommendation = recommendations.get(work.recommendation_id)
                if recommendation is None:
                    # Phase 1とPhase 2の間に削除された等。取得失敗と区別して記録する。
                    missing += 1
                    continue
                # Issue #26: 推奨1件の予期しない例外で run 全体を止めない(以前は、古い順に
                # 処理する先頭の1件が毎回例外を出し、その後ろの推奨が毎日評価されなかった)。
                # 例外の前に保存できたホライズンは保存済みのまま残り、残りは翌日に再試行される
                # (保存は1件ごとの条件付き insert で、途中の状態は無い)。件数は summary に
                # 残し、evaluation_handler が run の最後に例外へ戻す(Errors alarm を保つ)。
                # ★ 株価の取得の失敗(provider の障害)は受け止めず、今までどおり外へ
                # 伝える(Issue #59 Phase B2 の契約。「データ無し」へ潰さない・障害中に推奨ごとに
                # provider を叩き続けない)。受け止めるのは、それ以外の推奨1件に固有の例外だけ。
                try:
                    self._evaluate_pending_work(work, recommendation, now, index, market_data, acc)
                except _MarketDataFetchError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 1件の失敗で残りの評価を止めない
                    acc.unexpected_failures += 1
                    # 推奨の識別子(uuid。銘柄コードを含まない)と例外の型名だけを出す。
                    # 例外の本文は出さない(銘柄・金額を含みうるため)。
                    logger.warning(
                        "evaluation failed for one recommendation; continuing "
                        "recommendation_id=%s exception=%s",
                        recommendation.recommendation_id,
                        type(exc).__name__,
                    )
                processed += 1
                if processed % _PROGRESS_LOG_INTERVAL == 0:
                    logger.info(
                        "evaluation progress: processed=%d/%d evaluated=%d skipped=%d "
                        "provider_calls=%d elapsed_ms=%d",
                        processed,
                        len(pending),
                        len(acc.evaluated),
                        len(acc.skipped),
                        market_data.provider_call_count,
                        int((time.monotonic() - started_at) * 1000),
                    )
            if budget_exhausted:
                break
        return missing, budget_exhausted

    def _due_pending_work_for_entries(
        self,
        entries: Sequence[StockEvaluationEntry],
        today_jst: dt.date,
        calendar_horizon_days: int,
    ) -> list[_PendingWork]:
        """Issue #53: メッセージの組のうち、今日までに期日が来た組だけを残す(起点の古い順)。

        判定は SERIAL の INDEXED と同じ計算(`_due_business_horizons_at` と暦日の期日 ≦ 今日)。
        worker の評価と、dispatcher の「配った時点の期日の来た組の数」(C1)の両方が使う。
        """
        pending: list[_PendingWork] = []
        for entry in entries:
            business: list[tuple[int, dt.date]] = []
            wanted = set(entry.business_horizons)
            if wanted:
                for horizon, evaluation_date in self._due_business_horizons_at(
                    entry.recommended_at, entry.recommendation_type, today_jst
                ):
                    if horizon in wanted:
                        business.append((horizon, evaluation_date))
            calendar_horizon: tuple[int, dt.date] | None = None
            if calendar_horizon_days in entry.calendar_horizons:
                target = calendar_evaluation_date(entry.recommended_at, calendar_horizon_days)
                if target <= today_jst:
                    calendar_horizon = (calendar_horizon_days, target)
            if business or calendar_horizon is not None:
                pending.append(
                    _PendingWork(
                        recommendation_id=entry.recommendation_id,
                        recommended_at=entry.recommended_at,
                        business_horizons=tuple(business),
                        calendar_horizon=calendar_horizon,
                    )
                )
        pending.sort(key=lambda work: (work.recommended_at, work.recommendation_id))
        return pending

    def count_due_pairs(
        self,
        entries: Sequence[StockEvaluationEntry],
        now: dt.datetime,
        *,
        calendar_horizon_days: int,
    ) -> tuple[int, int]:
        """Issue #53: 期日の来た組の数と推奨の数を返す(株価を取得しない・何も書かない)。

        dispatcher が配る時点で数え、run の pending_count の元にする(SERIAL の「開始の時点で
        期日が来ていた未評価の組の数」と同じ意味。終わらなかったメッセージの組も含めるため)。
        """
        require_timezone_aware(now)
        pending = self._due_pending_work_for_entries(
            entries, evaluation_date_jst(now), calendar_horizon_days
        )
        return _pending_pair_count(pending), len(pending)

    def evaluate_stock_entries(
        self,
        stock_code: str,
        entries: Sequence[StockEvaluationEntry],
        now: dt.datetime,
        *,
        calendar_horizon_days: int,
        budget: TimeBudget | None = None,
    ) -> StockEvaluationOutcome:
        """Issue #53: 1 銘柄のメッセージの組を評価する(FANOUT の worker の入口)。

        * 評価してよいかの判定は、SERIAL の INDEXED と同じ計算で改めて行う
          (`_due_business_horizons_at` と暦日の期日 ≦ 今日)。メッセージの組は候補にすぎない。
        * 推奨は**起点の古い順**に評価する。run の単位の株価の cache は「最初の要求の起点から
          今日まで」を 1 回で取るので、この銘柄の取得は 1 回、ベンチマークも 1 回で済む。
        * 評価・保存・済みの印は SERIAL と同じ部品(`_evaluate_pending_work`)で行う。
        * 株価の取得の失敗は `MarketDataFetchFailedError` で外へ出す(分類は呼び出し側)。
        * `stock_code` は照合にだけ使う(推奨の銘柄と違えば、その推奨は評価せず missing に数える)。
        """
        require_timezone_aware(now)
        started_at = time.monotonic()
        today_jst = evaluation_date_jst(now)
        pending = self._due_pending_work_for_entries(entries, today_jst, calendar_horizon_days)
        due_pairs = _pending_pair_count(pending)

        market_data = RunScopedMarketDataCache(self._market_data, upper_bound=today_jst)
        acc = _RunAccumulator()
        guarded = _StockGuardedRepository(self._recommendations, stock_code)
        try:
            missing, budget_exhausted = self._evaluate_pending_list(
                pending,
                now,
                CompletedHorizonIndex(),
                market_data,
                acc,
                budget or TimeBudget(),
                started_at,
                repository=guarded,
            )
        except _MarketDataFetchError as failure:
            raise MarketDataFetchFailedError(failure.original) from None
        return StockEvaluationOutcome(
            due_pairs=due_pairs,
            recommendations=len(pending),
            recommendations_scanned=guarded.fetched,
            evaluated=len(acc.evaluated),
            business_evaluated=acc.business_evaluated,
            calendar_evaluated=acc.calendar_evaluated,
            skipped=len(acc.skipped),
            business_skipped=acc.business_skipped,
            calendar_skipped=acc.calendar_skipped,
            concurrent_conflicts=acc.concurrent_conflicts,
            aggregate_commit_failures=acc.aggregate_commit_failures,
            unexpected_failures=acc.unexpected_failures,
            invalid_base_prices=acc.invalid_base_prices,
            missing=missing,  # 銘柄の違う推奨は、除かれた時点で missing に入っている
            provider_calls=market_data.provider_call_count,
            schedule_mark_failures=acc.schedule_mark_failures,
            budget_exhausted=budget_exhausted,
        )

    def _collect_pending_work(
        self,
        today_jst: dt.date,
        index: CompletedHorizonIndex,
        *,
        include_business: bool,
        calendar_horizon_days: int | None,
    ) -> tuple[list[_PendingWork], int, int, int]:
        """Recommendationを1回ストリーミング走査し、dueかつ未評価の作業一覧を作る。

        戻り値: (pending, scanned, due_count, already_evaluated_count)
        """
        pending: list[_PendingWork] = []
        scanned = 0
        due_count = 0
        already_evaluated = 0

        for recommendation in self._recommendations.iter_all():
            scanned += 1
            business_horizons: list[tuple[int, dt.date]] = []
            calendar_horizon: tuple[int, dt.date] | None = None

            if include_business:
                for horizon, evaluation_date in self._due_business_horizons(
                    recommendation, today_jst
                ):
                    due_count += 1
                    if index.has_business_horizon(recommendation.recommendation_id, horizon):
                        already_evaluated += 1
                    else:
                        business_horizons.append((horizon, evaluation_date))

            if calendar_horizon_days is not None:
                target = self._calendar_evaluation_date(recommendation, calendar_horizon_days)
                if target <= today_jst:
                    due_count += 1
                    if index.has_calendar_horizon(
                        recommendation.recommendation_id, calendar_horizon_days
                    ):
                        already_evaluated += 1
                    else:
                        calendar_horizon = (calendar_horizon_days, target)

            if business_horizons or calendar_horizon is not None:
                pending.append(
                    _PendingWork(
                        recommendation_id=recommendation.recommendation_id,
                        recommended_at=recommendation.recommended_at,
                        business_horizons=tuple(business_horizons),
                        calendar_horizon=calendar_horizon,
                    )
                )
            # ここでrecommendationへの参照を捨てる(ページ単位で解放させるため、
            # Recommendation本体をpendingへ持ち越さない)。

        return pending, scanned, due_count, already_evaluated

    def _collect_indexed_pending_work(
        self,
        today_jst: dt.date,
        *,
        include_business: bool,
        calendar_horizon_days: int | None,
    ) -> tuple[list[_PendingWork], int, int, int]:
        """Issue #52 INDEXED: 予定の行から「dueかつ未評価」の作業一覧を作る(全件を読まない)。

        戻り値は `_collect_pending_work()` と同じ形(pending, scanned, due_count,
        already_evaluated_count)。due_count / already_evaluated_count は今と同じ意味である
        (MANAGER の判断 #52 issuecomment-7994585332):
          already_evaluated_count = 数の行 `completed`(run の開始の時点)
          due_count               = それ + 開始の時点で期日が来ていた未評価の組の数
        ★ 数の行は 2 つの軸(営業日・暦日)の合計である。2 つの値が今と一致するのは、
          両方の軸を 1 回で評価する実行(`run_due_evaluations_single_pass`。Lambda・CLI の
          経路)である。片方の軸だけの実行では、already_evaluated_count に他方の軸の分が入る。
        scanned は、読んだ予定の行に現れた推奨の数。
        """
        store = self._require_schedule_store()
        completed = store.get_completed_count()
        until = today_jst + dt.timedelta(days=SCHEDULE_LOOKAHEAD_DAYS)
        groups: dict[str, _ScheduleGroup] = {}
        for entry in store.iter_pending(until):
            group = groups.get(entry.recommendation_id)
            if group is None:
                group = groups[entry.recommendation_id] = _ScheduleGroup(
                    recommended_at=entry.recommended_at,
                    recommendation_type=entry.recommendation_type,
                )
            if entry.axis == "business":
                group.business.add(entry.horizon)
            else:
                group.calendar.add(entry.horizon)

        pending: list[_PendingWork] = []
        pending_pairs = 0
        for recommendation_id, group in groups.items():
            business_horizons: list[tuple[int, dt.date]] = []
            if include_business and group.business:
                for horizon, evaluation_date in self._due_business_horizons_at(
                    group.recommended_at, group.recommendation_type, today_jst
                ):
                    if horizon in group.business:
                        business_horizons.append((horizon, evaluation_date))
            calendar_horizon: tuple[int, dt.date] | None = None
            if calendar_horizon_days is not None and calendar_horizon_days in group.calendar:
                target = calendar_evaluation_date(group.recommended_at, calendar_horizon_days)
                if target <= today_jst:
                    calendar_horizon = (calendar_horizon_days, target)
            if business_horizons or calendar_horizon is not None:
                pending_pairs += len(business_horizons) + (1 if calendar_horizon else 0)
                pending.append(
                    _PendingWork(
                        recommendation_id=recommendation_id,
                        recommended_at=group.recommended_at,
                        business_horizons=tuple(business_horizons),
                        calendar_horizon=calendar_horizon,
                    )
                )
        return pending, len(groups), completed + pending_pairs, completed

    def _compare_with_schedule(
        self,
        pending: Sequence[_PendingWork],
        today_jst: dt.date,
        *,
        include_business: bool,
        calendar_horizon_days: int | None,
    ) -> _ShadowComparison | None:
        """Issue #52 SHADOW: 全件の読取の集合と、予定の行から集めた集合を比べる(件数だけ)。

        比べる処理の失敗で評価を止めない(評価は全件の読取の集合で行う)。失敗したら None。
        """
        try:
            indexed, _scanned, indexed_due, indexed_already = self._collect_indexed_pending_work(
                today_jst,
                include_business=include_business,
                calendar_horizon_days=calendar_horizon_days,
            )
        except Exception as exc:  # noqa: BLE001 - 比べるだけの処理。評価は止めない
            logger.warning(
                "evaluation schedule shadow comparison failed exception=%s", type(exc).__name__
            )
            return None
        full_pairs = _pair_set(pending)
        indexed_pairs = _pair_set(indexed)
        comparison = _ShadowComparison(
            missing=len(full_pairs - indexed_pairs),
            extra=len(indexed_pairs - full_pairs),
            indexed_due=indexed_due,
            indexed_already_evaluated=indexed_already,
        )
        logger.info(
            "evaluation schedule shadow: missing=%d extra=%d indexed_due_horizons=%d "
            "indexed_already_evaluated=%d",
            comparison.missing,
            comparison.extra,
            comparison.indexed_due,
            comparison.indexed_already_evaluated,
        )
        return comparison

    def _require_schedule_store(self) -> EvaluationScheduleStore:
        if self._schedule_store is None:
            self._schedule_store = build_evaluation_schedule_store()
        return self._schedule_store

    def _mark_schedule_completed(
        self,
        recommendation_id: str,
        axis: ScheduleAxis,
        horizon: int,
        now: dt.datetime,
        acc: _RunAccumulator,
    ) -> None:
        """Issue #52: 評価の結果を保存した(または既にあった)組の予定の行を済みにする。

        評価の結果の `insert_if_absent` が返った後だけに呼ぶ(結果の無い「済み」を作らない)。
        予定の行が無い(移し替えの前)・既に済みのときは、何も書かない(数の行も増えない)。
        失敗しても評価は止めない(件数を残す。未評価のまま残った行は、翌日に同じ組を読み、
        `insert_if_absent` が False を返した後に済みにする)。
        ★ INDEXED では、済みの印だけが失敗して残った組を翌日にもう一度読み、`insert_if_absent`
          が False を返すため、その組は `concurrent_conflict_count` に数えられる(並行の実行では
          ないが、同じ「既に保存済み」の経路を通る)。
        """
        if self._schedule_store is None:
            return
        try:
            self._schedule_store.mark_completed(
                build_schedule_id(recommendation_id, axis, horizon), now
            )
        except Exception as exc:  # noqa: BLE001 - best-effort。評価の保存は済んでいる
            acc.schedule_mark_failures += 1
            logger.warning(
                "evaluation schedule mark failed; evaluation is saved "
                "recommendation_id=%s axis=%s horizon=%d exception=%s",
                recommendation_id,
                axis,
                horizon,
                type(exc).__name__,
            )

    def _evaluate_pending_work(
        self,
        work: _PendingWork,
        recommendation: Recommendation,
        now: dt.datetime,
        index: CompletedHorizonIndex,
        market_data: RunScopedMarketDataCache,
        acc: _RunAccumulator,
    ) -> None:
        # start_date(評価期間の起点)。Issue #389(#66 F-L3)により、
        # V2_CUTOVER_AT以降のRecommendationはJST暦日、それ未満は従来どおり
        # UTC暦日のまま(v1は【意図的に変更しない】。Issue #23参照)。
        # 「営業日評価はUTC暦日、暦日評価はJST暦日」という非対称はv1のみに残り、
        # v2では両軸ともJST暦日に揃う。
        if recommendation.price_at_recommendation <= 0:
            self._skip_invalid_base_price(work, recommendation, acc)
            return
        start_date, semantics_version = resolve_business_day_zero(recommendation.recommended_at)
        for horizon, evaluation_date in work.business_horizons:
            result = self._evaluate_one(
                recommendation,
                start_date,
                evaluation_date,
                now,
                market_data,
                horizon_business_days=horizon,
                semantics_version=semantics_version,
            )
            if result is None:
                acc.skipped.append(
                    (
                        recommendation.stock_code,
                        horizon,
                        "評価時点の株価データが取得できませんでした",
                    )
                )
                acc.business_skipped += 1
                continue
            # Issue #71 F-C12: 無条件 upsert から条件付き insert へ。★ ここが本修正の肝。
            # CompletedHorizonIndex は run 開始時の 1 回読みであり、**別実行が
            # その後に保存した分は見えない**。事前確認を通っても競合しうる。
            if not self._evaluations.insert_if_absent(result):
                self._record_conflict(
                    recommendation, horizon, axis="business", semantics_version=semantics_version
                )
                index.record_business_horizon(recommendation.recommendation_id, horizon)
                self._mark_schedule_completed(
                    recommendation.recommendation_id, "business", horizon, now, acc
                )
                acc.concurrent_conflicts += 1
                continue
            index.record_business_horizon(recommendation.recommendation_id, horizon)
            self._mark_schedule_completed(
                recommendation.recommendation_id, "business", horizon, now, acc
            )
            acc.evaluated.append(result)
            acc.business_evaluated += 1

        if work.calendar_horizon is None:
            return
        horizon_days, target_evaluation_date = work.calendar_horizon
        recommendation_date_jst = to_jst(recommendation.recommended_at).date()
        result = self._evaluate_one(
            recommendation,
            recommendation_date_jst,
            target_evaluation_date,
            now,
            market_data,
            horizon_calendar_days=horizon_days,
        )
        if result is None:
            acc.skipped.append(
                (
                    recommendation.stock_code,
                    horizon_days,
                    "評価時点の株価データが取得できませんでした",
                )
            )
            acc.calendar_skipped += 1
            return
        inserted = self._insert_calendar_result(result, recommendation, horizon_days, now, acc)
        if inserted is None:
            # Aggregate の更新に失敗した。EvaluationResult も保存していない(原子的整合)。
            # index へ載せない = 翌日の日次実行で再試行される。評価済みとして数えない。
            acc.skipped.append(
                (
                    recommendation.stock_code,
                    horizon_days,
                    "週次評価集計の更新に失敗したため保存していません(翌日に再試行します)",
                )
            )
            acc.calendar_skipped += 1
            return
        if not inserted:
            self._record_conflict(recommendation, horizon_days, axis="calendar")
            index.record_calendar_horizon(recommendation.recommendation_id, horizon_days)
            self._mark_schedule_completed(
                recommendation.recommendation_id, "calendar", horizon_days, now, acc
            )
            acc.concurrent_conflicts += 1
            return
        index.record_calendar_horizon(recommendation.recommendation_id, horizon_days)
        self._mark_schedule_completed(
            recommendation.recommendation_id, "calendar", horizon_days, now, acc
        )
        acc.evaluated.append(result)
        acc.calendar_evaluated += 1

    @staticmethod
    def _skip_invalid_base_price(
        work: _PendingWork, recommendation: Recommendation, acc: _RunAccumulator
    ) -> None:
        """Issue #26: 推奨時点の株価が0以下の推奨は、評価の基準が無いので評価しない。

        株価の取得(外部の呼出し)の前に判定する。期日を迎えた未評価のホライズンごとに
        既存の「飛ばした」一覧へ理由付きで載せ、推奨1件につき`invalid_base_prices`を1増やす。
        保存しないため、翌日以降も対象になる(上限を設けない。MANAGER の判断)。
        LINE では知らせない(USER 決定)。WARNING には推奨の識別子だけを出す。
        """
        reason = "推奨時点の株価が0以下のため評価できません"
        for horizon, _evaluation_date in work.business_horizons:
            acc.skipped.append((recommendation.stock_code, horizon, reason))
            acc.business_skipped += 1
        if work.calendar_horizon is not None:
            acc.skipped.append((recommendation.stock_code, work.calendar_horizon[0], reason))
            acc.calendar_skipped += 1
        acc.invalid_base_prices += 1
        logger.warning(
            "evaluation recommendation price not positive; skipped recommendation_id=%s",
            recommendation.recommendation_id,
        )

    def _insert_calendar_result(
        self,
        result: EvaluationResult,
        recommendation: Recommendation,
        horizon_days: int,
        now: dt.datetime,
        acc: _RunAccumulator,
    ) -> bool | None:
        """暦日評価 1 件を保存する。True = 保存した / False = 既に存在した / None = 保存しなかった。

        Issue #537(USER 決定 Q-1 / Q-2): 週次改善レビューが読む評価(暦日 =
          evaluation_horizon_days)は、
        設定が有効なら、EvaluationResult の条件付き insert と週次評価集計(Aggregate)の加算・
          marker を
        **1 回の Transaction** で行う(insert に成功した実行だけが加算する = 二重加算しない)。
        Aggregate の更新に失敗したら EvaluationResult も保存しない(None)。
        設定が無効(既定)/ 週次レビューの対象でないホライズンは、従来どおりの `insert_if_absent`。
        """
        if not self._aggregate_write or horizon_days != (
            self._config.review_improvement.evaluation_horizon_days
        ):
            return self._evaluations.insert_if_absent(result)
        if self._aggregate_store is None:
            self._aggregate_store = build_weekly_evaluation_aggregate_store(
                evaluation_inserter=self._evaluations.insert_if_absent
            )
        try:
            return self._aggregate_store.commit_evaluation(
                result, recommendation.recommendation_type, recommendation.rule_version, now
            )
        except Exception as exc:  # noqa: BLE001 - 種別を問わず「保存しない」に倒す(rollback の契約)
            acc.aggregate_commit_failures += 1
            # 例外の本文は出さない(識別子・内部情報を増やさない)。型名だけを残す。
            logger.warning(
                "evaluation aggregate commit failed horizon=%d exception=%s (evaluation not saved)",
                horizon_days,
                type(exc).__name__,
            )
            return None

    def _record_conflict(
        self,
        recommendation: Recommendation,
        horizon: int,
        *,
        axis: str,
        semantics_version: str = EVALUATION_SEMANTICS_V1,
    ) -> None:
        """条件付き insert が弾かれたとき、既存結果を読んで記録する(Issue #71 F-C12)。

        ★ 黙って握りつぶさない。弾かれたのは「別実行が同じ評価を先に保存した」
        という**正常な競合**だが、起きた事実が見えないと、保存成功数と
        評価対象数の差を後から説明できなくなる。

        ★ 既存結果は読むだけで、**上書きしない**。先に保存した側の値が正である
        (どちらも同じ入力・同じ意味論で計算しているため値は一致するはずだが、
        一致を前提に上書きしてよい理由にはならない)。
        """
        key = build_evaluation_id(
            recommendation.recommendation_id,
            horizon_business_days=horizon if axis == "business" else None,
            horizon_calendar_days=horizon if axis == "calendar" else None,
            semantics_version=semantics_version,
        )
        existing = self._evaluations.get(key)
        logger.info(
            "evaluation already stored by a concurrent run; skipping save "
            "recommendation_id=%s axis=%s horizon=%s semantics=%s existing_evaluated_at=%s",
            recommendation.recommendation_id,
            axis,
            horizon,
            semantics_version,
            existing.evaluated_at.isoformat() if existing is not None else "unknown",
        )

    # --- due判定 -----------------------------------------------------------

    def _horizons_for(self, recommendation_type: RecommendationType) -> list[int]:
        return evaluation_horizons_for(self._config, recommendation_type)

    def _due_business_horizons(
        self, recommendation: Recommendation, today_jst: dt.date
    ) -> list[tuple[int, dt.date]]:
        """到来済みの営業日horizonと、その評価基準日を返す。

        Issue #389(#66 F-L3): day-zero(start_date)はresolve_business_day_zero()
        で決まる(V2_CUTOVER_AT以降はJST暦日、それ未満はUTC暦日)。

        Issue #23(2026-08-28): 「評価を実施してよい日に達したか」の当日判定は
        JST暦日(JST calendar date)で行う。UTC暦日(now.date())だとJST 00:00〜
        08:59の実行(reconciler等の再実行)で前日扱いとなり、本来当日実施すべき
        評価が1日遅延する。

        Issue #113: `add_business_days()`はcount日ぶんの逐日走査であるため、
        horizonごとに起点から計算し直すとhorizon集合{1,5,20,60,120,250}で
        1推奨あたり約640日ぶんの走査になる(本番6,000件では数百万回)。
        (1) 直前のhorizonからの**差分だけ**進める
        (2) 未到来のhorizonが1つ見つかったら**打ち切る**
        の2点で削減する。(2)は`add_business_days()`がcountについて
        単調非減少であることに基づく(より長いhorizonの評価日が
        より早くなることはない)。
        """
        return self._due_business_horizons_at(
            recommendation.recommended_at, recommendation.recommendation_type, today_jst
        )

    def _due_business_horizons_at(
        self,
        recommended_at: dt.datetime,
        recommendation_type: RecommendationType,
        today_jst: dt.date,
    ) -> list[tuple[int, dt.date]]:
        """`_due_business_horizons()` の本体。推奨の本体を読まずに判定できるよう、
        判定に使う 2 つの値(推奨の時刻・種類)だけを受け取る(Issue #52 の INDEXED)。"""
        due: list[tuple[int, dt.date]] = []
        for horizon, evaluation_date in iter_business_evaluation_dates(
            recommended_at, self._horizons_for(recommendation_type), self._calendar
        ):
            if evaluation_date > today_jst:
                break
            due.append((horizon, evaluation_date))
        return due

    @staticmethod
    def _calendar_evaluation_date(recommendation: Recommendation, horizon_days: int) -> dt.date:
        return calendar_evaluation_date(recommendation.recommended_at, horizon_days)

    # --- 評価1件 -----------------------------------------------------------

    def _evaluate_one(
        self,
        recommendation: Recommendation,
        evaluation_start_date: dt.date,
        evaluation_date: dt.date,
        now: dt.datetime,
        market_data: RunScopedMarketDataCache,
        *,
        horizon_business_days: int | None = None,
        horizon_calendar_days: int | None = None,
        semantics_version: str = EVALUATION_SEMANTICS_V1,
    ) -> EvaluationResult | None:
        # evaluation_start_dateは呼び出し側が計算基準(営業日評価はUTC暦日、暦日評価は
        # JST暦日)に応じて算出済みの値をそのまま渡す。ここでrecommended_atから
        # 独自に日付を導出しない(呼び出し側ごとに基準が異なるタイムゾーンバグを防ぐ)。
        start = evaluation_start_date
        try:
            history = market_data.get_price_history(
                recommendation.stock_code, start, evaluation_date
            )
        except Exception as exc:
            raise _MarketDataFetchError(exc) from exc
        evaluation_bar = (
            None if history is None else _latest_bar_on_or_before(history.bars, evaluation_date)
        )
        if history is None or evaluation_bar is None:
            return None

        base_price = recommendation.price_at_recommendation
        price_at_evaluation = evaluation_bar.close
        price_return_pct = _return_pct(base_price, price_at_evaluation)

        period_bars = [b for b in history.bars if start <= b.date <= evaluation_date]
        max_gain_pct = (
            max(_return_pct(base_price, b.high) for b in period_bars) if period_bars else None
        )
        max_drawdown_pct = (
            min(_return_pct(base_price, b.low) for b in period_bars) if period_bars else None
        )

        reached_tentative, reached_standard, reached_aggressive, business_days_to_reach = (
            self._compute_buy_price_reach(recommendation, period_bars, start)
        )
        (
            reached_partial_profit_start,
            reached_recommended_limit,
            reached_full_profit_consideration,
            business_days_to_reach_sell,
        ) = self._compute_sell_price_reach(recommendation, period_bars, start)

        buy_price_based_return_pct = None
        if recommendation.buy_prices is not None and recommendation.buy_prices.standard is not None:
            standard_price = recommendation.buy_prices.standard.price
            if standard_price > 0:
                buy_price_based_return_pct = _return_pct(standard_price, price_at_evaluation)
            else:
                # Issue #26: 標準買付価格が0以下の推奨(2026-11-04以降、この1件の
                # DivisionByZeroで評価の run が毎日止まっていた)。この項目だけ None
                # (買付価格の無い推奨と同じ形)にし、評価の記録はほかの値で保存する。
                logger.warning(
                    "evaluation buy price base not positive; buy_price_based_return_pct "
                    "omitted recommendation_id=%s",
                    recommendation.recommendation_id,
                )

        benchmark_return_pct, excess_return_pct = self._compute_benchmark_returns(
            start, evaluation_date, price_return_pct, market_data
        )

        label, evidence = determine_evaluation_label(
            recommendation.recommendation_type,
            price_return_pct,
            excess_return_pct,
            max_drawdown_pct,
            self._config.evaluation,
        )

        return EvaluationResult(
            # Issue #71 F-C12: uuid4 から**決定的な一意キー**へ。
            # uuid のままだと、同じ評価を 2 実行が同時に保存しても
            # キーが違うため条件付き insert が両方成立してしまう。
            evaluation_id=build_evaluation_id(
                recommendation.recommendation_id,
                horizon_business_days=horizon_business_days,
                horizon_calendar_days=horizon_calendar_days,
                semantics_version=semantics_version,
            ),
            recommendation_id=recommendation.recommendation_id,
            horizon_business_days=horizon_business_days,
            horizon_calendar_days=horizon_calendar_days,
            evaluated_at=now,
            evaluation_date=evaluation_date,
            evaluation_semantics_version=semantics_version,
            price_at_evaluation=price_at_evaluation,
            price_return_pct=price_return_pct,
            buy_price_based_return_pct=buy_price_based_return_pct,
            max_gain_pct=max_gain_pct,
            max_drawdown_pct=max_drawdown_pct,
            reached_tentative_buy_price=reached_tentative,
            reached_standard_buy_price=reached_standard,
            reached_aggressive_buy_price=reached_aggressive,
            business_days_to_reach_price=business_days_to_reach,
            reached_partial_profit_start_price=reached_partial_profit_start,
            reached_recommended_limit_price=reached_recommended_limit,
            reached_full_profit_consideration_price=reached_full_profit_consideration,
            business_days_to_reach_sell_price=business_days_to_reach_sell,
            benchmark_symbol=self._benchmark_symbol if benchmark_return_pct is not None else None,
            benchmark_return_pct=benchmark_return_pct,
            excess_return_pct=excess_return_pct,
            evaluation_label=label,
            label_evidence=evidence,
        )

    def _compute_buy_price_reach(
        self, recommendation: Recommendation, period_bars: list[PriceBar], start: dt.date
    ) -> tuple[bool | None, bool | None, bool | None, int | None]:
        buy_prices = recommendation.buy_prices
        if buy_prices is None or not period_bars:
            return None, None, None, None

        sorted_bars = sorted(period_bars, key=lambda b: b.date)

        def _reached(price: Decimal | None) -> bool | None:
            if price is None:
                return None
            return any(b.low <= price for b in sorted_bars)

        def _first_reach_business_days(price: Decimal | None) -> int | None:
            if price is None:
                return None
            for bar in sorted_bars:
                if bar.low <= price:
                    return self._calendar.business_days_between(start, bar.date)
            return None

        standard_price = buy_prices.standard.price if buy_prices.standard else None
        return (
            _reached(buy_prices.entry.price if buy_prices.entry else None),
            _reached(standard_price),
            _reached(buy_prices.strong.price if buy_prices.strong else None),
            _first_reach_business_days(standard_price),
        )

    def _compute_sell_price_reach(
        self, recommendation: Recommendation, period_bars: list[PriceBar], start: dt.date
    ) -> tuple[bool | None, bool | None, bool | None, int | None]:
        sell_prices = recommendation.sell_prices
        if sell_prices is None or not period_bars:
            return None, None, None, None

        sorted_bars = sorted(period_bars, key=lambda b: b.date)

        def _reached(price: Decimal | None) -> bool | None:
            if price is None:
                return None
            return any(b.high >= price for b in sorted_bars)

        def _first_reach_business_days(price: Decimal | None) -> int | None:
            if price is None:
                return None
            for bar in sorted_bars:
                if bar.high >= price:
                    return self._calendar.business_days_between(start, bar.date)
            return None

        recommended_limit_price = (
            sell_prices.recommended_limit_price.price
            if sell_prices.recommended_limit_price
            else None
        )
        return (
            _reached(
                sell_prices.partial_profit_start_price.price
                if sell_prices.partial_profit_start_price
                else None
            ),
            _reached(recommended_limit_price),
            _reached(
                sell_prices.full_profit_consideration_price.price
                if sell_prices.full_profit_consideration_price
                else None
            ),
            _first_reach_business_days(recommended_limit_price),
        )

    def _compute_benchmark_returns(
        self,
        start: dt.date,
        evaluation_date: dt.date,
        price_return_pct: float,
        market_data: RunScopedMarketDataCache,
    ) -> tuple[float | None, float | None]:
        try:
            benchmark_history: PriceHistory | None = market_data.get_benchmark_price_history(
                self._benchmark_symbol, start, evaluation_date
            )
        except Exception as exc:
            raise _MarketDataFetchError(exc) from exc
        if benchmark_history is None:
            return None, None
        start_bar = _latest_bar_on_or_before(benchmark_history.bars, start)
        end_bar = _latest_bar_on_or_before(benchmark_history.bars, evaluation_date)
        if start_bar is None or end_bar is None:
            return None, None
        benchmark_return_pct = _return_pct(start_bar.close, end_bar.close)
        return benchmark_return_pct, price_return_pct - benchmark_return_pct
