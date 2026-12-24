"""評価を銘柄の単位で行列へ配り、並列の worker で処理する(Issue #53。`FANOUT`)。

設計: #53 issuecomment-7995057539・改訂 7995254906(F1〜F4)・追補 7995379546(G1・G2)。
MANAGER の承認 7995443635。USER の判断 8020009175(異常の知らせは 1 日 1 通まで・なるべく古い順・
同時 4 本・費用・設定の読取)。

```
dispatcher  期日の来た未評価の予定の行を Query し(#52 の INDEXED)、銘柄ごとに 1 つのメッセージに
            まとめて主の行列へ送る(古い期日を持つ銘柄から)。最後の期日の判定はしない
worker      1 銘柄のメッセージを評価する(評価の部品は SERIAL と同じ)。結果の行を書き、終えた数を足す
集計        終えた数 == 配った数になった 1 本(dispatcher か worker)が、run summary・監査の記録・
            異常の知らせを 1 回だけ作る(F3)
救済        集計されないまま残った run を、行列が空になってから集計する(F4 の A)。翌日の
            dispatcher は、行列が空でなくても集計する(finalized_with_inflight)
```

★ 冪等性は #52 の 2 段の書込(評価の結果の条件付きの保存 → 済みの印の transaction)のまま。
  結果の行も条件付きの put で書き、同じメッセージを 2 回数えない。
★ 取得の失敗は「データ無し」に潰さない(Phase B2)。再試行できる失敗は SQS の再試行に任せ、
  遮断器に 1 メッセージ 1 回だけ数える(F2)。再試行できない失敗は、その銘柄だけを `FAILED` に
  して、組は未評価のまま翌日へ回す(G2)。
★ 銘柄コード・推奨の識別子は、ログ・通知・run summary に出さない(件数だけ)。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Final

from jstock_advisor.domain.entities.enums import RecommendationType
from jstock_advisor.domain.entities.evaluation_schedule import EvaluationScheduleEntry
from jstock_advisor.domain.jst import evaluation_date_jst
from jstock_advisor.infrastructure.evaluation_fanout_store import (
    EvaluationFanoutStore,
    EvaluationQueue,
    MessageResult,
    MessageState,
    RunState,
    RunStatus,
    build_message_id,
)
from jstock_advisor.infrastructure.evaluation_schedule_store import (
    EvaluationScheduleStore,
    SelectionMode,
)
from jstock_advisor.services.evaluation_run_audit import record_run_summary
from jstock_advisor.services.incident_envelope_publisher import publish_incident_envelope
from jstock_advisor.services.provider_failure_classifier import classify_provider_failure
from jstock_advisor.services.recommendation_evaluation_service import (
    SCHEDULE_LOOKAHEAD_DAYS,
    EvaluationRunSummary,
    MarketDataFetchFailedError,
    RecommendationEvaluationService,
    StockEvaluationEntry,
    StockEvaluationOutcome,
    TimeBudget,
)

logger = logging.getLogger(__name__)
# Issue #413 と同じ: INFO を CloudWatch Logs へ出す(件数だけを出す)。
logger.setLevel(logging.INFO)

#: 評価の実行の形(template の parameter `EvaluationExecutionMode`)。
EXECUTION_MODE_ENV: Final = "EVALUATION_EXECUTION_MODE"
EXECUTION_MODE_SERIAL: Final = "SERIAL"
EXECUTION_MODE_FANOUT: Final = "FANOUT"

#: 1 メッセージの組の上限(parameter `EvaluationFanoutMaxPairsPerMessage`)と、遮断器の閾値
#: (parameter `EvaluationProviderFailureThreshold`)の環境変数と既定。
MAX_PAIRS_ENV: Final = "EVALUATION_FANOUT_MAX_PAIRS_PER_MESSAGE"
PROVIDER_FAILURE_THRESHOLD_ENV: Final = "EVALUATION_PROVIDER_FAILURE_THRESHOLD"
DEFAULT_MAX_PAIRS_PER_MESSAGE: Final = 3000
DEFAULT_PROVIDER_FAILURE_THRESHOLD: Final = 10

#: メッセージの本文の上限の目安(SQS の 256KiB より小さく取る)。超える銘柄は推奨の単位で分ける。
MAX_MESSAGE_BYTES: Final = 200_000

#: 本文の形の版(worker が知らない版を受け取ったら、評価せずに失敗にする)。
MESSAGE_VERSION: Final = 1

#: G2: 同じ銘柄の失敗が続くとき、知らせを出す間隔(続いた評価の日の数。5 営業日 = 週 1 回)。
#: parameter にしない(設定を増やさない。設計の追補 7995379546)。
PERSISTENT_FAILURE_REMINDER_INTERVAL: Final = 5

#: F4 の A: 救済が行列の数を 2 回読む間隔(秒)。
RESCUE_RECHECK_SECONDS: Final = 60

# 異常の知らせ(HF-0 契約の HANDLED_FAILURE)。job_name は evaluation_handler と同じ既存の値。
_INCIDENT_SOURCE_EVALUATION = "evaluation"
_INCIDENT_JOB_NAME_EVALUATION = "evaluation"
_INCIDENT_FAILURE_TYPE = "UNHANDLED_EXCEPTION"
_FAILURE_STAGE_FANOUT_PARTIAL = "FANOUT_PARTIAL"
_REASON_CODE_FANOUT_PARTIAL = "EVALUATION_FANOUT_PARTIAL_DEFERRED"
_FAILURE_STAGE_AGGREGATE_COMMIT = "AGGREGATE_COMMIT"
_REASON_CODE_AGGREGATE_COMMIT_FAILED = "EVALUATION_AGGREGATE_COMMIT_FAILED"
_FAILURE_STAGE_AUDIT_PERSIST = "AUDIT_PERSIST"
_REASON_CODE_AUDIT_PERSIST_FAILED = "EVALUATION_AUDIT_PERSIST_FAILED"

_FINALIZE_FROM_WORKER: Final = frozenset({RunStatus.RUNNING})
_FINALIZE_FROM_RESCUE: Final = frozenset(
    {RunStatus.DISPATCHING, RunStatus.RUNNING, RunStatus.FINALIZING}
)


def run_id_for(now: dt.datetime) -> str:
    """run の識別子(評価の日。JST の暦日)。同じ日に 2 回起動しても同じ値になる。"""
    return evaluation_date_jst(now).isoformat()


def _notify_handled_failure(
    failure_stage: str, reason_code: str, failure_count: int, now: dt.datetime
) -> None:
    """HF-0 契約(#665)の HANDLED_FAILURE。envelope は allowlist のキーだけ(件数・時刻)。"""
    envelope = {
        "source": _INCIDENT_SOURCE_EVALUATION,
        "job_name": _INCIDENT_JOB_NAME_EVALUATION,
        "failure_stage": failure_stage,
        "failure_type": _INCIDENT_FAILURE_TYPE,
        "reason_code": reason_code,
        "occurred_at": now.isoformat(),
        "failure_count": failure_count,
        "failure_class": "HANDLED_FAILURE",
    }
    publish_incident_envelope(envelope)


def _notify_handled_failure_safely(
    failure_stage: str, reason_code: str, failure_count: int, now: dt.datetime
) -> None:
    """知らせの失敗で、集計・監査の記録を止めない(evaluation_handler と同じ理由)。"""
    try:
        _notify_handled_failure(failure_stage, reason_code, failure_count, now)
    except Exception as exc:  # noqa: BLE001 - 知らせの失敗で本処理を止めない
        logger.warning(
            "evaluation fanout: failed to publish HANDLED_FAILURE envelope "
            "failure_stage=%s error_type=%s",
            failure_stage,
            type(exc).__name__,
        )


# --- メッセージの本文 ------------------------------------------------------------


@dataclass(frozen=True)
class FanoutMessage:
    run_id: str
    message_id: str
    stock_code: str
    entries: tuple[StockEvaluationEntry, ...]

    @property
    def pair_count(self) -> int:
        return sum(len(e.business_horizons) + len(e.calendar_horizons) for e in self.entries)

    def to_body(self) -> str:
        return json.dumps(
            {
                "v": MESSAGE_VERSION,
                "run_id": self.run_id,
                "message_id": self.message_id,
                "stock_code": self.stock_code,
                "recommendations": [_entry_to_json(e) for e in self.entries],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


def _entry_to_json(entry: StockEvaluationEntry) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": entry.recommendation_id,
        "at": entry.recommended_at.isoformat(),
        "type": entry.recommendation_type.value,
    }
    if entry.business_horizons:
        item["b"] = list(entry.business_horizons)
    if entry.calendar_horizons:
        item["c"] = list(entry.calendar_horizons)
    return item


class InvalidFanoutMessageError(ValueError):
    """本文の形が違う(版が違う・項目が欠けている)。評価せずに失敗にする。"""


def parse_message(body: str) -> FanoutMessage:
    try:
        raw = json.loads(body)
        if raw.get("v") != MESSAGE_VERSION:
            raise InvalidFanoutMessageError("unknown message version")
        entries = tuple(
            StockEvaluationEntry(
                recommendation_id=str(item["id"]),
                recommended_at=dt.datetime.fromisoformat(str(item["at"])),
                recommendation_type=RecommendationType(str(item["type"])),
                business_horizons=tuple(int(h) for h in item.get("b", [])),
                calendar_horizons=tuple(int(h) for h in item.get("c", [])),
            )
            for item in raw["recommendations"]
        )
        return FanoutMessage(
            run_id=str(raw["run_id"]),
            message_id=str(raw["message_id"]),
            stock_code=str(raw["stock_code"]),
            entries=entries,
        )
    except InvalidFanoutMessageError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise InvalidFanoutMessageError(type(exc).__name__) from None


def parse_message_ids(body: str) -> tuple[str, str] | None:
    """終端の失敗の handler 用: 本文から (run_id, message_id) だけを読む。読めなければ None。"""
    try:
        raw = json.loads(body)
        return str(raw["run_id"]), str(raw["message_id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def build_messages(
    run_id: str, entries: Iterable[EvaluationScheduleEntry], *, max_pairs: int
) -> list[FanoutMessage]:
    """予定の行(期日の順)を、銘柄ごとのメッセージにまとめる。

    * 送る順は「その銘柄の最も古い期日」の順(Query が期日の順なので、最初に現れた順)。
      SQS の標準の行列は順を保証しないので、処理の順は「なるべく古い順」になる(USER の判断)。
    * 1 銘柄の組が `max_pairs` を超えるか、本文が `MAX_MESSAGE_BYTES` を超える時は、推奨の単位で
      分ける(1 つの推奨の組は分けない)。
    """
    if max_pairs < 1:
        raise ValueError("max_pairs must be >= 1")
    by_stock: dict[str, dict[str, dict[str, Any]]] = {}
    for entry in entries:
        recommendations = by_stock.setdefault(entry.stock_code, {})
        group = recommendations.get(entry.recommendation_id)
        if group is None:
            group = recommendations[entry.recommendation_id] = {
                "at": entry.recommended_at,
                "type": entry.recommendation_type,
                "b": set(),
                "c": set(),
            }
        group["b" if entry.axis == "business" else "c"].add(entry.horizon)

    messages: list[FanoutMessage] = []
    for stock_code, recommendations in by_stock.items():
        part = 0
        current: list[StockEvaluationEntry] = []
        current_pairs = 0
        current_bytes = 0
        for recommendation_id, group in recommendations.items():
            item = StockEvaluationEntry(
                recommendation_id=recommendation_id,
                recommended_at=group["at"],
                recommendation_type=group["type"],
                business_horizons=tuple(sorted(group["b"])),
                calendar_horizons=tuple(sorted(group["c"])),
            )
            pairs = len(item.business_horizons) + len(item.calendar_horizons)
            size = len(json.dumps(_entry_to_json(item), separators=(",", ":")).encode("utf-8"))
            if current and (
                current_pairs + pairs > max_pairs or current_bytes + size > MAX_MESSAGE_BYTES
            ):
                messages.append(
                    FanoutMessage(
                        run_id,
                        build_message_id(run_id, stock_code, part),
                        stock_code,
                        tuple(current),
                    )
                )
                part += 1
                current, current_pairs, current_bytes = [], 0, 0
            current.append(item)
            current_pairs += pairs
            current_bytes += size
        if current:
            messages.append(
                FanoutMessage(
                    run_id, build_message_id(run_id, stock_code, part), stock_code, tuple(current)
                )
            )
    return messages


# --- 結果 ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DispatchOutcome:
    run_id: str
    dispatched: bool  # False = 同じ日の run が既にある(2 回目の起動)
    total_messages: int
    finalized: FinalizeOutcome | None


@dataclass(frozen=True)
class FinalizeOutcome:
    summary: EvaluationRunSummary
    audit_persisted: bool
    unexpected_failure_count: int
    notified_partial: bool


@dataclass(frozen=True)
class WorkerOutcome:
    state: MessageState | None  # None = 重複の配信・run の行が無い(何も数えない)
    counted: bool
    finalized: FinalizeOutcome | None


class RetryableProviderFailureError(Exception):
    """再試行できる取得の失敗(SQS の再試行に任せるため、worker から外へ出す)。本文は型名だけ。"""

    def __init__(self, original: Exception) -> None:
        super().__init__(type(original).__name__)
        self.original = original


# --- 本体 -----------------------------------------------------------------------------


class EvaluationFanoutService:
    def __init__(
        self,
        *,
        evaluation_service: RecommendationEvaluationService | None,
        store: EvaluationFanoutStore,
        queue: EvaluationQueue | None,
        schedule_store: EvaluationScheduleStore | None,
        calendar_horizon_days: int,
        max_pairs_per_message: int = DEFAULT_MAX_PAIRS_PER_MESSAGE,
        provider_failure_threshold: int = DEFAULT_PROVIDER_FAILURE_THRESHOLD,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        if provider_failure_threshold < 1:
            raise ValueError("provider_failure_threshold must be >= 1")
        self._evaluation = evaluation_service
        self._store = store
        self._queue = queue
        self._schedule = schedule_store
        self._calendar_horizon_days = calendar_horizon_days
        self._max_pairs = max_pairs_per_message
        self._threshold = provider_failure_threshold
        self._sleep = sleep
        self._clock = clock

    # --- dispatcher -------------------------------------------------------------

    def dispatch(self, now: dt.datetime) -> DispatchOutcome:
        """その日の run を作り、銘柄ごとのメッセージを送る(Scheduler の再試行でも 1 回だけ)。"""
        if self._schedule is None or self._queue is None:
            raise RuntimeError("dispatch needs the schedule store and the queue")
        run_id = run_id_for(now)
        previous_run_id = self._store.get_latest_run_id()
        if previous_run_id is not None and previous_run_id != run_id:
            # F4: 前の run が集計されていなければ、配る前に集計する(行列が空でなくても)。
            self.rescue(now, force=True, run_id=previous_run_id)

        state = RunState(
            run_id=run_id,
            status=RunStatus.DISPATCHING,
            started_at=now,
            completed_baseline=self._schedule.get_completed_count(),
            previous_run_id=previous_run_id if previous_run_id != run_id else None,
        )
        if not self._store.create_run(state):
            logger.warning("evaluation fanout: run already exists; not dispatching again")
            return DispatchOutcome(run_id, False, 0, None)
        self._store.set_latest_run_id(run_id)

        until = evaluation_date_jst(now) + dt.timedelta(days=SCHEDULE_LOOKAHEAD_DAYS)
        messages = build_messages(
            run_id, self._schedule.iter_pending(until), max_pairs=self._max_pairs
        )
        # C1: 配る時点で期日が来ている組・推奨の数を数える(SERIAL の「開始の時点で期日が来ていた
        # 未評価の組」と同じ意味)。失敗・見送り・行方不明のメッセージの組も pending に入る。
        due_pairs, due_recommendations = self._count_due(messages, now)
        self._queue.send([message.to_body() for message in messages])
        logger.info(
            "evaluation fanout dispatched: messages=%d pairs=%d due_pairs=%d completed_baseline=%d",
            len(messages),
            sum(message.pair_count for message in messages),
            due_pairs,
            state.completed_baseline,
        )
        updated = self._store.set_dispatched(
            run_id, len(messages), due_pairs=due_pairs, due_recommendations=due_recommendations
        )
        finalized: FinalizeOutcome | None = None
        # F3: 全ての worker が「配った数」を書く前に終わっていたら、dispatcher が集計する。
        if updated is not None and updated.completed_messages == updated.total_messages:
            finalized = self._finalize(run_id, now, allowed=_FINALIZE_FROM_WORKER)
        return DispatchOutcome(run_id, True, len(messages), finalized)

    def _count_due(self, messages: list[FanoutMessage], now: dt.datetime) -> tuple[int, int]:
        if self._evaluation is None:
            raise RuntimeError("dispatch needs the evaluation service")
        pairs = recommendations = 0
        for message in messages:
            p, r = self._evaluation.count_due_pairs(
                message.entries, now, calendar_horizon_days=self._calendar_horizon_days
            )
            pairs += p
            recommendations += r
        return pairs, recommendations

    # --- worker -----------------------------------------------------------------

    def process_message(self, body: str, now: dt.datetime, budget: TimeBudget) -> WorkerOutcome:
        """1 銘柄のメッセージを評価する。

        再試行できる取得の失敗は `RetryableProviderFailureError` で外へ出す(SQS の再試行)。
        それ以外は結果の行で終える(例外を出さない)。
        """
        if self._evaluation is None:
            raise RuntimeError("process_message needs the evaluation service")
        message = parse_message(body)
        run = self._store.get_run(message.run_id)
        if run is None:
            logger.warning("evaluation fanout: run row not found; message dropped")
            return WorkerOutcome(None, False, None)

        if run.provider_failure_count >= self._threshold:
            # F2: 遮断器が入っている。取得をせずに見送る(組は未評価のまま翌日へ)。
            return self._finish(
                message, MessageResult(message.message_id, MessageState.DEFERRED), now
            )

        try:
            outcome = self._evaluation.evaluate_stock_entries(
                message.stock_code,
                message.entries,
                now,
                calendar_horizon_days=self._calendar_horizon_days,
                budget=budget,
            )
        except MarketDataFetchFailedError as failure:
            if classify_provider_failure(failure.original):
                # F2: 1 メッセージ 1 回だけ数える(印の行の条件付きの put)。
                self._store.mark_provider_failure_once(message.run_id, message.message_id)
                logger.warning(
                    "evaluation fanout: retryable provider failure; leaving to SQS retry "
                    "exception=%s",
                    type(failure.original).__name__,
                )
                raise RetryableProviderFailureError(failure.original) from None
            # G2: 再試行しても結果が変わらない。この銘柄だけを FAILED にする(他は止めない)。
            streak = self._store.record_failure(
                message.stock_code, message.run_id, type(failure.original).__name__
            )
            logger.warning(
                "evaluation fanout: non-retryable provider failure; message failed "
                "exception=%s consecutive_failed_days=%d",
                type(failure.original).__name__,
                streak,
            )
            result = MessageResult(message.message_id, MessageState.FAILED, failure_streak=streak)
            return self._finish(message, result, now)

        recovered = self._store.clear_failure(message.stock_code)
        return self._finish(message, _result_from(message.message_id, outcome, recovered), now)

    def record_terminal_failure(self, body: str, now: dt.datetime) -> WorkerOutcome:
        """終端の失敗の handler: 再試行を使い切ったメッセージを `TERMINAL_FAILED` で終える。"""
        ids = parse_message_ids(body)
        if ids is None:
            logger.warning("evaluation fanout: terminal failure message is not readable")
            return WorkerOutcome(None, False, None)
        run_id, message_id = ids
        if self._store.get_run(run_id) is None:
            logger.warning("evaluation fanout: run row not found for a terminal failure")
            return WorkerOutcome(None, False, None)
        result = MessageResult(message_id, MessageState.TERMINAL_FAILED)
        return self._finish_ids(run_id, result, now)

    def _finish(
        self, message: FanoutMessage, result: MessageResult, now: dt.datetime
    ) -> WorkerOutcome:
        return self._finish_ids(message.run_id, result, now)

    def _finish_ids(self, run_id: str, result: MessageResult, now: dt.datetime) -> WorkerOutcome:
        if not self._store.put_result(run_id, result):
            # 重複の配信。終えた数は 1 回目で足してある。
            return WorkerOutcome(result.state, False, None)
        updated = self._store.add_completed(run_id, evaluated=result.evaluated)
        finalized: FinalizeOutcome | None = None
        if (
            updated is not None
            and updated.status is RunStatus.RUNNING
            and updated.total_messages is not None
            and updated.completed_messages == updated.total_messages
        ):
            finalized = self._finalize(run_id, now, allowed=_FINALIZE_FROM_WORKER)
        return WorkerOutcome(result.state, True, finalized)

    # --- 救済 --------------------------------------------------------------------

    def rescue(
        self, now: dt.datetime, *, force: bool = False, run_id: str | None = None
    ) -> FinalizeOutcome | None:
        """集計されないまま残った run を集計する(F4)。

        force=False(救済の schedule): 行列の待ち + 処理中が、1 分あけた 2 回とも 0 の時だけ進める。
        force=True(翌日の dispatcher): 行列が空でなくても集計する(`finalized_with_inflight`)。
        """
        target = run_id or self._store.get_latest_run_id()
        if target is None:
            return None
        run = self._store.get_run(target)
        if run is None or run.status is RunStatus.FINALIZED:
            return None
        inflight = self._queue_is_busy()
        if inflight and not force:
            logger.info("evaluation fanout rescue: queue not empty; waiting for the next chance")
            return None
        return self._finalize(target, now, allowed=_FINALIZE_FROM_RESCUE, inflight=inflight)

    def _queue_is_busy(self) -> bool:
        if self._queue is None:
            return False
        if self._queue.depth() > 0:
            return True
        # 数は概数で、少し遅れて更新される。1 分あけて 2 回とも 0 の時だけ「空」とみなす。
        self._sleep(RESCUE_RECHECK_SECONDS)
        return self._queue.depth() > 0

    # --- 集計 -----------------------------------------------------------------------

    def _finalize(
        self,
        run_id: str,
        now: dt.datetime,
        *,
        allowed: frozenset[RunStatus],
        inflight: bool = False,
    ) -> FinalizeOutcome | None:
        if not self._store.try_begin_finalize(run_id, allowed):
            return None  # 別の 1 本が集計している / 済んでいる
        run = self._store.get_run(run_id)
        if run is None:  # pragma: no cover - 直前に状態を変えた行
            return None
        results = self._store.list_results(run_id)
        previous_late = 0
        if run.previous_run_id:
            previous = self._store.get_run(run.previous_run_id)
            previous_late = previous.late_evaluated_count if previous is not None else 0
        completed_at = self._clock()
        summary = summarize(
            run,
            results,
            completed_at=completed_at,
            finalized_with_inflight=inflight,
            previous_run_late_evaluated_count=previous_late,
        )
        unexpected = sum(r.unexpected_failures for r in results)
        _log_summary(summary, unexpected)

        notified = False
        if _needs_partial_notification(run, results, summary):
            not_done = summary.failed_message_count + summary.deferred_message_count
            _notify_handled_failure_safely(
                _FAILURE_STAGE_FANOUT_PARTIAL, _REASON_CODE_FANOUT_PARTIAL, max(not_done, 1), now
            )
            notified = True
        elif summary.persistent_failed_message_count > 0:
            logger.warning(
                "evaluation fanout: persistent failures without notification count=%d",
                summary.persistent_failed_message_count,
            )
        if summary.aggregate_commit_failed_count > 0:
            _notify_handled_failure_safely(
                _FAILURE_STAGE_AGGREGATE_COMMIT,
                _REASON_CODE_AGGREGATE_COMMIT_FAILED,
                summary.aggregate_commit_failed_count,
                now,
            )
        audit_persisted = record_run_summary(
            summary, run_started_at=run.started_at, run_completed_at=completed_at
        )
        if not audit_persisted:
            _notify_handled_failure_safely(
                _FAILURE_STAGE_AUDIT_PERSIST, _REASON_CODE_AUDIT_PERSIST_FAILED, 1, now
            )
        self._store.complete_finalize(run_id, finalized_with_inflight=inflight)
        return FinalizeOutcome(summary, audit_persisted, unexpected, notified)


def _result_from(
    message_id: str, outcome: StockEvaluationOutcome, recovered: bool
) -> MessageResult:
    return MessageResult(
        message_id=message_id,
        state=MessageState.DONE,
        due_pairs=outcome.due_pairs,
        recommendations=outcome.recommendations,
        recommendations_scanned=outcome.recommendations_scanned,
        evaluated=outcome.evaluated,
        business_evaluated=outcome.business_evaluated,
        calendar_evaluated=outcome.calendar_evaluated,
        skipped=outcome.skipped,
        business_skipped=outcome.business_skipped,
        calendar_skipped=outcome.calendar_skipped,
        concurrent_conflicts=outcome.concurrent_conflicts,
        aggregate_commit_failures=outcome.aggregate_commit_failures,
        unexpected_failures=outcome.unexpected_failures,
        invalid_base_prices=outcome.invalid_base_prices,
        missing=outcome.missing,
        provider_calls=outcome.provider_calls,
        schedule_mark_failures=outcome.schedule_mark_failures,
        budget_exhausted=outcome.budget_exhausted,
        recovered=recovered,
    )


def _needs_partial_notification(
    run: RunState, results: list[MessageResult], summary: EvaluationRunSummary
) -> bool:
    """G2: 異常の知らせ(1 日 1 通)を出す日か。

    出す: 新しい失敗(続いた日数 1)・5 営業日ごとの催促・遮断器の見送り・終端の失敗・
    行方不明のメッセージ・行列が空でないまま集計した日・配り終えていない run(配った数が無い)。
    出さない: 続く失敗だけの日(件数とログの WARNING に残す)。
    """
    if run.total_messages is None:
        return True  # dispatcher が配る途中で止まった(救済が集計した)
    if summary.deferred_message_count > 0 or summary.finalized_with_inflight:
        return True
    for result in results:
        if result.state is MessageState.TERMINAL_FAILED:
            return True
        if result.state is MessageState.FAILED and (
            result.failure_streak <= 1
            or result.failure_streak % PERSISTENT_FAILURE_REMINDER_INTERVAL == 0
        ):
            return True
    failed_in_results = sum(
        1 for r in results if r.state in (MessageState.FAILED, MessageState.TERMINAL_FAILED)
    )
    return summary.failed_message_count > failed_in_results  # 行方不明のメッセージ


def summarize(
    run: RunState,
    results: list[MessageResult],
    *,
    completed_at: dt.datetime,
    finalized_with_inflight: bool,
    previous_run_late_evaluated_count: int,
) -> EvaluationRunSummary:
    """結果の行を足して、SERIAL と同じ意味の run summary を作る(設計 5 節の表)。

    due_count = 開始の時の数の行 + 期日の来ていた未評価の組の和。already_evaluated_count =
    開始の時の数の行。backlog_remaining = pending_count − evaluated_count(今の式と同じ)。
    budget_exhausted は「その日に全部を処理しきれなかった」(予算・見送り・失敗・行方不明のどれか)。

    C1(REVIEWER): pending は、配った時点で期日が来ていた組の数(`dispatched_due_pairs`)で数える。
    失敗・見送り・行方不明のメッセージの組も入るので、backlog_remaining は終わらなかった分だけ増える
    (SERIAL で予算が尽きた日と同じ)。配り終えていない run(None)は、結果の行の和に戻す。
    worker が日付をまたいで期日の来た組を多く評価したときに負にならないよう、0 で止める。
    """
    if run.dispatched_due_pairs is not None:
        pending = run.dispatched_due_pairs
        pending_recommendations = run.dispatched_due_recommendations or 0
    else:
        pending = sum(r.due_pairs for r in results)
        pending_recommendations = sum(r.recommendations for r in results)
    evaluated = sum(r.evaluated for r in results)
    failed = sum(
        1 for r in results if r.state in (MessageState.FAILED, MessageState.TERMINAL_FAILED)
    )
    lost = 0
    if run.total_messages is not None:
        lost = max(run.total_messages - len(results), 0)
    deferred = sum(1 for r in results if r.state is MessageState.DEFERRED)
    budget = any(r.budget_exhausted for r in results)
    started_at = run.started_at
    return EvaluationRunSummary(
        due_count=run.completed_baseline + pending,
        already_evaluated_count=run.completed_baseline,
        pending_count=pending,
        pending_recommendation_count=pending_recommendations,
        evaluated_count=evaluated,
        skipped_due_to_data_error_count=sum(r.skipped for r in results),
        business_evaluated_count=sum(r.business_evaluated for r in results),
        calendar_evaluated_count=sum(r.calendar_evaluated for r in results),
        business_skipped_count=sum(r.business_skipped for r in results),
        calendar_skipped_count=sum(r.calendar_skipped for r in results),
        backlog_remaining=max(pending - evaluated, 0),
        budget_exhausted=(
            budget or failed > 0 or deferred > 0 or lost > 0 or run.total_messages is None
        ),
        recommendations_scanned=sum(r.recommendations_scanned for r in results),
        missing_recommendation_count=sum(r.missing for r in results),
        provider_call_count=sum(r.provider_calls for r in results),
        duration_ms=max(int((completed_at - started_at).total_seconds() * 1000), 0),
        concurrent_conflict_count=sum(r.concurrent_conflicts for r in results),
        aggregate_commit_failed_count=sum(r.aggregate_commit_failures for r in results),
        selection_mode=SelectionMode.INDEXED.value,
        schedule_mark_failed_count=sum(r.schedule_mark_failures for r in results),
        execution_mode=EXECUTION_MODE_FANOUT,
        failed_message_count=failed + lost,
        deferred_message_count=deferred,
        persistent_failed_message_count=sum(
            1 for r in results if r.state is MessageState.FAILED and r.failure_streak >= 2
        ),
        recovered_message_count=sum(1 for r in results if r.recovered),
        finalized_with_inflight=finalized_with_inflight,
        previous_run_late_evaluated_count=previous_run_late_evaluated_count,
    )


def _log_summary(summary: EvaluationRunSummary, unexpected_failures: int) -> None:
    logger.info(
        "evaluation fanout finalized: evaluated=%d (business=%d calendar=%d) skipped=%d "
        "due_horizons=%d already_evaluated=%d pending_horizons=%d pending_recommendations=%d "
        "backlog_remaining=%d budget_exhausted=%s recommendations_scanned=%d missing=%d "
        "provider_calls=%d duration_ms=%d unexpected_failures=%d failed_messages=%d "
        "deferred_messages=%d persistent_failed_messages=%d recovered_messages=%d "
        "finalized_with_inflight=%s previous_run_late_evaluated=%d schedule_mark_failed=%d",
        summary.evaluated_count,
        summary.business_evaluated_count,
        summary.calendar_evaluated_count,
        summary.skipped_due_to_data_error_count,
        summary.due_count,
        summary.already_evaluated_count,
        summary.pending_count,
        summary.pending_recommendation_count,
        summary.backlog_remaining,
        summary.budget_exhausted,
        summary.recommendations_scanned,
        summary.missing_recommendation_count,
        summary.provider_call_count,
        summary.duration_ms,
        unexpected_failures,
        summary.failed_message_count,
        summary.deferred_message_count,
        summary.persistent_failed_message_count,
        summary.recovered_message_count,
        summary.finalized_with_inflight,
        summary.previous_run_late_evaluated_count,
        summary.schedule_mark_failed_count,
    )


__all__ = [
    "EXECUTION_MODE_FANOUT",
    "EXECUTION_MODE_SERIAL",
    "DispatchOutcome",
    "EvaluationFanoutService",
    "FanoutMessage",
    "FinalizeOutcome",
    "InvalidFanoutMessageError",
    "RetryableProviderFailureError",
    "WorkerOutcome",
    "build_messages",
    "parse_message",
    "run_id_for",
    "summarize",
]
