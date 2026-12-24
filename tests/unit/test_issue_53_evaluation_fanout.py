"""Issue #53: 定点評価の fan-out(銘柄ごとのメッセージ・並列の worker)の契約を固定するテスト。

設計: #53 issuecomment-7995057539・改訂 7995254906(F1〜F4)・追補 7995379546(G1・G2)。
MANAGER の承認 7995443635。USER の判断 8020009175。

```
E   SERIAL(INDEXED)と FANOUT は、同じ組を評価し、run summary の主な件数が一致する
F1  dispatcher: 銘柄ごとに 1 メッセージ(上限を超えたら推奨の単位で分ける)・古い期日の順・
    同じ日の 2 回目の起動では配らない・最後の期日の判定は worker が行う
F2  遮断器: 再試行できる取得の失敗は 1 メッセージ 1 回だけ数え、閾値で残りを見送る
F3  集計: 終えた数 == 配った数になった 1 本だけが集計する(dispatcher 側・worker 側の両方)
F4  救済: 行列が 2 回とも空の時だけ集計する。翌日の dispatcher は空でなくても集計する。
    集計の後に終えたメッセージは late_* に数える
G2  再試行できない失敗: その銘柄だけ FAILED。続いた日数・知らせの間引き(1 日 1 通まで)・回復
冪等性  同じメッセージを 2 回処理しても、評価・済みの印・終えた数は 1 回分
SW  SERIAL / FANOUT の切替(既定 SERIAL・FANOUT は INDEXED の時だけ)
T   template の parameter の既定・行列の設定・権限(Scan・DeleteItem・Receive を付けない)
```

AWS へは接続しない(DynamoDB・SQS は moto)。時刻は固定値だけを使う。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from moto import mock_aws

from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.business_calendar import BusinessCalendar
from jstock_advisor.domain.entities.enums import RecommendationType
from jstock_advisor.domain.entities.evaluation_schedule import (
    COMPLETED_COUNTER_ID,
    EvaluationScheduleEntry,
    all_completed_counter_ids,
    completed_counter_id_for,
    validate_completed_counter_shards,
)
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.infrastructure.aws.evaluation_fanout_dynamodb import (
    DynamoEvaluationFanoutStore,
    SqsEvaluationQueue,
)
from jstock_advisor.infrastructure.aws.evaluation_schedule_dynamodb import (
    DynamoEvaluationScheduleStore,
)
from jstock_advisor.infrastructure.evaluation_fanout_store import (
    LocalEvaluationFanoutStore,
    LocalEvaluationQueue,
    MessageResult,
    MessageState,
    RunState,
    RunStatus,
    stock_key,
)
from jstock_advisor.infrastructure.evaluation_schedule_store import (
    SELECTION_MODE_ENV,
    LocalEvaluationScheduleStore,
    SelectionMode,
)
from jstock_advisor.interfaces.provider_errors import (
    ProviderDataError,
    ProviderFailureCategory,
)
from jstock_advisor.lambda_handlers import (
    evaluation_handler,
    evaluation_terminal_failure_handler,
    evaluation_worker_handler,
)
from jstock_advisor.services import evaluation_fanout_service as fanout_module
from jstock_advisor.services.evaluation_fanout_service import (
    EXECUTION_MODE_ENV,
    PERSISTENT_FAILURE_REMINDER_INTERVAL,
    DispatchOutcome,
    EvaluationFanoutService,
    FanoutMessage,
    FinalizeOutcome,
    InvalidFanoutMessageError,
    RetryableProviderFailureError,
    WorkerOutcome,
    build_messages,
    parse_message,
    run_id_for,
)
from jstock_advisor.services.evaluation_schedule_service import EvaluationScheduleBackfillService
from jstock_advisor.services.recommendation_evaluation_service import (
    RecommendationEvaluationService,
    TimeBudget,
)
from tests.factories import build_recommendation
from tests.unit.test_evaluation_scalability import (
    _CountingEvaluationRepository,
    _CountingMarketDataProvider,
    _CountingRecommendationRepository,
    _daily_bars,
)

_REGION = "ap-northeast-1"
_NOW = dt.datetime(2026, 12, 23, 9, 0, tzinfo=dt.UTC)  # JST 2026-12-23 18:00(水)
_NEXT_DAY = dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.UTC)  # JST 2026-12-24 18:00(木)
_TEMPLATE = Path(__file__).resolve().parents[2] / "infra" / "template.yaml"

# 架空の銘柄コード(実在の保有とは無関係)
_STOCK_A = "1001"
_STOCK_B = "1002"
_STOCK_C = "1003"


@pytest.fixture
def config() -> AppConfig:
    return load_config()


@pytest.fixture
def calendar(config: AppConfig) -> BusinessCalendar:
    return BusinessCalendar.from_config(config.holiday_calendar)


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """監査の記録と異常の知らせを、呼ばれた内容を残す記録係へ差し替える(外部へ書かない)。"""
    calls: dict[str, list[Any]] = {"audit": [], "incident": []}

    def _record(summary: Any, run_started_at: dt.datetime, run_completed_at: dt.datetime) -> bool:
        calls["audit"].append(summary)
        return True

    monkeypatch.setattr(fanout_module, "record_run_summary", _record)
    monkeypatch.setattr(fanout_module, "publish_incident_envelope", calls["incident"].append)
    return calls


def _rec(
    recommendation_id: str,
    stock_code: str,
    recommended_at: dt.datetime,
    recommendation_type: RecommendationType = RecommendationType.BUY,
) -> Recommendation:
    return build_recommendation(
        recommendation_id=recommendation_id,
        stock_code=stock_code,
        recommended_at=recommended_at,
        recommendation_type=recommendation_type,
        price_at_recommendation=Decimal("2200"),
    )


def _recommendations() -> list[Recommendation]:
    base = dt.datetime(2026, 6, 1, 1, 0, tzinfo=dt.UTC)
    return [
        _rec("rec-b-old", _STOCK_B, base),  # 最も古い期日は銘柄 B
        _rec("rec-a-1", _STOCK_A, base + dt.timedelta(days=20)),
        _rec("rec-a-2", _STOCK_A, base + dt.timedelta(days=40), RecommendationType.SELL),
        _rec("rec-c-1", _STOCK_C, base + dt.timedelta(days=60), RecommendationType.HOLD),
        _rec("rec-b-new", _STOCK_B, dt.datetime(2026, 12, 10, 1, 0, tzinfo=dt.UTC)),
        _rec("rec-future", _STOCK_C, dt.datetime(2026, 12, 22, 1, 0, tzinfo=dt.UTC)),
    ]


def _backfilled_schedule(
    config: AppConfig, calendar: BusinessCalendar
) -> LocalEvaluationScheduleStore:
    store = LocalEvaluationScheduleStore()
    EvaluationScheduleBackfillService(
        store=store,
        recommendations=lambda: iter(_recommendations()),
        completed_index=_CountingEvaluationRepository().load_completed_horizon_index,
        config=config,
        calendar=calendar,
    ).execute(_NOW)
    return store


class _Env:
    """1 つの fixture の世界(推奨・評価の結果・予定の表・株価・fan-out の状態・行列)。"""

    def __init__(
        self,
        config: AppConfig,
        calendar: BusinessCalendar,
        *,
        market_data: Any | None = None,
        threshold: int = 10,
        max_pairs: int = 3000,
    ) -> None:
        self.config = config
        self.schedule = _backfilled_schedule(config, calendar)
        self.evaluations = _CountingEvaluationRepository()
        self.recommendations = _CountingRecommendationRepository(_recommendations())
        bars = _daily_bars(dt.date(2026, 5, 1), 260)
        self.market_data = market_data or _CountingMarketDataProvider(bars, bars)
        self.service = RecommendationEvaluationService(
            market_data_provider=self.market_data,
            config=config,
            business_calendar=calendar,
            recommendation_repository=self.recommendations,  # type: ignore[arg-type]
            evaluation_repository=self.evaluations,  # type: ignore[arg-type]
            schedule_store=self.schedule,
            selection_mode=SelectionMode.INDEXED,
        )
        self.store = LocalEvaluationFanoutStore()
        self.queue = LocalEvaluationQueue()
        self.sleeps: list[float] = []
        self.fanout = EvaluationFanoutService(
            evaluation_service=self.service,
            store=self.store,
            queue=self.queue,
            schedule_store=self.schedule,
            calendar_horizon_days=config.review_improvement.evaluation_horizon_days,
            max_pairs_per_message=max_pairs,
            provider_failure_threshold=threshold,
            sleep=self.sleeps.append,
            clock=lambda: _NOW + dt.timedelta(minutes=5),
        )

    def drain(self, now: dt.datetime = _NOW) -> list[Any]:
        outcomes = [
            self.fanout.process_message(body, now, TimeBudget()) for body in self.queue.sent
        ]
        self.queue.sent.clear()
        return outcomes

    def pairs(self) -> list[tuple[str, int, int]]:
        return sorted(
            (e.recommendation_id, e.horizon_business_days or 0, e.horizon_calendar_days or 0)
            for e in self.evaluations.saved
        )


def _serial(config: AppConfig, calendar: BusinessCalendar) -> tuple[_Env, Any]:
    env = _Env(config, calendar)
    outcome = env.service.run_due_evaluations_single_pass(
        _NOW, calendar_horizon_days=config.review_improvement.evaluation_horizon_days
    )
    return env, outcome


def _audit(calls: dict[str, list[Any]]) -> Any:
    [summary] = calls["audit"]
    return summary


# =============================================================================
# E. SERIAL(INDEXED)と FANOUT は同じ組を評価する
# =============================================================================


def test_fanout_evaluates_the_same_pairs_as_serial_indexed(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    serial_env, serial = _serial(config, calendar)

    env = _Env(config, calendar)
    dispatched = env.fanout.dispatch(_NOW)
    assert dispatched.dispatched is True
    assert dispatched.total_messages == 3  # 3 銘柄
    env.drain()

    assert serial_env.pairs()  # fixture が空振りしていない
    assert env.pairs() == serial_env.pairs()
    summary = _audit(_no_side_effects)
    for name in (
        "due_count",
        "already_evaluated_count",
        "pending_count",
        "evaluated_count",
        "business_evaluated_count",
        "calendar_evaluated_count",
        "backlog_remaining",
        "skipped_due_to_data_error_count",
        "schedule_mark_failed_count",
    ):
        assert getattr(summary, name) == getattr(serial.summary, name), name
    assert summary.execution_mode == "FANOUT"
    assert summary.selection_mode == "INDEXED"
    assert summary.budget_exhausted is False
    assert summary.failed_message_count == summary.deferred_message_count == 0
    assert serial.summary.execution_mode == "SERIAL"
    # 済みの印は全部付いた(翌日の Query に再び現れない)
    assert list(env.schedule.iter_pending(dt.date(2026, 12, 23))) == []
    assert env.schedule.get_completed_count() == serial_env.schedule.get_completed_count()
    # 異常の知らせは出ない
    assert _no_side_effects["incident"] == []


def test_each_stock_is_fetched_once_per_message(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    """1 銘柄 1 メッセージなので、その銘柄の株価の取得は 1 回(ベンチマークも 1 回)。"""
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    env.drain()

    stocks = [call[0] for call in env.market_data.stock_calls]
    assert sorted(stocks) == sorted({_STOCK_A, _STOCK_B, _STOCK_C})
    assert len(env.market_data.benchmark_calls) == 3  # メッセージごとに 1 回


def test_worker_does_not_scan_recommendations_or_load_the_completed_index(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    env.drain()

    assert env.recommendations.iter_all_calls == 0
    assert env.evaluations.index_load_calls == 0
    assert env.evaluations.exists_calls == 0


# =============================================================================
# F1. dispatcher
# =============================================================================


def _entry(rec_id: str, stock: str, horizon: int, due: dt.date) -> EvaluationScheduleEntry:
    return EvaluationScheduleEntry(
        recommendation_id=rec_id,
        axis="business",
        horizon=horizon,
        due_date=due,
        recommended_at=dt.datetime(2026, 6, 1, 1, 0, tzinfo=dt.UTC),
        recommendation_type=RecommendationType.BUY,
        stock_code=stock,
    )


def test_messages_are_grouped_by_stock_in_the_order_of_the_oldest_due_date() -> None:
    entries = [
        _entry("r1", _STOCK_B, 1, dt.date(2026, 6, 2)),
        _entry("r2", _STOCK_A, 1, dt.date(2026, 6, 3)),
        _entry("r1", _STOCK_B, 5, dt.date(2026, 6, 8)),
        _entry("r3", _STOCK_C, 1, dt.date(2026, 6, 9)),
        _entry("r4", _STOCK_A, 1, dt.date(2026, 6, 10)),
    ]
    messages = build_messages("2026-12-23", entries, max_pairs=3000)

    assert [m.stock_code for m in messages] == [_STOCK_B, _STOCK_A, _STOCK_C]
    assert [len(m.entries) for m in messages] == [1, 2, 1]
    assert messages[0].entries[0].business_horizons == (1, 5)
    assert len({m.message_id for m in messages}) == 3


def test_a_stock_above_the_pair_limit_is_split_by_recommendation() -> None:
    entries = [_entry(f"r{i}", _STOCK_A, h, dt.date(2026, 6, 2)) for i in range(5) for h in (1, 5)]
    messages = build_messages("2026-12-23", entries, max_pairs=4)

    assert [m.pair_count for m in messages] == [4, 4, 2]
    # 1 つの推奨の組は分けない
    ids = [e.recommendation_id for m in messages for e in m.entries]
    assert len(ids) == len(set(ids)) == 5
    assert len({m.message_id for m in messages}) == 3


def test_the_message_body_has_no_stock_code_in_the_message_id_and_round_trips() -> None:
    [message] = build_messages(
        "2026-12-23", [_entry("r1", _STOCK_A, 1, dt.date(2026, 6, 2))], max_pairs=10
    )
    assert _STOCK_A not in message.message_id
    assert stock_key(_STOCK_A) in message.message_id
    assert parse_message(message.to_body()) == message


@pytest.mark.parametrize(
    "body",
    ["not json", json.dumps({"v": 99}), json.dumps({"v": 1, "run_id": "x"})],
)
def test_an_unreadable_message_is_rejected(body: str) -> None:
    with pytest.raises(InvalidFanoutMessageError):
        parse_message(body)


def test_a_second_dispatch_on_the_same_day_sends_nothing(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    env = _Env(config, calendar)
    first = env.fanout.dispatch(_NOW)
    sent = len(env.queue.sent)
    second = env.fanout.dispatch(_NOW + dt.timedelta(minutes=3))  # Scheduler の再試行

    assert first.dispatched is True
    assert second.dispatched is False
    assert len(env.queue.sent) == sent


def test_the_run_id_is_the_jst_evaluation_date() -> None:
    # UTC では前日でも、JST の暦日を run の識別子にする
    assert run_id_for(dt.datetime(2026, 12, 22, 15, 30, tzinfo=dt.UTC)) == "2026-12-23"


def test_the_worker_rechecks_the_due_date(config: AppConfig, calendar: BusinessCalendar) -> None:
    """メッセージの組は候補にすぎない。期日の来ていない組は評価しない。"""
    env = _Env(config, calendar)
    future = FanoutMessage(
        run_id="2026-12-23",
        message_id="2026-12-23#x#0",
        stock_code=_STOCK_C,
        entries=(
            fanout_module.StockEvaluationEntry(
                recommendation_id="rec-future",
                recommended_at=dt.datetime(2026, 12, 22, 1, 0, tzinfo=dt.UTC),
                recommendation_type=RecommendationType.BUY,
                business_horizons=(20,),
                calendar_horizons=(),
            ),
        ),
    )
    outcome = env.service.evaluate_stock_entries(
        _STOCK_C,
        future.entries,
        _NOW,
        calendar_horizon_days=config.review_improvement.evaluation_horizon_days,
    )
    assert outcome.due_pairs == outcome.evaluated == 0
    assert env.market_data.stock_calls == []


def test_a_recommendation_of_another_stock_is_not_evaluated(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    env = _Env(config, calendar)
    entry = fanout_module.StockEvaluationEntry(
        recommendation_id="rec-a-1",  # 銘柄 A の推奨を、銘柄 B のメッセージに載せる
        recommended_at=dt.datetime(2026, 6, 21, 1, 0, tzinfo=dt.UTC),
        recommendation_type=RecommendationType.BUY,
        business_horizons=(1,),
        calendar_horizons=(),
    )
    outcome = env.service.evaluate_stock_entries(
        _STOCK_B,
        (entry,),
        _NOW,
        calendar_horizon_days=config.review_improvement.evaluation_horizon_days,
    )
    assert outcome.evaluated == 0
    assert outcome.missing == 1
    assert env.evaluations.saved == []


# =============================================================================
# 冪等性
# =============================================================================


def test_the_same_message_twice_counts_once(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    bodies = list(env.queue.sent)
    env.queue.sent.extend(bodies[:1])  # 1 通目を 2 回配る(SQS の at-least-once)
    outcomes = env.drain()

    assert [o.counted for o in outcomes] == [True, True, True, False]
    run = env.store.get_run("2026-12-23")
    assert run is not None
    assert run.completed_messages == run.total_messages == 3
    assert run.status is RunStatus.FINALIZED
    assert len(_no_side_effects["audit"]) == 1  # 集計は 1 回
    keys = [
        (e.recommendation_id, e.horizon_business_days, e.horizon_calendar_days)
        for e in env.evaluations.saved
    ]
    assert len(keys) == len(set(keys))  # 評価の結果も 1 回分


def test_a_redelivery_after_finalize_is_not_counted_late(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    bodies = list(env.queue.sent)
    env.drain()
    outcome = env.fanout.process_message(bodies[0], _NOW, TimeBudget())

    assert outcome.counted is False
    run = env.store.get_run("2026-12-23")
    assert run is not None and run.late_completed_messages == 0


# =============================================================================
# F3. 集計は 1 回だけ
# =============================================================================


def test_the_dispatcher_finalizes_when_all_workers_finished_before_the_total_was_written(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    real_send = env.queue.send

    def _send_and_process(bodies: list[str]) -> None:
        real_send(bodies)
        env.drain()  # 配った数を書く前に、全ての worker が終わる

    env.queue.send = _send_and_process  # type: ignore[method-assign]
    outcome = env.fanout.dispatch(_NOW)

    assert outcome.finalized is not None  # dispatcher が集計した
    assert len(_no_side_effects["audit"]) == 1
    run = env.store.get_run("2026-12-23")
    assert run is not None and run.status is RunStatus.FINALIZED


def test_only_the_last_worker_finalizes(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    outcomes = env.drain()

    assert [o.finalized is not None for o in outcomes] == [False, False, True]
    assert len(_no_side_effects["audit"]) == 1


def test_an_empty_day_finalizes_at_dispatch(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    fanout = EvaluationFanoutService(
        evaluation_service=env.service,
        store=env.store,
        queue=env.queue,
        schedule_store=LocalEvaluationScheduleStore(),  # 期日の来た組が無い日
        calendar_horizon_days=config.review_improvement.evaluation_horizon_days,
        clock=lambda: _NOW,
    )

    outcome = fanout.dispatch(_NOW)

    assert outcome.total_messages == 0
    assert outcome.finalized is not None
    assert _audit(_no_side_effects).pending_count == 0


def test_two_finalizers_racing_produce_one_summary(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    """dispatcher・最後の worker・救済が、どちらも「集計してよい」と見た後に同時に集計へ進んでも、
    run summary・監査の記録・知らせは 1 回だけ(状態の条件付きの更新で 1 本に絞る)。"""
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    env.queue.sent.pop()  # 最後の 1 通が届かず、worker は集計しない
    env.drain()
    allowed = frozenset({RunStatus.DISPATCHING, RunStatus.RUNNING, RunStatus.FINALIZING})

    first = env.fanout._finalize("2026-12-23", _NOW, allowed=allowed)
    second = env.fanout._finalize("2026-12-23", _NOW, allowed=allowed)

    assert first is not None
    assert second is None
    assert len(_no_side_effects["audit"]) == 1
    assert len(_no_side_effects["incident"]) == 1


def test_the_run_cannot_be_finalized_twice() -> None:
    store = LocalEvaluationFanoutStore()
    store.create_run(RunState("r", RunStatus.RUNNING, _NOW, 0, None, total_messages=0))

    assert store.try_begin_finalize("r", frozenset({RunStatus.RUNNING})) is True
    assert store.try_begin_finalize("r", frozenset({RunStatus.RUNNING})) is False


def test_unexpected_failures_are_returned_so_the_handler_raises(
    config: AppConfig, calendar: BusinessCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(config, calendar)
    real = env.service.evaluate_stock_entries

    def _with_unexpected(*args: Any, **kwargs: Any) -> Any:
        outcome = real(*args, **kwargs)
        return fanout_module.StockEvaluationOutcome(
            **{**outcome.__dict__, "unexpected_failures": 1}
        )

    monkeypatch.setattr(env.service, "evaluate_stock_entries", _with_unexpected)
    env.fanout.dispatch(_NOW)
    outcomes = env.drain()

    assert outcomes[-1].finalized is not None
    assert outcomes[-1].finalized.unexpected_failure_count == 3


# =============================================================================
# F2. 遮断器
# =============================================================================


def _provider_error(*, retryable: bool) -> ProviderDataError:
    return ProviderDataError(
        provider_name="test",
        operation="price_history",
        retryable=retryable,
        failure_category=(
            ProviderFailureCategory.RETRYABLE_PROVIDER_FAILURE
            if retryable
            else ProviderFailureCategory.NON_RETRYABLE_PROVIDER_FAILURE
        ),
        error_type="TestError",
        error_summary="test",
    )


class _FailingMarketData(_CountingMarketDataProvider):
    def __init__(self, failing: dict[str, Exception]) -> None:
        bars = _daily_bars(dt.date(2026, 5, 1), 260)
        super().__init__(bars, bars)
        self.failing = failing

    def get_price_history(self, stock_code: str, start: dt.date, end: dt.date) -> Any:
        if stock_code in self.failing:
            self.stock_calls.append((stock_code, start, end))
            raise self.failing[stock_code]
        return super().get_price_history(stock_code, start, end)


def test_a_retryable_failure_is_left_to_sqs_and_counted_once_per_message(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    env = _Env(
        config,
        calendar,
        market_data=_FailingMarketData({_STOCK_A: _provider_error(retryable=True)}),
    )
    env.fanout.dispatch(_NOW)
    [body_a] = [b for b in env.queue.sent if parse_message(b).stock_code == _STOCK_A]

    for _ in range(3):  # SQS の 3 回の受信
        with pytest.raises(RetryableProviderFailureError):
            env.fanout.process_message(body_a, _NOW, TimeBudget())

    run = env.store.get_run("2026-12-23")
    assert run is not None
    assert run.provider_failure_count == 1
    assert run.completed_messages == 0  # 結果の行は書かない(終端の失敗の handler が書く)


def test_the_breaker_defers_the_remaining_messages(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    error = _provider_error(retryable=True)
    env = _Env(
        config,
        calendar,
        market_data=_FailingMarketData({_STOCK_B: error, _STOCK_A: error}),
        threshold=2,
    )
    env.fanout.dispatch(_NOW)
    bodies = {parse_message(b).stock_code: b for b in env.queue.sent}
    for stock in (_STOCK_B, _STOCK_A):
        with pytest.raises(RetryableProviderFailureError):
            env.fanout.process_message(bodies[stock], _NOW, TimeBudget())
    calls_before = len(env.market_data.stock_calls)

    outcome = env.fanout.process_message(bodies[_STOCK_C], _NOW, TimeBudget())

    assert outcome.state is MessageState.DEFERRED
    assert len(env.market_data.stock_calls) == calls_before  # 取得をしない
    # 終端の失敗の handler が残りの 2 通を終える → 集計・知らせ 1 通
    for stock in (_STOCK_B, _STOCK_A):
        env.fanout.record_terminal_failure(bodies[stock], _NOW)
    summary = _audit(_no_side_effects)
    assert summary.deferred_message_count == 1
    assert summary.failed_message_count == 2
    assert summary.budget_exhausted is True
    assert len(_no_side_effects["incident"]) == 1
    [envelope] = _no_side_effects["incident"]
    assert envelope["reason_code"] == "EVALUATION_FANOUT_PARTIAL_DEFERRED"
    assert envelope["failure_class"] == "HANDLED_FAILURE"
    # 組は未評価のまま翌日へ回る
    pending = {e.stock_code for e in env.schedule.iter_pending(dt.date(2026, 12, 23))}
    assert pending == {_STOCK_A, _STOCK_B, _STOCK_C}


def test_a_terminal_failure_is_recorded_once(config: AppConfig, calendar: BusinessCalendar) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    body = env.queue.sent[0]

    first = env.fanout.record_terminal_failure(body, _NOW)
    second = env.fanout.record_terminal_failure(body, _NOW)

    assert (first.counted, second.counted) == (True, False)
    assert first.state is MessageState.TERMINAL_FAILED


def test_an_unreadable_terminal_failure_message_is_dropped(
    config: AppConfig, calendar: BusinessCalendar
) -> None:
    env = _Env(config, calendar)
    assert env.fanout.record_terminal_failure("not json", _NOW).counted is False


# =============================================================================
# G2. 再試行できない失敗
# =============================================================================


def _fail_stock_a(
    config: AppConfig, calendar: BusinessCalendar, now: dt.datetime, env: _Env | None = None
) -> tuple[_Env, Any]:
    env = env or _Env(
        config,
        calendar,
        market_data=_FailingMarketData({_STOCK_A: _provider_error(retryable=False)}),
    )
    env.fanout.dispatch(now)
    outcomes = env.drain(now)
    [failed] = [o for o in outcomes if o.state is MessageState.FAILED]
    return env, failed


def test_a_non_retryable_failure_fails_only_that_stock(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env, failed = _fail_stock_a(config, calendar, _NOW)

    assert failed.counted is True
    summary = _audit(_no_side_effects)
    assert summary.failed_message_count == 1
    assert summary.evaluated_count > 0  # 他の銘柄は評価された
    assert {e.stock_code for e in env.schedule.iter_pending(dt.date(2026, 12, 23))} == {_STOCK_A}
    assert len(_no_side_effects["incident"]) == 1  # 新しい失敗の知らせ


def _streak_day(env: _Env, run_id: str) -> int:
    return env.store.record_failure(_STOCK_A, run_id, "TestError")


def test_the_streak_counts_once_per_day() -> None:
    store = LocalEvaluationFanoutStore()
    assert store.record_failure(_STOCK_A, "2026-12-23", "E") == 1
    assert store.record_failure(_STOCK_A, "2026-12-23", "E") == 1  # 同じ日の重複
    assert store.record_failure(_STOCK_A, "2026-12-24", "E") == 2
    assert store.clear_failure(_STOCK_A) is True
    assert store.clear_failure(_STOCK_A) is False
    assert store.record_failure(_STOCK_A, "2026-12-25", "E") == 1


@pytest.mark.parametrize(
    ("streak", "notified"),
    [
        (1, True),
        (2, False),
        (3, False),
        (PERSISTENT_FAILURE_REMINDER_INTERVAL - 1, False),
        (PERSISTENT_FAILURE_REMINDER_INTERVAL, True),
        (PERSISTENT_FAILURE_REMINDER_INTERVAL + 1, False),
        (PERSISTENT_FAILURE_REMINDER_INTERVAL * 2, True),
    ],
)
def test_persistent_failures_are_reminded_every_fifth_day(streak: int, notified: bool) -> None:
    run = RunState("r", RunStatus.FINALIZING, _NOW, 0, None, total_messages=1)
    results = [MessageResult("m", MessageState.FAILED, failure_streak=streak)]
    summary = fanout_module.summarize(
        run,
        results,
        completed_at=_NOW,
        finalized_with_inflight=False,
        previous_run_late_evaluated_count=0,
    )
    assert fanout_module._needs_partial_notification(run, results, summary) is notified
    assert summary.persistent_failed_message_count == (1 if streak >= 2 else 0)


def test_a_second_day_of_the_same_failure_is_not_notified(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env, _ = _fail_stock_a(config, calendar, _NOW)
    _no_side_effects["incident"].clear()
    _no_side_effects["audit"].clear()

    _fail_stock_a(config, calendar, _NEXT_DAY, env)

    summary = _audit(_no_side_effects)
    assert summary.persistent_failed_message_count == 1
    assert _no_side_effects["incident"] == []  # 続く失敗だけの日は知らせない


def test_a_recovered_stock_is_counted_and_the_streak_reset(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env, _ = _fail_stock_a(config, calendar, _NOW)
    env.market_data.failing.clear()  # 翌日は取得できる
    _no_side_effects["audit"].clear()

    env.fanout.dispatch(_NEXT_DAY)
    env.drain(_NEXT_DAY)

    summary = _audit(_no_side_effects)
    assert summary.recovered_message_count == 1
    assert summary.failed_message_count == 0
    assert env.store.failures[stock_key(_STOCK_A)].consecutive_failed_days == 0


def test_at_most_one_partial_notification_per_day(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    """失敗・見送り・終端の失敗が同じ日に重なっても、見送りの知らせは 1 通。"""
    error = _provider_error(retryable=False)
    env = _Env(
        config,
        calendar,
        market_data=_FailingMarketData({_STOCK_A: error, _STOCK_B: error, _STOCK_C: error}),
    )
    env.fanout.dispatch(_NOW)
    env.drain()

    partial = [
        e
        for e in _no_side_effects["incident"]
        if e["reason_code"] == "EVALUATION_FANOUT_PARTIAL_DEFERRED"
    ]
    assert len(partial) == 1
    assert partial[0]["failure_count"] == 3
    assert set(partial[0]) == {
        "source",
        "job_name",
        "failure_stage",
        "failure_type",
        "reason_code",
        "occurred_at",
        "failure_count",
        "failure_class",
    }  # 銘柄コード・推奨の識別子を載せない


# =============================================================================
# F4. 救済
# =============================================================================


def test_rescue_waits_while_the_queue_is_not_empty(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    env.queue.inflight = 2

    assert env.fanout.rescue(_NOW + dt.timedelta(hours=1)) is None
    assert _no_side_effects["audit"] == []


def test_rescue_reads_the_queue_twice_a_minute_apart(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    depths = iter([0, 1])  # 1 回目は 0、2 回目に遅れて数が見える
    env.queue.depth = lambda: next(depths)  # type: ignore[method-assign]

    assert env.fanout.rescue(_NOW + dt.timedelta(hours=1)) is None
    assert env.sleeps == [60]


def test_rescue_finalizes_a_stuck_run_with_lost_messages(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    env.queue.sent.pop()  # 1 通が行方不明(終端の失敗の handler まで届かなかった)
    env.drain()

    finalized = env.fanout.rescue(_NOW + dt.timedelta(hours=1))

    assert finalized is not None
    summary = _audit(_no_side_effects)
    assert summary.failed_message_count == 1
    assert summary.finalized_with_inflight is False
    assert len(_no_side_effects["incident"]) == 1
    assert env.fanout.rescue(_NOW + dt.timedelta(hours=2)) is None  # 2 回目は何もしない


def test_next_day_dispatch_finalizes_the_previous_run_even_if_inflight(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    late_body = env.queue.sent.pop()
    env.drain()
    env.queue.inflight = 1  # 前日の 1 通がまだ処理中

    env.fanout.dispatch(_NEXT_DAY)

    previous = env.store.get_run("2026-12-23")
    assert previous is not None
    assert previous.status is RunStatus.FINALIZED
    assert previous.finalized_with_inflight is True
    first_summary = _no_side_effects["audit"][0]
    assert first_summary.finalized_with_inflight is True

    # 集計の後に終えたメッセージは late_* に数える(B)
    env.fanout.process_message(late_body, _NEXT_DAY, TimeBudget())
    previous = env.store.get_run("2026-12-23")
    assert previous is not None
    assert previous.late_completed_messages == 1
    assert previous.late_evaluated_count > 0


def test_the_late_count_is_reported_in_the_next_run_summary() -> None:
    store = LocalEvaluationFanoutStore()
    store.create_run(RunState("d1", RunStatus.FINALIZED, _NOW, 0, None, total_messages=1))
    store.add_completed("d1", evaluated=4)
    store.create_run(RunState("d2", RunStatus.RUNNING, _NOW, 0, "d1", total_messages=0))
    fanout = EvaluationFanoutService(
        evaluation_service=None,
        store=store,
        queue=None,
        schedule_store=None,
        calendar_horizon_days=30,
        clock=lambda: _NOW,
    )

    finalized = fanout._finalize("d2", _NOW, allowed=frozenset({RunStatus.RUNNING}))

    assert finalized is not None
    assert finalized.summary.previous_run_late_evaluated_count == 4


def test_rescue_does_nothing_without_a_run() -> None:
    fanout = EvaluationFanoutService(
        evaluation_service=None,
        store=LocalEvaluationFanoutStore(),
        queue=LocalEvaluationQueue(),
        schedule_store=None,
        calendar_horizon_days=30,
    )
    assert fanout.rescue(_NOW) is None


def test_a_run_stuck_in_dispatching_is_reported_as_not_complete(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    """dispatcher が配る途中で止まった run(配った数が無い)は、救済が集計して知らせる。"""
    env = _Env(config, calendar)

    def _crash(bodies: list[str]) -> None:
        env.queue.sent.extend(bodies[:1])
        raise RuntimeError("send failed")

    env.queue.send = _crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        env.fanout.dispatch(_NOW)
    env.drain()

    assert env.fanout.rescue(_NOW + dt.timedelta(hours=1)) is not None
    summary = _audit(_no_side_effects)
    assert summary.budget_exhausted is True
    assert len(_no_side_effects["incident"]) == 1


# =============================================================================
# 数の行の分割(#52 の数の行を、並列の worker のために分ける)
# =============================================================================


@pytest.mark.parametrize("shards", [0, 3, 65, 128])
def test_invalid_shard_counts_are_rejected(shards: int) -> None:
    with pytest.raises(ValueError):
        validate_completed_counter_shards(shards)


def test_one_shard_keeps_the_legacy_counter_row() -> None:
    assert completed_counter_id_for("any", 1) == COMPLETED_COUNTER_ID
    assert completed_counter_id_for("any", 64) != COMPLETED_COUNTER_ID
    assert len(set(all_completed_counter_ids())) == 65


def _schedule_table(client: Any, name: str) -> None:
    client.create_table(
        TableName=name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "schedule_id", "AttributeType": "S"},
            {"AttributeName": "pending_partition", "AttributeType": "S"},
            {"AttributeName": "due_date", "AttributeType": "S"},
        ],
        KeySchema=[{"AttributeName": "schedule_id", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "pending-due-index",
                "KeySchema": [
                    {"AttributeName": "pending_partition", "KeyType": "HASH"},
                    {"AttributeName": "due_date", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )


@mock_aws
def test_changing_the_shard_count_keeps_the_sum() -> None:
    client = boto3.client("dynamodb", region_name=_REGION)
    _schedule_table(client, "schedule")
    legacy = DynamoEvaluationScheduleStore("schedule", client, counter_shards=1)
    entries = [_entry(f"r{i}", _STOCK_A, 1, dt.date(2026, 6, 2)) for i in range(6)]
    for entry in entries:
        legacy.put_if_absent(entry)
    for entry in entries[:2]:
        assert legacy.mark_completed(entry.schedule_id, _NOW) is True

    sharded = DynamoEvaluationScheduleStore("schedule", client, counter_shards=64)
    for entry in entries[2:]:
        assert sharded.mark_completed(entry.schedule_id, _NOW) is True
    assert sharded.mark_completed(entries[2].schedule_id, _NOW) is False  # 2 回目は数えない

    assert sharded.get_completed_count() == legacy.get_completed_count() == 6
    sharded.set_completed_count(10, _NOW)  # 数え直しは、分けた行を 0 にして元の行へ入れる
    assert legacy.get_completed_count() == 10


# =============================================================================
# DynamoDB / SQS の実装(moto)
# =============================================================================


def _state_table(client: Any) -> None:
    client.create_table(
        TableName="fanout",
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "run_id", "AttributeType": "S"},
            {"AttributeName": "item_key", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "run_id", "KeyType": "HASH"},
            {"AttributeName": "item_key", "KeyType": "RANGE"},
        ],
    )


@mock_aws
def test_the_dynamodb_store_keeps_the_same_contract() -> None:
    client = boto3.client("dynamodb", region_name=_REGION)
    _state_table(client)
    store = DynamoEvaluationFanoutStore("fanout", client, now=lambda: _NOW)
    state = RunState("2026-12-23", RunStatus.DISPATCHING, _NOW, 5, None)

    assert store.create_run(state) is True
    assert store.create_run(state) is False
    assert store.add_completed("2026-12-23", evaluated=1) is not None  # 配った数を書く前
    updated = store.set_dispatched("2026-12-23", 2, due_pairs=5, due_recommendations=3)
    assert updated is not None and updated.completed_messages == 1
    assert updated.status is RunStatus.RUNNING
    assert (updated.dispatched_due_pairs, updated.dispatched_due_recommendations) == (5, 3)
    again = store.set_dispatched("2026-12-23", 2, due_pairs=9, due_recommendations=9)
    assert again is None  # 2 回目は書かない
    reread = store.get_run("2026-12-23")
    assert reread is not None and reread.dispatched_due_pairs == 5

    result = MessageResult("m1", MessageState.DONE, evaluated=3, due_pairs=3)
    assert store.put_result("2026-12-23", result) is True
    assert store.put_result("2026-12-23", result) is False
    assert store.mark_provider_failure_once("2026-12-23", "m2") is True
    assert store.mark_provider_failure_once("2026-12-23", "m2") is False
    run = store.get_run("2026-12-23")
    assert run is not None and run.provider_failure_count == 1

    assert store.try_begin_finalize("2026-12-23", frozenset({RunStatus.RUNNING})) is True
    assert store.try_begin_finalize("2026-12-23", frozenset({RunStatus.RUNNING})) is False
    late = store.add_completed("2026-12-23", evaluated=2)
    assert late is not None and late.late_completed_messages == 1
    assert late.late_evaluated_count == 2
    store.complete_finalize("2026-12-23", finalized_with_inflight=True)
    final = store.get_run("2026-12-23")
    assert final is not None and final.status is RunStatus.FINALIZED
    assert final.finalized_with_inflight is True
    assert final.started_at == _NOW
    assert final.completed_baseline == 5

    assert store.list_results("2026-12-23") == [result]
    assert store.get_latest_run_id() is None
    store.set_latest_run_id("2026-12-23")
    assert store.get_latest_run_id() == "2026-12-23"

    assert store.record_failure(_STOCK_A, "2026-12-23", "E") == 1
    assert store.record_failure(_STOCK_A, "2026-12-23", "E") == 1
    assert store.record_failure(_STOCK_A, "2026-12-24", "E") == 2
    assert store.clear_failure(_STOCK_A) is True
    assert store.clear_failure(_STOCK_A) is False
    assert store.clear_failure(_STOCK_B) is False

    # 銘柄コードをそのまま保存しない。最新の run の 1 行を除き、全ての行が TTL で消える
    items = client.scan(TableName="fanout")["Items"]
    assert _STOCK_A not in json.dumps(items)
    ttl = {
        item["item_key"]["S"]: int(item["expires_at"]["N"])
        for item in items
        if "expires_at" in item
    }
    assert all("expires_at" in item for item in items if item["run_id"]["S"] != "#POINTER")
    assert ttl["RUN"] == int((_NOW + dt.timedelta(days=35)).timestamp())
    assert ttl[stock_key(_STOCK_A)] == int((_NOW + dt.timedelta(days=90)).timestamp())


@mock_aws
def test_the_sqs_queue_sends_in_batches_and_reports_depth() -> None:
    sqs = boto3.client("sqs", region_name=_REGION)
    main = sqs.create_queue(QueueName="main")["QueueUrl"]
    terminal = sqs.create_queue(QueueName="terminal")["QueueUrl"]
    queue = SqsEvaluationQueue(main, terminal, sqs)

    queue.send([json.dumps({"n": i}) for i in range(23)])

    assert queue.depth() == 23
    sqs.send_message(QueueUrl=terminal, MessageBody="x")
    assert queue.depth() == 24


# =============================================================================
# SW. SERIAL / FANOUT の切替
# =============================================================================


def test_the_execution_mode_defaults_to_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EXECUTION_MODE_ENV, raising=False)
    assert evaluation_handler.execution_mode_from_env() == "SERIAL"
    monkeypatch.setenv(EXECUTION_MODE_ENV, "  ")
    assert evaluation_handler.execution_mode_from_env() == "SERIAL"


def test_an_unknown_execution_mode_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EXECUTION_MODE_ENV, "fanout")  # 大文字小文字も黙って読み替えない
    with pytest.raises(ValueError):
        evaluation_handler.execution_mode_from_env()


@pytest.mark.parametrize(
    ("selection", "expected"),
    [("INDEXED", True), ("FULL_SCAN", False), ("SHADOW", False), ("", False)],
)
def test_fanout_needs_indexed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    selection: str,
    expected: bool,
) -> None:
    monkeypatch.setenv(EXECUTION_MODE_ENV, "FANOUT")
    monkeypatch.setenv(SELECTION_MODE_ENV, selection)
    with caplog.at_level(logging.WARNING):
        assert evaluation_handler._fanout_enabled() is expected
    assert ("FANOUT requires INDEXED" in caplog.text) is (not expected)


def test_serial_mode_never_builds_the_fanout_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EXECUTION_MODE_ENV, "SERIAL")
    monkeypatch.setenv(SELECTION_MODE_ENV, "INDEXED")
    assert evaluation_handler._fanout_enabled() is False


# =============================================================================
# T. template
# =============================================================================


def _template() -> dict[str, Any]:
    class _Loader(yaml.SafeLoader):
        pass

    _Loader.add_multi_constructor("!", lambda _l, suffix, node: {f"Fn::{suffix}": node.value})
    return yaml.load(_TEMPLATE.read_text(encoding="utf-8"), Loader=_Loader)


def test_template_parameter_defaults() -> None:
    parameters = _template()["Parameters"]
    assert parameters["EvaluationExecutionMode"]["Default"] == "SERIAL"
    assert parameters["EvaluationExecutionMode"]["AllowedValues"] == ["SERIAL", "FANOUT"]
    assert parameters["EvaluationWorkerReservedConcurrentExecutions"]["Default"] == 4
    assert parameters["EvaluationFanoutMaxPairsPerMessage"]["Default"] == 3000
    assert parameters["EvaluationProviderFailureThreshold"]["Default"] == 10
    assert parameters["EvaluationCompletedCounterShards"]["Default"] == 64


def test_template_queues_follow_the_three_queue_pattern() -> None:
    resources = _template()["Resources"]
    main = resources["EvaluationQueue"]["Properties"]
    terminal = resources["EvaluationTerminalFailureQueue"]["Properties"]
    worker = resources["EvaluationWorkerFunction"]["Properties"]

    assert main["VisibilityTimeout"] == 6 * worker["Timeout"]
    assert main["RedrivePolicy"]["maxReceiveCount"] == 3
    assert main["RedrivePolicy"]["deadLetterTargetArn"] == {
        "Fn::GetAtt": "EvaluationTerminalFailureQueue.Arn"
    }
    assert terminal["RedrivePolicy"]["deadLetterTargetArn"] == {
        "Fn::GetAtt": "EvaluationTerminalFailureDLQ.Arn"
    }
    assert worker["ReservedConcurrentExecutions"] == {
        "Fn::Ref": "EvaluationWorkerReservedConcurrentExecutions"
    }
    [event] = worker["Events"].values()
    assert event["Type"] == "SQS"
    assert event["Properties"]["BatchSize"] == 1


def test_template_rescue_schedule_runs_after_the_dispatcher() -> None:
    events = _template()["Resources"]["EvaluationFunction"]["Properties"]["Events"]
    rescue = events["HourlyFanoutRescue"]["Properties"]
    assert rescue["ScheduleExpression"] == "cron(0 19-23 ? * MON-FRI *)"
    assert rescue["ScheduleExpressionTimezone"] == "Asia/Tokyo"
    assert json.loads(rescue["Input"]) == {
        evaluation_handler.RESCUE_EVENT_KEY: evaluation_handler.RESCUE_EVENT_VALUE
    }


def _actions_of(function: str) -> list[str]:
    actions: list[str] = []
    for policy in _template()["Resources"][function]["Properties"]["Policies"]:
        if isinstance(policy, dict):
            for statement in policy.get("Statement", []):
                action = statement["Action"]
                actions.extend(action if isinstance(action, list) else [action])
    return actions


@pytest.mark.parametrize(
    "function",
    [
        "EvaluationFunction",
        "EvaluationWorkerFunction",
        "EvaluationTerminalFailureHandlerFunction",
    ],
)
def test_template_iam_has_no_scan_delete_or_receive(function: str) -> None:
    actions = _actions_of(function)
    for forbidden in (
        "dynamodb:Scan",
        "dynamodb:DeleteItem",
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:PurgeQueue",
    ):
        assert forbidden not in actions, (function, forbidden)


def test_template_queue_depth_statement_is_read_only() -> None:
    statements = [
        statement
        for policy in _template()["Resources"]["EvaluationFunction"]["Properties"]["Policies"]
        if isinstance(policy, dict)
        for statement in policy.get("Statement", [])
    ]
    [depth] = [s for s in statements if s["Sid"] == "ReadEvaluationQueueDepth"]
    assert depth["Action"] == "sqs:GetQueueAttributes"
    [send] = [s for s in statements if s["Sid"] == "SendEvaluationFanoutMessages"]
    assert send["Resource"] == [{"Fn::GetAtt": "EvaluationQueue.Arn"}]  # 主の行列だけ


def test_template_state_table_has_ttl() -> None:
    table = _template()["Resources"]["EvaluationFanoutStateTable"]["Properties"]
    assert table["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}


def test_template_alarms_exist() -> None:
    resources = _template()["Resources"]
    for name in (
        "EvaluationWorkerFunctionErrorsAlarm",
        "EvaluationTerminalFailureHandlerFunctionErrorsAlarm",
        "EvaluationTerminalFailureDLQMessagesAlarm",
        "EvaluationQueueOldestMessageAlarm",
    ):
        assert resources[name]["Type"] == "AWS::CloudWatch::Alarm", name
        assert resources[name]["Properties"]["AlarmActions"] == [
            {"Fn::Ref": "IncidentNotificationTopic"}
        ]


# =============================================================================
# C. REVIEWER の条件(#53 issuecomment-8029613930)
# =============================================================================

_PENDING_NAMES = (
    "due_count",
    "already_evaluated_count",
    "pending_count",
    "pending_recommendation_count",
)


def _assert_backlog_keeps_unfinished_pairs(summary: Any, serial_summary: Any) -> None:
    """C1: 終わらなかったメッセージの組も pending に入り、backlog_remaining が増える。"""
    for name in _PENDING_NAMES:
        assert getattr(summary, name) == getattr(serial_summary, name), name
    assert summary.pending_count > 0
    assert summary.backlog_remaining == summary.pending_count - summary.evaluated_count
    assert summary.budget_exhausted is True


def test_c1_a_day_when_every_message_failed_keeps_all_pairs_in_the_backlog(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    _serial_env, serial = _serial(config, calendar)
    error = _provider_error(retryable=False)
    env = _Env(
        config,
        calendar,
        market_data=_FailingMarketData({_STOCK_A: error, _STOCK_B: error, _STOCK_C: error}),
    )
    env.fanout.dispatch(_NOW)
    outcomes = env.drain()

    assert {o.state for o in outcomes} == {MessageState.FAILED}
    summary = _audit(_no_side_effects)
    _assert_backlog_keeps_unfinished_pairs(summary, serial.summary)
    assert summary.evaluated_count == 0
    assert summary.backlog_remaining == serial.summary.pending_count
    assert summary.failed_message_count == 3


def test_c1_a_breaker_day_keeps_the_deferred_pairs_in_the_backlog(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    _serial_env, serial = _serial(config, calendar)
    error = _provider_error(retryable=True)
    env = _Env(
        config,
        calendar,
        market_data=_FailingMarketData({_STOCK_B: error, _STOCK_A: error}),
        threshold=2,
    )
    env.fanout.dispatch(_NOW)
    bodies = {parse_message(b).stock_code: b for b in env.queue.sent}
    for stock in (_STOCK_B, _STOCK_A):
        with pytest.raises(RetryableProviderFailureError):
            env.fanout.process_message(bodies[stock], _NOW, TimeBudget())
    deferred = env.fanout.process_message(bodies[_STOCK_C], _NOW, TimeBudget())
    for stock in (_STOCK_B, _STOCK_A):
        env.fanout.record_terminal_failure(bodies[stock], _NOW)

    assert deferred.state is MessageState.DEFERRED
    summary = _audit(_no_side_effects)
    _assert_backlog_keeps_unfinished_pairs(summary, serial.summary)
    assert summary.evaluated_count == 0
    assert summary.backlog_remaining == serial.summary.pending_count
    assert (summary.failed_message_count, summary.deferred_message_count) == (2, 1)


def test_c1_a_day_with_a_lost_message_keeps_its_pairs_in_the_backlog(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    _serial_env, serial = _serial(config, calendar)
    env = _Env(config, calendar)
    env.fanout.dispatch(_NOW)
    lost = parse_message(env.queue.sent.pop())  # 1 通が行方不明
    lost_pairs, _ = env.service.count_due_pairs(
        lost.entries, _NOW, calendar_horizon_days=config.review_improvement.evaluation_horizon_days
    )
    env.drain()

    assert env.fanout.rescue(_NOW + dt.timedelta(hours=1)) is not None
    summary = _audit(_no_side_effects)
    _assert_backlog_keeps_unfinished_pairs(summary, serial.summary)
    assert summary.evaluated_count > 0  # 他の 2 通は評価した
    assert lost_pairs > 0
    assert summary.backlog_remaining == lost_pairs
    assert summary.failed_message_count == 1


def test_c3_f6_due_and_already_evaluated_count_the_counter_row(
    config: AppConfig, calendar: BusinessCalendar, _no_side_effects: dict[str, list[Any]]
) -> None:
    """数の行が 0 でない fixture で、due_count = 開始の時の数の行 + 期日の来た組。"""
    serial_env = _Env(config, calendar)
    serial_env.schedule.set_completed_count(7, _NOW)
    serial = serial_env.service.run_due_evaluations_single_pass(
        _NOW, calendar_horizon_days=config.review_improvement.evaluation_horizon_days
    )
    env = _Env(config, calendar)
    env.schedule.set_completed_count(7, _NOW)
    env.fanout.dispatch(_NOW)
    env.drain()

    summary = _audit(_no_side_effects)
    assert summary.already_evaluated_count == serial.summary.already_evaluated_count == 7
    assert summary.pending_count == serial.summary.pending_count > 0
    assert summary.due_count == serial.summary.due_count == 7 + summary.pending_count
    assert summary.backlog_remaining == serial.summary.backlog_remaining == 0


# --- C2. handler の単位 ---------------------------------------------------------


class _FakeFanout:
    def __init__(self, *, finalized: FinalizeOutcome | None = None) -> None:
        self.finalized = finalized
        self.calls: list[str] = []

    def rescue(self, now: dt.datetime) -> FinalizeOutcome | None:
        self.calls.append("rescue")
        return self.finalized

    def dispatch(self, now: dt.datetime) -> DispatchOutcome:
        self.calls.append("dispatch")
        return DispatchOutcome("2026-12-23", True, 3, self.finalized)

    def process_message(self, body: str, now: dt.datetime, budget: Any) -> WorkerOutcome:
        self.calls.append("process")
        return WorkerOutcome(MessageState.DONE, True, self.finalized)

    def record_terminal_failure(self, body: str, now: dt.datetime) -> WorkerOutcome:
        self.calls.append("terminal")
        return WorkerOutcome(MessageState.TERMINAL_FAILED, True, self.finalized)


def _finalized(unexpected: int) -> FinalizeOutcome:
    return FinalizeOutcome(
        summary=None,
        audit_persisted=True,
        unexpected_failure_count=unexpected,
        notified_partial=False,
    )  # type: ignore[arg-type]


class _NoSerialService:
    """SERIAL の評価が走ったら失敗させる(handler の分岐の確認用)。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def run_due_evaluations_single_pass(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("SERIAL evaluation must not run")


def _patch_handler(
    monkeypatch: pytest.MonkeyPatch, module: Any, config: AppConfig, fake: _FakeFanout
) -> list[dict[str, Any]]:
    built: list[dict[str, Any]] = []

    def _build(cfg: Any, service: Any, **kwargs: Any) -> _FakeFanout:
        built.append({"service": service, **kwargs})
        return fake

    monkeypatch.setattr(module, "load_config", lambda: config)
    monkeypatch.setattr(module, "build_fanout_service", _build)
    if hasattr(module, "build_real_provider_bundle"):
        monkeypatch.setattr(
            module,
            "build_real_provider_bundle",
            lambda now, cfg: type("P", (), {"market_data": None})(),
        )
    if hasattr(module, "RecommendationEvaluationService"):
        monkeypatch.setattr(module, "RecommendationEvaluationService", _NoSerialService)
    return built


def test_c2_h3_the_rescue_event_runs_only_the_rescue_even_in_serial(
    monkeypatch: pytest.MonkeyPatch, config: AppConfig
) -> None:
    monkeypatch.delenv(EXECUTION_MODE_ENV, raising=False)  # 既定の SERIAL
    fake = _FakeFanout()
    built = _patch_handler(monkeypatch, evaluation_handler, config, fake)

    def _no_providers(now: Any, cfg: Any) -> Any:
        raise AssertionError("the rescue must not build the market data providers")

    monkeypatch.setattr(evaluation_handler, "build_real_provider_bundle", _no_providers)
    result = evaluation_handler.handler(
        {evaluation_handler.RESCUE_EVENT_KEY: evaluation_handler.RESCUE_EVENT_VALUE}, None
    )

    assert fake.calls == ["rescue"]
    assert built == [{"service": None, "with_queue": True, "with_schedule": False}]
    assert result == {"execution_mode": "FANOUT", "rescue_finalized": False}


def test_c2_h2_fanout_with_indexed_dispatches_instead_of_serial(
    monkeypatch: pytest.MonkeyPatch, config: AppConfig
) -> None:
    monkeypatch.setenv(EXECUTION_MODE_ENV, "FANOUT")
    monkeypatch.setenv(SELECTION_MODE_ENV, "INDEXED")
    fake = _FakeFanout()
    built = _patch_handler(monkeypatch, evaluation_handler, config, fake)

    result = evaluation_handler.handler({}, None)

    assert fake.calls == ["dispatch"]
    assert [(b["with_queue"], b["with_schedule"]) for b in built] == [(True, True)]
    assert isinstance(built[0]["service"], _NoSerialService)
    assert result["execution_mode"] == "FANOUT"
    assert result["dispatched"] is True


@pytest.mark.parametrize(("unexpected", "raises"), [(0, False), (2, True)])
def test_c2_h4_the_rescue_handler_raises_on_unexpected_failures(
    monkeypatch: pytest.MonkeyPatch, config: AppConfig, unexpected: int, raises: bool
) -> None:
    fake = _FakeFanout(finalized=_finalized(unexpected))
    _patch_handler(monkeypatch, evaluation_handler, config, fake)
    event = {evaluation_handler.RESCUE_EVENT_KEY: evaluation_handler.RESCUE_EVENT_VALUE}

    if raises:
        with pytest.raises(evaluation_handler.EvaluationRunPartialFailureError):
            evaluation_handler.handler(event, None)
    else:
        assert evaluation_handler.handler(event, None)["rescue_finalized"] is True
    assert fake.calls == ["rescue"]


@pytest.mark.parametrize(("unexpected", "raises"), [(0, False), (2, True)])
def test_c2_h1_the_worker_handler_raises_on_unexpected_failures(
    monkeypatch: pytest.MonkeyPatch, config: AppConfig, unexpected: int, raises: bool
) -> None:
    fake = _FakeFanout(finalized=_finalized(unexpected))
    _patch_handler(monkeypatch, evaluation_worker_handler, config, fake)
    event = {"Records": [{"body": "{}"}]}

    if raises:
        with pytest.raises(evaluation_handler.EvaluationRunPartialFailureError):
            evaluation_worker_handler.handler(event, None)
    else:
        assert evaluation_worker_handler.handler(event, None) == {"processed": 1}
    assert fake.calls == ["process"]


@pytest.mark.parametrize(("unexpected", "raises"), [(0, False), (2, True)])
def test_c2_the_terminal_failure_handler_raises_on_unexpected_failures(
    monkeypatch: pytest.MonkeyPatch, config: AppConfig, unexpected: int, raises: bool
) -> None:
    fake = _FakeFanout(finalized=_finalized(unexpected))
    _patch_handler(monkeypatch, evaluation_terminal_failure_handler, config, fake)
    event = {"Records": [{"body": "{}"}]}

    if raises:
        with pytest.raises(evaluation_handler.EvaluationRunPartialFailureError):
            evaluation_terminal_failure_handler.handler(event, None)
    else:
        assert evaluation_terminal_failure_handler.handler(event, None) == {"recorded": 1}
    assert fake.calls == ["terminal"]


# --- C3. template の IAM ------------------------------------------------------------

_STATE_TABLE_ACTIONS = {
    "dynamodb:GetItem",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:Query",
}


def _statements_of(function: str) -> list[dict[str, Any]]:
    return [
        statement
        for policy in _template()["Resources"][function]["Properties"]["Policies"]
        if isinstance(policy, dict)
        for statement in policy.get("Statement", [])
    ]


@pytest.mark.parametrize(
    "function",
    [
        "EvaluationFunction",
        "EvaluationWorkerFunction",
        "EvaluationTerminalFailureHandlerFunction",
    ],
)
def test_c3_t3_state_table_actions_are_exactly_fixed(function: str) -> None:
    """状態の表への Action の集合を、3 つの関数とも完全一致で固定する(#52 の O1 と同じ形)。"""
    on_table = [
        s for s in _statements_of(function) if "EvaluationFanoutStateTable" in json.dumps(s)
    ]
    assert [s["Sid"] for s in on_table] == ["EvaluationFanoutState"]
    [statement] = on_table
    actions = statement["Action"]
    assert set(actions if isinstance(actions, list) else [actions]) == _STATE_TABLE_ACTIONS
    assert statement["Resource"] == [{"Fn::GetAtt": "EvaluationFanoutStateTable.Arn"}]


def test_c3_t6_queue_depth_reads_both_queues_only() -> None:
    [depth] = [
        s for s in _statements_of("EvaluationFunction") if s["Sid"] == "ReadEvaluationQueueDepth"
    ]
    assert depth["Action"] == "sqs:GetQueueAttributes"
    assert depth["Resource"] == [
        {"Fn::GetAtt": "EvaluationQueue.Arn"},
        {"Fn::GetAtt": "EvaluationTerminalFailureQueue.Arn"},
    ]
