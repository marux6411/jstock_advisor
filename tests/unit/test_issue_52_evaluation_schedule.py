"""Issue #52: 評価の予定の行(#48 の案 3 の (i))の契約を固定するテスト。

守ること(設計 #52 issuecomment-7983757568 / MANAGER の判断 7983789624 (y)・7994585332 (i)):

A. S-03(推奨の保存)の既存の呼び出し元の挙動 — 保存の成否・戻り値・例外 — を変えない。
   予定の行の書込は best-effort(失敗しても保存は成功のまま)。VALIDATION・ローカルでは書かない。
B. 数の行: (1) 同じ組を 2 回済みにしても数は 1 つだけ増える。(2) 条件が成り立たない時は、
   予定の行も数の行も書かれない。(3) INDEXED の 2 つの値(due / already_evaluated)が、
   同じ fixture の全件読取の値と一致する。
C. INDEXED は、全件の読取と同じ組を・同じ順で評価する(種類・v1/v2 の境・休業日・一部評価済み・
   config に無い期間)。SHADOW は差を 0 と数える。

AWS へは接続しない(DynamoDB は moto)。
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.business_calendar import BusinessCalendar
from jstock_advisor.domain.entities.enums import RecommendationType
from jstock_advisor.domain.entities.evaluation_schedule import (
    COMPLETED_COUNTER_ID,
    EvaluationScheduleEntry,
    build_schedule_id,
)
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.infrastructure.aws.evaluation_schedule_dynamodb import (
    PENDING_INDEX,
    DynamoEvaluationScheduleStore,
)
from jstock_advisor.infrastructure.evaluation_schedule_store import (
    SELECTION_MODE_ENV,
    WRITE_ENABLED_ENV,
    LocalEvaluationScheduleStore,
    SelectionMode,
    selection_mode_from_env,
)
from jstock_advisor.infrastructure.local_repository import recommendation_repository as s03
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    VALIDATION_FILE_NAME,
    RecommendationRepository,
)
from jstock_advisor.services import evaluation_schedule_service as schedule_service
from jstock_advisor.services.evaluation_schedule_service import (
    EvaluationScheduleBackfillService,
    EvaluationScheduleWriter,
    build_schedule_entries,
)
from jstock_advisor.services.recommendation_evaluation_service import (
    V2_CUTOVER_AT,
    RecommendationEvaluationService,
)
from tests.factories import build_recommendation
from tests.unit.test_evaluation_scalability import (
    _CountingEvaluationRepository,
    _CountingMarketDataProvider,
    _CountingRecommendationRepository,
    _daily_bars,
    _seed_evaluated,
)

_REGION = "ap-northeast-1"
_NOW = dt.datetime(2026, 12, 23, 3, 0, tzinfo=dt.UTC)  # JST 2026-12-23 12:00


@pytest.fixture
def config() -> AppConfig:
    return load_config()


@pytest.fixture
def calendar(config: AppConfig) -> BusinessCalendar:
    return BusinessCalendar.from_config(config.holiday_calendar)


def _rec(
    recommendation_id: str,
    recommended_at: dt.datetime,
    recommendation_type: RecommendationType = RecommendationType.BUY,
    price: str = "2200",
) -> Recommendation:
    return build_recommendation(
        recommendation_id=recommendation_id,
        stock_code="2914",
        recommended_at=recommended_at,
        recommendation_type=recommendation_type,
        price_at_recommendation=Decimal(price),
    )


# =============================================================================
# A. S-03 の契約(保存の成否・戻り値・例外を変えない)
# =============================================================================


class _RecordingHook:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self._error = error

    def __call__(self, recommendation: Recommendation) -> None:
        self.calls.append(recommendation.recommendation_id)
        if self._error is not None:
            raise self._error


def test_save_succeeds_and_returns_none_even_if_the_hook_raises(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hook = _RecordingHook(RuntimeError("schedule table unavailable"))
    repo = RecommendationRepository(store_dir=tmp_path, on_inserted=hook)
    recommendation = _rec("rec-a", _NOW)

    with caplog.at_level(logging.WARNING):
        result = repo.save(recommendation)  # type: ignore[func-returns-value]

    assert result is None
    assert repo.get("rec-a") == recommendation
    assert hook.calls == ["rec-a"]
    assert "recommendation inserted hook failed; recommendation is saved" in caplog.text
    assert "schedule table unavailable" not in caplog.text  # 例外の文言は出さない(型だけ)


def test_insert_if_absent_returns_true_even_if_the_hook_raises(tmp_path: Path) -> None:
    hook = _RecordingHook(RuntimeError("boom"))
    repo = RecommendationRepository(store_dir=tmp_path, on_inserted=hook)

    assert repo.insert_if_absent(_rec("rec-a", _NOW)) is True
    assert repo.get("rec-a") is not None
    assert hook.calls == ["rec-a"]


def test_duplicate_save_still_raises_value_error_and_does_not_call_the_hook(
    tmp_path: Path,
) -> None:
    hook = _RecordingHook()
    repo = RecommendationRepository(store_dir=tmp_path, on_inserted=hook)
    repo.save(_rec("rec-a", _NOW))

    with pytest.raises(ValueError, match="既に保存済み"):
        repo.save(_rec("rec-a", _NOW))
    assert hook.calls == ["rec-a"]


def test_insert_if_absent_false_does_not_call_the_hook(tmp_path: Path) -> None:
    hook = _RecordingHook()
    repo = RecommendationRepository(store_dir=tmp_path, on_inserted=hook)
    assert repo.insert_if_absent(_rec("rec-a", _NOW)) is True

    assert repo.insert_if_absent(_rec("rec-a", _NOW)) is False
    assert hook.calls == ["rec-a"]


def test_store_failure_propagates_unchanged_and_the_hook_is_not_called(tmp_path: Path) -> None:
    hook = _RecordingHook()
    repo = RecommendationRepository(store_dir=tmp_path, on_inserted=hook)

    class _FailingError(RuntimeError):
        pass

    def _fail(_item: Any) -> None:
        raise _FailingError("store down")

    repo._store.upsert = _fail  # type: ignore[method-assign,assignment]
    repo._store.insert_if_absent = _fail  # type: ignore[method-assign,assignment]

    with pytest.raises(_FailingError):
        repo.save(_rec("rec-a", _NOW))
    with pytest.raises(_FailingError):
        repo.insert_if_absent(_rec("rec-b", _NOW))
    assert hook.calls == []


def test_no_default_hook_off_lambda(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(WRITE_ENABLED_ENV, "true")
    assert RecommendationRepository(store_dir=tmp_path)._on_inserted is None


@pytest.fixture
def _fake_default_writer(monkeypatch: pytest.MonkeyPatch) -> object:
    sentinel = _RecordingHook()
    monkeypatch.setattr(schedule_service, "default_schedule_writer", lambda: sentinel)
    return sentinel


@pytest.mark.usefixtures("lambda_runtime_env")
def test_default_hook_on_lambda_only_for_the_production_table_with_the_flag(
    monkeypatch: pytest.MonkeyPatch, _fake_default_writer: object
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", _REGION)
    monkeypatch.delenv(WRITE_ENABLED_ENV, raising=False)
    assert RecommendationRepository()._on_inserted is None  # 既定 false = 書かない

    monkeypatch.setenv(WRITE_ENABLED_ENV, "true")
    assert RecommendationRepository()._on_inserted is _fake_default_writer
    validation = RecommendationRepository(file_name=VALIDATION_FILE_NAME, ttl_seconds=60)
    assert validation._on_inserted is None  # VALIDATION の推奨は評価しないので書かない
    assert RecommendationRepository(on_inserted=None)._on_inserted is None


def test_s03_module_does_not_import_services_at_module_level() -> None:
    """S-03(infrastructure)から services への向きの import を、関数の中だけに閉じる。"""
    source = Path(s03.__file__).read_text(encoding="utf-8")
    top_level = source.split("\ndef _default_inserted_hook", 1)[0]
    assert "jstock_advisor.services" not in top_level


# =============================================================================
# 予定の行の作り方(評価の側と同じ計算)
# =============================================================================


def test_schedule_entries_use_the_same_due_dates_as_the_evaluator(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    service = RecommendationEvaluationService(
        market_data_provider=_CountingMarketDataProvider(),
        config=config,
        business_calendar=calendar,
        recommendation_repository=_CountingRecommendationRepository([]),  # type: ignore[arg-type]
        evaluation_repository=_CountingEvaluationRepository(),  # type: ignore[arg-type]
    )
    far_future = dt.date(2030, 1, 1)
    for recommended_at in (
        V2_CUTOVER_AT - dt.timedelta(minutes=1),
        V2_CUTOVER_AT,
        dt.datetime(2026, 9, 18, 16, 0, tzinfo=dt.UTC),  # 連休の前の JST 深夜
    ):
        for recommendation_type in (RecommendationType.BUY, RecommendationType.SELL):
            recommendation = _rec("rec-x", recommended_at, recommendation_type)
            entries = build_schedule_entries(recommendation, config, calendar)
            business = [(e.horizon, e.due_date) for e in entries if e.axis == "business"]
            assert business == service._due_business_horizons(recommendation, far_future)
            calendar_entries = [e for e in entries if e.axis == "calendar"]
            days = config.review_improvement.evaluation_horizon_days
            assert [(e.horizon, e.due_date) for e in calendar_entries] == [
                (days, service._calendar_evaluation_date(recommendation, days))
            ]


def test_writer_failure_is_counted_and_logged_without_raising(
    config: AppConfig, caplog: pytest.LogCaptureFixture
) -> None:
    class _Down(LocalEvaluationScheduleStore):
        def put_if_absent(self, entry: EvaluationScheduleEntry) -> bool:
            raise ConnectionError("network")

    writer = EvaluationScheduleWriter(lambda: _Down(), lambda: config)
    with caplog.at_level(logging.WARNING):
        writer(_rec("rec-a", _NOW))

    assert writer.failure_count == 1
    assert "evaluation schedule write failed; recommendation is saved" in caplog.text
    assert "exception=ConnectionError" in caplog.text


def test_writer_writes_one_row_per_horizon(config: AppConfig) -> None:
    store = LocalEvaluationScheduleStore()
    writer = EvaluationScheduleWriter(lambda: store, lambda: config)
    writer(_rec("rec-a", _NOW, RecommendationType.SELL))
    writer(_rec("rec-a", _NOW, RecommendationType.SELL))  # 再試行でも行は増えない

    # SELL: [5, 20, 60] ∪ 共通 [1, 5, 20, 60, 120, 250] = 6 期間 + 暦日 1
    assert store.entry_count() == 7
    assert writer.failure_count == 0


def test_selection_mode_defaults_to_full_scan_and_rejects_unknown_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SELECTION_MODE_ENV, raising=False)
    assert selection_mode_from_env() is SelectionMode.FULL_SCAN
    monkeypatch.setenv(SELECTION_MODE_ENV, "INDEXED")
    assert selection_mode_from_env() is SelectionMode.INDEXED
    monkeypatch.setenv(SELECTION_MODE_ENV, "indexed")
    with pytest.raises(ValueError, match=SELECTION_MODE_ENV):
        selection_mode_from_env()


# =============================================================================
# B. 数の行(local と DynamoDB で同じ契約)
# =============================================================================


def _entry(recommendation_id: str = "rec-a", horizon: int = 5) -> EvaluationScheduleEntry:
    return EvaluationScheduleEntry(
        recommendation_id=recommendation_id,
        axis="business",
        horizon=horizon,
        due_date=dt.date(2026, 12, 1),
        recommended_at=dt.datetime(2026, 11, 20, tzinfo=dt.UTC),
        recommendation_type=RecommendationType.BUY,
        stock_code="2914",
    )


@pytest.fixture
def dynamo_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[DynamoEvaluationScheduleStore]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", _REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        client.create_table(
            TableName="test-evaluation_schedule",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "schedule_id", "AttributeType": "S"},
                {"AttributeName": "pending", "AttributeType": "S"},
                {"AttributeName": "due_key", "AttributeType": "S"},
            ],
            KeySchema=[{"AttributeName": "schedule_id", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": PENDING_INDEX,
                    "KeySchema": [
                        {"AttributeName": "pending", "KeyType": "HASH"},
                        {"AttributeName": "due_key", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        yield DynamoEvaluationScheduleStore("test-evaluation_schedule", client)


def _item_count(store: DynamoEvaluationScheduleStore) -> int:
    return int(store._client.scan(TableName=store._table, Select="COUNT")["Count"])


@pytest.fixture(params=["local", "dynamodb"])
def any_store(request: pytest.FixtureRequest) -> Any:
    if request.param == "local":
        return LocalEvaluationScheduleStore()
    return request.getfixturevalue("dynamo_store")


def test_marking_the_same_pair_twice_increments_the_counter_once(any_store: Any) -> None:
    assert any_store.put_if_absent(_entry()) is True
    assert any_store.put_if_absent(_entry()) is False

    assert any_store.mark_completed(_entry().schedule_id, _NOW) is True
    assert any_store.mark_completed(_entry().schedule_id, _NOW) is False

    assert any_store.get_completed_count() == 1
    assert list(any_store.iter_pending()) == []


def test_marking_a_missing_row_writes_neither_the_row_nor_the_counter(
    dynamo_store: DynamoEvaluationScheduleStore,
) -> None:
    assert dynamo_store.mark_completed(build_schedule_id("rec-none", "business", 5), _NOW) is False
    assert _item_count(dynamo_store) == 0  # 予定の行も数の行も作られていない
    assert dynamo_store.get_completed_count() == 0

    dynamo_store.put_if_absent(_entry())
    dynamo_store.mark_completed(_entry().schedule_id, _NOW)
    before = dynamo_store._client.get_item(
        TableName=dynamo_store._table, Key={"schedule_id": {"S": COMPLETED_COUNTER_ID}}
    )["Item"]
    assert dynamo_store.mark_completed(_entry().schedule_id, _NOW) is False
    after = dynamo_store._client.get_item(
        TableName=dynamo_store._table, Key={"schedule_id": {"S": COMPLETED_COUNTER_ID}}
    )["Item"]
    assert after == before  # 既に済みの行では、数の行の値も時刻も変わらない


def test_marking_a_missing_row_locally_writes_nothing() -> None:
    store = LocalEvaluationScheduleStore()
    assert store.mark_completed(build_schedule_id("rec-none", "business", 5), _NOW) is False
    assert store.entry_count() == 0
    assert store.get_completed_count() == 0


def test_force_complete_does_not_touch_the_counter(any_store: Any) -> None:
    any_store.put_if_absent(_entry())
    assert any_store.force_complete(_entry().schedule_id, _NOW) is True
    assert any_store.force_complete(_entry().schedule_id, _NOW) is False
    assert any_store.get_completed_count() == 0
    any_store.set_completed_count(7, _NOW)
    assert any_store.get_completed_count() == 7


def test_iter_pending_is_ordered_by_due_date_and_bounded(any_store: Any) -> None:
    late = EvaluationScheduleEntry(**{**_entry("rec-b").__dict__, "due_date": dt.date(2027, 1, 5)})
    early = _entry("rec-c")
    any_store.put_if_absent(late)
    any_store.put_if_absent(early)

    assert [e.schedule_id for e in any_store.iter_pending()] == [
        early.schedule_id,
        late.schedule_id,
    ]
    assert [e.schedule_id for e in any_store.iter_pending(dt.date(2026, 12, 1))] == [
        early.schedule_id
    ]
    assert list(any_store.iter_pending(dt.date(2026, 11, 30))) == []


def test_counter_row_never_appears_in_the_pending_query(any_store: Any) -> None:
    any_store.set_completed_count(3, _NOW)
    assert list(any_store.iter_pending()) == []


def test_local_store_survives_reload(tmp_path: Path) -> None:
    path = tmp_path / "schedule.json"
    store = LocalEvaluationScheduleStore(path)
    store.put_if_absent(_entry())
    store.put_if_absent(_entry(horizon=20))
    store.mark_completed(_entry().schedule_id, _NOW)

    reloaded = LocalEvaluationScheduleStore(path)
    assert reloaded.get_completed_count() == 1
    assert [e.schedule_id for e in reloaded.iter_pending()] == [_entry(horizon=20).schedule_id]


# =============================================================================
# C. INDEXED / SHADOW は、全件の読取と同じ組を同じ順で評価する
# =============================================================================


def _fixture_recommendations() -> list[Recommendation]:
    base = dt.datetime(2025, 11, 4, 1, 0, tzinfo=dt.UTC)
    recs = [
        _rec("rec-buy-old", base, RecommendationType.BUY),
        _rec("rec-sell-old", base + dt.timedelta(days=30), RecommendationType.SELL),
        _rec("rec-partial", base + dt.timedelta(days=60), RecommendationType.PARTIAL_PROFIT_TAKE),
        # v1/v2 の境(day-zero の暦日の決め方が変わる)
        _rec("rec-v1-edge", V2_CUTOVER_AT - dt.timedelta(minutes=1), RecommendationType.HOLD),
        _rec("rec-v2-edge", V2_CUTOVER_AT, RecommendationType.HOLD),
        # 連休(JST 2026-09-19〜23)の前後
        _rec(
            "rec-holiday", dt.datetime(2026, 9, 18, 16, 0, tzinfo=dt.UTC), RecommendationType.SELL
        ),
        _rec("rec-recent", dt.datetime(2026, 12, 10, 1, 0, tzinfo=dt.UTC), RecommendationType.BUY),
        _rec("rec-future", dt.datetime(2026, 12, 22, 1, 0, tzinfo=dt.UTC), RecommendationType.BUY),
        _rec("rec-zero-price", base + dt.timedelta(days=90), RecommendationType.SELL, price="0"),
    ]
    return recs


def _seed(evaluations: _CountingEvaluationRepository, config: AppConfig) -> None:
    days = config.review_improvement.evaluation_horizon_days
    _seed_evaluated(evaluations, "rec-buy-old", business=(1, 5, 20), calendar_days=days)
    _seed_evaluated(evaluations, "rec-sell-old", business=(1,))
    _seed_evaluated(evaluations, "rec-v2-edge", calendar_days=days)


def _setup(
    config: AppConfig,
    calendar: BusinessCalendar,
    *,
    mode: SelectionMode,
    schedule: LocalEvaluationScheduleStore | None,
) -> tuple[RecommendationEvaluationService, _CountingEvaluationRepository]:
    recommendations = _CountingRecommendationRepository(_fixture_recommendations())
    evaluations = _CountingEvaluationRepository()
    _seed(evaluations, config)
    bars = _daily_bars(dt.date(2025, 10, 1), 470)
    service = RecommendationEvaluationService(
        market_data_provider=_CountingMarketDataProvider(bars, bars),
        config=config,
        business_calendar=calendar,
        recommendation_repository=recommendations,  # type: ignore[arg-type]
        evaluation_repository=evaluations,  # type: ignore[arg-type]
        schedule_store=schedule,
        selection_mode=mode,
    )
    return service, evaluations


def _backfilled_schedule(
    config: AppConfig, calendar: BusinessCalendar
) -> LocalEvaluationScheduleStore:
    store = LocalEvaluationScheduleStore()
    evaluations = _CountingEvaluationRepository()
    _seed(evaluations, config)
    backfill = EvaluationScheduleBackfillService(
        store=store,
        recommendations=lambda: iter(_fixture_recommendations()),
        completed_index=evaluations.load_completed_horizon_index,
        config=config,
        calendar=calendar,
    )
    backfill.execute(_NOW)
    # config に無い期間の行(設定を変えた後に残った行の例)。評価しない・数えない。
    store.put_if_absent(
        EvaluationScheduleEntry(
            recommendation_id="rec-buy-old",
            axis="business",
            horizon=3,
            due_date=dt.date(2025, 11, 7),
            recommended_at=dt.datetime(2025, 11, 4, 1, 0, tzinfo=dt.UTC),
            recommendation_type=RecommendationType.BUY,
            stock_code="2914",
        )
    )
    return store


def _evaluated_pairs(outcome: Any) -> list[tuple[str, int | None, int | None]]:
    return [
        (r.recommendation_id, r.horizon_business_days, r.horizon_calendar_days)
        for r in outcome.evaluated
    ]


def _run(service: RecommendationEvaluationService, config: AppConfig) -> Any:
    return service.run_due_evaluations_single_pass(
        _NOW, calendar_horizon_days=config.review_improvement.evaluation_horizon_days
    )


def test_indexed_evaluates_the_same_pairs_in_the_same_order_as_full_scan(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    full_service, _ = _setup(config, calendar, mode=SelectionMode.FULL_SCAN, schedule=None)
    full = _run(full_service, config)

    schedule = _backfilled_schedule(config, calendar)
    indexed_service, _ = _setup(config, calendar, mode=SelectionMode.INDEXED, schedule=schedule)
    indexed = _run(indexed_service, config)

    assert _evaluated_pairs(full)  # fixture が空振りしていない
    assert _evaluated_pairs(indexed) == _evaluated_pairs(full)
    assert indexed.invalid_base_price_count == full.invalid_base_price_count > 0
    for field_name in (
        "due_count",
        "already_evaluated_count",
        "pending_count",
        "backlog_remaining",
    ):
        assert getattr(indexed.summary, field_name) == getattr(full.summary, field_name), field_name
    assert indexed.summary.selection_mode == "INDEXED"
    assert full.summary.selection_mode == "FULL_SCAN"
    assert full.summary.shadow_missing_count is None


def test_indexed_counts_match_a_full_scan_of_the_same_state_after_a_run(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    """(3) 評価を 1 回終えた後の状態でも、INDEXED の 2 つの値が全件読取の値と一致する。"""
    schedule = _backfilled_schedule(config, calendar)
    service, evaluations = _setup(config, calendar, mode=SelectionMode.INDEXED, schedule=schedule)
    first = _run(service, config)
    assert first.summary.schedule_mark_failed_count == 0

    second = _run(service, config)  # 同じ状態の 2 回目
    full = RecommendationEvaluationService(
        market_data_provider=_CountingMarketDataProvider(),
        config=config,
        business_calendar=calendar,
        recommendation_repository=_CountingRecommendationRepository(  # type: ignore[arg-type]
            _fixture_recommendations()
        ),
        evaluation_repository=evaluations,  # type: ignore[arg-type]
        selection_mode=SelectionMode.FULL_SCAN,
    )
    full_pending, _scanned, full_due, full_already = full._collect_pending_work(
        _NOW.date(),
        evaluations.load_completed_horizon_index(),
        include_business=True,
        calendar_horizon_days=config.review_improvement.evaluation_horizon_days,
    )
    assert second.summary.already_evaluated_count == full_already
    assert second.summary.due_count == full_due
    # 価格 0 の推奨の組だけが未評価のまま残る(済みにしない)
    assert second.summary.pending_count == sum(
        len(w.business_horizons) + (1 if w.calendar_horizon else 0) for w in full_pending
    )
    assert _evaluated_pairs(second) == []


def test_indexed_reads_neither_table_in_full(config: AppConfig, calendar: BusinessCalendar) -> None:
    """合格基準 1(REVIEWER の C1): INDEXED では、推奨の全件の走査と評価済みの索引の読込が 0 回。

    比べのために、FULL_SCAN では同じ double でそれぞれ 1 回であることも確かめる
    (double が数えていない、の空振りを防ぐ)。
    """
    full_service, full_evaluations = _setup(
        config, calendar, mode=SelectionMode.FULL_SCAN, schedule=None
    )
    _run(full_service, config)
    assert full_service._recommendations.iter_all_calls == 1  # type: ignore[attr-defined]
    assert full_evaluations.index_load_calls == 1

    schedule = _backfilled_schedule(config, calendar)
    service, evaluations = _setup(config, calendar, mode=SelectionMode.INDEXED, schedule=schedule)
    outcome = _run(service, config)

    assert _evaluated_pairs(outcome)  # 評価はしている(空振りでない)
    assert service._recommendations.iter_all_calls == 0  # type: ignore[attr-defined]
    assert evaluations.index_load_calls == 0


def test_already_saved_pairs_are_marked_completed_on_both_axes(
    config: AppConfig, calendar: BusinessCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REVIEWER の C3: 評価の結果が既にある組(insert_if_absent が False)を、営業日・暦日の
    両方の軸で済みにする。

    済みの印だけが失敗して残った組は、INDEXED では翌日にもう一度読まれる。そのときは評価を
    保存し直さず(insert_if_absent が False)、予定の行だけを済みにして回復する(設計の約束)。
    """
    schedule = _backfilled_schedule(config, calendar)
    service, _evaluations = _setup(config, calendar, mode=SelectionMode.INDEXED, schedule=schedule)

    # 1 回目: 評価は保存されるが、済みの印だけが失敗する。
    def _mark_down(schedule_id: str, now: dt.datetime) -> bool:
        raise ConnectionError("network")

    monkeypatch.setattr(schedule, "mark_completed", _mark_down)
    first = _run(service, config)
    monkeypatch.undo()
    saved = _evaluated_pairs(first)
    business = {build_schedule_id(rid, "business", h) for rid, h, _c in saved if h is not None}
    calendar_ids = {build_schedule_id(rid, "calendar", c) for rid, _h, c in saved if c is not None}
    assert business and calendar_ids  # 両方の軸がある(空振りでない)
    pending_before = {e.schedule_id for e in schedule.iter_pending()}
    assert business | calendar_ids <= pending_before  # 済みにできずに残った
    completed_before = schedule.get_completed_count()

    # 2 回目: 同じ組を読み、評価は保存し直さず、予定の行だけを済みにする。
    second = _run(service, config)

    assert _evaluated_pairs(second) == []
    assert second.summary.schedule_mark_failed_count == 0
    pending_after = {e.schedule_id for e in schedule.iter_pending()}
    assert not business & pending_after
    assert not calendar_ids & pending_after
    assert schedule.get_completed_count() == completed_before + len(business) + len(calendar_ids)


def test_shadow_reports_no_difference_after_backfill(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    schedule = _backfilled_schedule(config, calendar)
    service, _ = _setup(config, calendar, mode=SelectionMode.SHADOW, schedule=schedule)
    outcome = _run(service, config)

    summary = outcome.summary
    assert summary.shadow_missing_count == 0
    assert summary.shadow_extra_count == 0
    assert summary.shadow_indexed_due_count == summary.due_count
    assert summary.shadow_indexed_already_evaluated_count == summary.already_evaluated_count


def test_shadow_detects_a_missing_schedule_row(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    schedule = _backfilled_schedule(config, calendar)
    # 書込の失敗の例: 1 組の予定の行が無い
    target = build_schedule_id("rec-sell-old", "business", 5)
    schedule._pending.discard(target)
    del schedule._entries[target]
    service, _ = _setup(config, calendar, mode=SelectionMode.SHADOW, schedule=schedule)

    summary = _run(service, config).summary
    assert summary.shadow_missing_count == 1
    assert summary.shadow_extra_count == 0


def test_mark_failure_does_not_stop_evaluation(
    config: AppConfig, calendar: BusinessCalendar, caplog: pytest.LogCaptureFixture
) -> None:
    class _MarkDown(LocalEvaluationScheduleStore):
        def mark_completed(self, schedule_id: str, now: dt.datetime) -> bool:
            raise ConnectionError("network")

    schedule = _MarkDown()
    full_service, _ = _setup(config, calendar, mode=SelectionMode.FULL_SCAN, schedule=None)
    baseline = _run(full_service, config)
    service, _ = _setup(config, calendar, mode=SelectionMode.FULL_SCAN, schedule=schedule)

    with caplog.at_level(logging.WARNING):
        outcome = _run(service, config)

    assert _evaluated_pairs(outcome) == _evaluated_pairs(baseline)
    assert outcome.summary.schedule_mark_failed_count == len(outcome.evaluated)
    assert outcome.unexpected_failure_count == 0
    assert "evaluation schedule mark failed; evaluation is saved" in caplog.text


def test_full_scan_without_a_schedule_store_does_not_touch_the_schedule(
    config: AppConfig, calendar: BusinessCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(WRITE_ENABLED_ENV, raising=False)
    service, _ = _setup(config, calendar, mode=SelectionMode.FULL_SCAN, schedule=None)
    assert service._schedule_store is None
    outcome = _run(service, config)
    assert outcome.summary.schedule_mark_failed_count == 0


# =============================================================================
# 移し替え(冪等)
# =============================================================================


def test_backfill_is_idempotent_and_repairs_stale_rows(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    store = LocalEvaluationScheduleStore()
    evaluations = _CountingEvaluationRepository()
    _seed(evaluations, config)
    backfill = EvaluationScheduleBackfillService(
        store=store,
        recommendations=lambda: iter(_fixture_recommendations()),
        completed_index=evaluations.load_completed_horizon_index,
        config=config,
        calendar=calendar,
    )
    dry = backfill.plan(_NOW)
    assert store.entry_count() == 0  # dry-run は書かない
    first = backfill.execute(_NOW)
    assert first.rows_written == dry.rows_written == first.unevaluated_pairs
    assert first.completed_count_after == first.evaluated_pairs == 6  # 4 + 1 + 1(_seed)
    rows_after_first = store.entry_count()

    second = backfill.execute(_NOW)
    assert second.rows_written == 0
    assert store.entry_count() == rows_after_first
    assert store.get_completed_count() == first.evaluated_pairs

    # 評価済みなのに未評価のまま残った行(済みの印の失敗の例)を片付ける
    stale = _entry("rec-sell-old", horizon=1)
    store.put_if_absent(
        EvaluationScheduleEntry(
            **{**stale.__dict__, "recommendation_type": RecommendationType.SELL}
        )
    )
    third = backfill.execute(_NOW)
    assert third.stale_pending_rows == third.stale_pending_completed == 1
    assert not store.is_pending(stale.schedule_id)
    assert store.get_completed_count() == first.evaluated_pairs


# =============================================================================
# 移し替えの CLI(jstock evaluation-schedule backfill)
# =============================================================================


def _cli(args: list[str]) -> Any:
    from typer.testing import CliRunner

    from jstock_advisor.cli import evaluation_schedule

    return CliRunner().invoke(evaluation_schedule.app, args)


def test_cli_dynamodb_requires_region_and_the_exact_table_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(boto3, "setup_default_session", lambda **kw: calls.append(kw))

    no_region = _cli(["--backend", "dynamodb", "--confirm-table", "jstock-evaluation_schedule"])
    wrong_table = _cli(
        ["--backend", "dynamodb", "--aws-region", _REGION, "--confirm-table", "jstock-other"]
    )

    assert no_region.exit_code != 0
    assert wrong_table.exit_code != 0
    assert calls == []  # 資格情報の選択の前に止まる(何も読まない・書かない)


def test_cli_local_is_rejected_when_the_lambda_variable_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "x")
    result = _cli([])
    assert result.exit_code != 0
    assert "AWS_LAMBDA_FUNCTION_NAME" in result.output


def test_cli_local_dry_run_reports_counts_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jstock_advisor.infrastructure.local_repository import json_store

    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setattr(json_store, "DEFAULT_STORE_DIR", tmp_path)
    RecommendationRepository(store_dir=tmp_path, on_inserted=None).save(_rec("rec-a", _NOW))

    result = _cli([])

    assert result.exit_code == 0, result.output
    assert "mode=DRY_RUN" in result.output
    assert "recommendations_scanned=1" in result.output
    assert "rec-a" not in result.output  # 識別子は出さない
    assert not (tmp_path / "evaluation_schedule.json").exists()


# =============================================================================
# F2: 銘柄ごとの組の数の分布(数だけ。銘柄コードは出さない)
# =============================================================================


def test_pair_distribution_counts_only() -> None:
    from jstock_advisor.services.evaluation_schedule_service import PairDistribution

    distribution = PairDistribution.from_counts([1, 3, 3, 7, 12, 120, 0])
    assert distribution.stocks == 6
    assert distribution.total == 146
    assert distribution.max == 120
    assert distribution.p50 == 3
    assert distribution.p90 == 120
    assert distribution.top == (120, 12, 7, 3, 3, 1)
    assert dict(distribution.histogram) == {
        "1": 1,
        "2-5": 2,
        "6-10": 1,
        "11-20": 1,
        "21-50": 0,
        "51-100": 0,
        "101+": 1,
    }
    empty = PairDistribution.from_counts([])
    assert (empty.stocks, empty.max, empty.p50, empty.top) == (0, 0, 0, ())


def test_backfill_plan_reports_the_distribution_by_stock(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    recommendations = [
        build_recommendation(
            recommendation_id=f"rec-{code}-{i}",
            stock_code=code,
            recommended_at=dt.datetime(2026, 11, 2, 1, 0, tzinfo=dt.UTC),
            recommendation_type=RecommendationType.SELL,
        )
        for code, count in (("7203", 3), ("6758", 1))
        for i in range(count)
    ]
    backfill = EvaluationScheduleBackfillService(
        store=LocalEvaluationScheduleStore(),
        recommendations=lambda: iter(recommendations),
        completed_index=_CountingEvaluationRepository().load_completed_horizon_index,
        config=config,
        calendar=calendar,
    )
    plan = backfill.plan(_NOW)

    per_recommendation = 7  # SELL: 6 営業日の期間 + 暦日 1
    assert plan.unevaluated_pairs_by_stock.stocks == 2
    assert plan.unevaluated_pairs_by_stock.top == (3 * per_recommendation, per_recommendation)
    due = plan.due_unevaluated_pairs_by_stock
    assert due.stocks == 2
    assert 0 < due.max < 3 * per_recommendation  # 期日が先の期間(120・250 営業日)は入らない


def test_cli_dry_run_never_prints_stock_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jstock_advisor.infrastructure.local_repository import json_store

    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setattr(json_store, "DEFAULT_STORE_DIR", tmp_path)
    repo = RecommendationRepository(store_dir=tmp_path, on_inserted=None)
    codes = ("7203", "6758", "8306")
    for n, code in enumerate(codes):
        for i in range(n + 1):
            repo.save(
                build_recommendation(
                    recommendation_id=f"rec-{code}-{i}",
                    stock_code=code,
                    recommended_at=dt.datetime(2026, 11, 2, 1, 0, tzinfo=dt.UTC),
                )
            )

    result = _cli([])

    assert result.exit_code == 0, result.output
    assert "unevaluated_pairs_by_stock: stocks=3" in result.output
    assert "due_unevaluated_pairs_by_stock_histogram=" in result.output
    for code in codes:
        assert code not in result.output
    assert "rec-" not in result.output
