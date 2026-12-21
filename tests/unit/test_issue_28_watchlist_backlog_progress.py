"""Issue #28: ウォッチリストの処理待ちの滞留の検知(S-6)を、処理が進んでいる間は鳴らさない。

USER 決定(案 B。#28 issuecomment-7402738932):
    - 最古の経過が 600 秒超 × 3 点でも、同じ 3 点の間に処理が進んでいれば
      (SQS NumberOfMessagesDeleted の合計 > 0)滞留とみなさない
    - ただし最古が 3,600 秒超 × 3 点なら、進んでいても通知する
    - 消えた数のデータ点が無い・時刻が合わないときは 0(進んでいない。検知の側)

合格基準(設計 issuecomment-7402493162 の 5 節と、調査 issuecomment-7544780172 の 4 節):
    T1 平常の朝(進んでいる)は鳴らない          T2 消えた数 0・データ点なしは鳴る
    T3 3,600 秒超 × 3 点は進んでいても鳴る      T4 1 点でも 600 以下なら鳴らない
    T5 合計は同じ 3 点だけ                       T6 GetMetricData は 1 回で query が 4 つ
    T7 消えた数は時刻で突き合わせる(欠け・余分) T8 境界(600・601、3,600・3,601、0・1)

値は全て架空(#24 の観測の形をまねた丸めた値)。時刻は固定の値で、wall clock・freezegun は
使わない。AWS は使わない(CloudWatch は偽物に差し替える)。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any

import boto3
import pytest

from jstock_advisor.lambda_handlers import watchlist_batch_reconciler_handler as handler_module

_UTC = dt.UTC
# 平日の朝 06:31 JST(= 前日 21:31 UTC)の reconciler。直前の点は 06:15・06:20・06:25 JST。
_NOW = dt.datetime(2026, 12, 3, 21, 31, tzinfo=_UTC)
_T0615 = dt.datetime(2026, 12, 3, 21, 15, tzinfo=_UTC)
_T0610 = _T0615 - dt.timedelta(minutes=5)
_T0620 = _T0615 + dt.timedelta(minutes=5)
_T0625 = _T0615 + dt.timedelta(minutes=10)
_POINTS = [_T0615, _T0620, _T0625]

_OLDEST = handler_module._METRIC_ID_OLDEST_MESSAGE_AGE
_DELETED = handler_module._METRIC_ID_MESSAGES_DELETED


def _metrics(oldest: list[float], deleted: list[float] | None) -> dict[str, list[float]]:
    metrics: dict[str, list[float]] = {
        _OLDEST: oldest,
        handler_module._METRIC_ID_THROTTLES: [],
        handler_module._METRIC_ID_INVOCATIONS: [],
    }
    if deleted is not None:
        metrics[_DELETED] = deleted
    return metrics


def _detect(oldest: list[float], deleted: list[float] | None) -> dict[str, Any] | None:
    return handler_module._detect_watchlist_queue_backlog(_metrics(oldest, deleted), _NOW)


class _FakeCloudWatch:
    def __init__(self, results: list[dict[str, Any]]) -> None:
        self.results = results
        self.calls: list[dict[str, Any]] = []

    def get_metric_data(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"MetricDataResults": self.results}


_Install = Callable[[list[dict[str, Any]]], "_FakeCloudWatch"]


@pytest.fixture
def fake_cloudwatch(monkeypatch: pytest.MonkeyPatch) -> _Install:
    monkeypatch.setenv("WATCHLIST_SCREENING_QUEUE_NAME", "example-queue")
    monkeypatch.setenv("WATCHLIST_WORKER_FUNCTION_NAME", "example-worker")

    def _install(results: list[dict[str, Any]]) -> _FakeCloudWatch:
        fake = _FakeCloudWatch(results)
        monkeypatch.setattr(boto3, "client", lambda _service: fake)
        return fake

    return _install


def _result(metric_id: str, timestamps: list[dt.datetime], values: list[float]) -> dict[str, Any]:
    return {"Id": metric_id, "Timestamps": timestamps, "Values": values}


# --- T1 平常の朝は鳴らない ------------------------------------------------------------------


def test_t1_a_normal_morning_with_progress_is_not_a_backlog(fake_cloudwatch: _Install) -> None:
    """#24 で誤検知した朝の形(最古は 700〜1,200 秒・その間に 5 分ごと約 280 件が消えた)。"""
    fake_cloudwatch(
        [
            _result(_OLDEST, _POINTS, [700.0, 970.0, 1140.0]),
            _result(_DELETED, _POINTS, [280.0, 290.0, 170.0]),
            _result("throttles", [_T0615], [0.0]),
            _result("invocations", [_T0615], [980.0]),
        ]
    )

    metrics = handler_module._fetch_watchlist_worker_metrics(_NOW)

    assert handler_module._detect_watchlist_queue_backlog(metrics, _NOW) is None


def test_t1_one_deleted_message_is_enough_to_count_as_progress() -> None:
    assert _detect([700.0, 970.0, 1140.0], [0.0, 1.0, 0.0]) is None


# --- T2 進んでいなければ鳴る ----------------------------------------------------------------


@pytest.mark.parametrize(
    "deleted",
    [
        [0.0, 0.0, 0.0],  # 消えた数が 0
        None,  # 消えた数のデータ点が無い(応答に無い)
        [],  # 空
    ],
)
def test_t2_no_progress_is_a_backlog(deleted: list[float] | None) -> None:
    result = _detect([700.0, 970.0, 1140.0], deleted)

    assert result is not None
    assert result["reason_code"] == handler_module._REASON_CODE_WATCHLIST_QUEUE_BACKLOG
    assert result["failure_type"] == "OLDEST_MESSAGE_AGE_EXCEEDED"
    assert result["occurred_at"] == _NOW.isoformat()


def test_t2_a_stalled_worker_is_detected_through_the_fetch(fake_cloudwatch: _Install) -> None:
    fake_cloudwatch(
        [
            _result(_OLDEST, _POINTS, [700.0, 1000.0, 1300.0]),
            _result(_DELETED, _POINTS, [0.0, 0.0, 0.0]),
        ]
    )

    metrics = handler_module._fetch_watchlist_worker_metrics(_NOW)

    assert handler_module._detect_watchlist_queue_backlog(metrics, _NOW) is not None


def test_t2_deleted_series_of_a_different_length_is_not_used() -> None:
    """揃っていない消えた数(長さが最古の経過と違う)は、進んでいる根拠にしない。"""
    assert _detect([700.0, 970.0, 1140.0], [300.0, 300.0]) is not None


# --- T3 上限を超えれば、進んでいても鳴る --------------------------------------------------------


def test_t3_beyond_the_ceiling_is_a_backlog_even_with_progress() -> None:
    result = _detect([3700.0, 4000.0, 4300.0], [75.0, 75.0, 75.0])

    assert result is not None
    assert result["reason_code"] == handler_module._REASON_CODE_WATCHLIST_QUEUE_BACKLOG


def test_t3_ceiling_needs_all_three_points() -> None:
    assert _detect([3500.0, 3700.0, 4000.0], [75.0, 75.0, 75.0]) is None


# --- T4 1 点でも 600 以下なら鳴らない(今と同じ) ------------------------------------------------


def test_t4_one_point_at_or_below_the_threshold_is_not_a_backlog() -> None:
    assert _detect([576.0, 871.0, 1153.0], [0.0, 0.0, 0.0]) is None
    assert _detect([700.0, 970.0], [0.0, 0.0]) is None  # 3 点に満たない


# --- T5 合計は同じ 3 点だけ ------------------------------------------------------------------


def test_t5_progress_before_the_three_points_does_not_count() -> None:
    """3 点より前に消えた数があっても、3 点の間に進んでいなければ鳴る。"""
    assert _detect([300.0, 700.0, 1000.0, 1300.0], [500.0, 0.0, 0.0, 0.0]) is not None


def test_t5_progress_inside_the_three_points_counts() -> None:
    assert _detect([300.0, 700.0, 1000.0, 1300.0], [0.0, 0.0, 0.0, 5.0]) is None


# --- T6 GetMetricData は 1 回で query が 4 つ -------------------------------------------------


def test_t6_one_call_with_four_queries(fake_cloudwatch: _Install) -> None:
    fake = fake_cloudwatch([])

    metrics = handler_module._fetch_watchlist_worker_metrics(_NOW)

    assert len(fake.calls) == 1
    queries = {q["Id"]: q for q in fake.calls[0]["MetricDataQueries"]}
    assert set(queries) == {_OLDEST, _DELETED, "throttles", "invocations"}
    deleted = queries[_DELETED]["MetricStat"]
    assert deleted["Metric"]["Namespace"] == "AWS/SQS"
    assert deleted["Metric"]["MetricName"] == "NumberOfMessagesDeleted"
    assert deleted["Metric"]["Dimensions"] == [{"Name": "QueueName", "Value": "example-queue"}]
    assert deleted["Stat"] == "Sum"
    # 最古の経過と同じ Period(timestamp を揃えるため)。
    assert deleted["Period"] == queries[_OLDEST]["MetricStat"]["Period"] == 300
    assert metrics[_DELETED] == []  # 最古の経過が無ければ、揃える点も無い


# --- T7 時刻で突き合わせる ---------------------------------------------------------------------


def test_t7_an_extra_later_deleted_point_is_not_counted(fake_cloudwatch: _Install) -> None:
    """消えた数が 1 点多い(最古の経過の最後の点より後)。末尾から数で取ると、その点を数える。"""
    fake_cloudwatch(
        [
            _result(_OLDEST, _POINTS, [700.0, 1000.0, 1300.0]),
            _result(_DELETED, [*_POINTS, _NOW], [0.0, 0.0, 0.0, 40.0]),
        ]
    )

    metrics = handler_module._fetch_watchlist_worker_metrics(_NOW)

    assert metrics[_DELETED] == [0.0, 0.0, 0.0]
    assert handler_module._detect_watchlist_queue_backlog(metrics, _NOW) is not None


def test_t7_a_missing_deleted_point_is_zero_not_shifted(fake_cloudwatch: _Install) -> None:
    """消えた数が 1 点欠ける(06:20 が無い)。数で揃えると、前の点がずれて入る。"""
    fake_cloudwatch(
        [
            _result(_OLDEST, [_T0610, *_POINTS], [400.0, 700.0, 1000.0, 1300.0]),
            _result(_DELETED, [_T0610, _T0615, _T0625], [90.0, 0.0, 0.0]),
        ]
    )

    metrics = handler_module._fetch_watchlist_worker_metrics(_NOW)

    assert metrics[_DELETED] == [90.0, 0.0, 0.0, 0.0]
    assert handler_module._detect_watchlist_queue_backlog(metrics, _NOW) is not None


def test_t7_descending_api_order_is_aligned_by_time(fake_cloudwatch: _Install) -> None:
    """API が新→古の順で返しても、消えた数は最古の経過と同じ点に揃う。"""
    fake_cloudwatch(
        [
            _result(_OLDEST, list(reversed(_POINTS)), [1300.0, 1000.0, 700.0]),
            _result(_DELETED, list(reversed(_POINTS)), [0.0, 0.0, 12.0]),
        ]
    )

    metrics = handler_module._fetch_watchlist_worker_metrics(_NOW)

    assert metrics[_OLDEST] == [700.0, 1000.0, 1300.0]
    assert metrics[_DELETED] == [12.0, 0.0, 0.0]
    assert handler_module._detect_watchlist_queue_backlog(metrics, _NOW) is None


def test_t7_unmatched_timestamps_count_as_no_progress(fake_cloudwatch: _Install) -> None:
    """消えた数の点の時刻が、最古の経過のどの点とも合わない。"""
    shifted = [t + dt.timedelta(minutes=1) for t in _POINTS]
    fake_cloudwatch(
        [
            _result(_OLDEST, _POINTS, [700.0, 1000.0, 1300.0]),
            _result(_DELETED, shifted, [50.0, 50.0, 50.0]),
        ]
    )

    metrics = handler_module._fetch_watchlist_worker_metrics(_NOW)

    assert metrics[_DELETED] == [0.0, 0.0, 0.0]
    assert handler_module._detect_watchlist_queue_backlog(metrics, _NOW) is not None


# --- T8 境界 ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("oldest", "deleted", "detected"),
    [
        ([600.0, 600.0, 600.0], [0.0, 0.0, 0.0], False),  # 600 ちょうどは超えない
        ([601.0, 601.0, 601.0], [0.0, 0.0, 0.0], True),
        ([601.0, 601.0, 601.0], [0.0, 0.0, 1.0], False),  # 1 件でも進めば鳴らない
        # 3,600 ちょうどは上限を超えない
        ([3600.0, 3600.0, 3600.0], [1.0, 1.0, 1.0], False),
        ([3601.0, 3601.0, 3601.0], [1.0, 1.0, 1.0], True),
        ([3601.0, 3601.0, 3601.0], [0.0, 0.0, 0.0], True),
    ],
)
def test_t8_boundaries(oldest: list[float], deleted: list[float], detected: bool) -> None:
    assert (_detect(oldest, deleted) is not None) is detected


def test_t8_ceiling_constant_is_the_user_decision() -> None:
    assert handler_module._QUEUE_BACKLOG_THRESHOLD_SECONDS == 600
    assert handler_module._QUEUE_BACKLOG_CEILING_SECONDS == 3600
    assert handler_module._QUEUE_BACKLOG_SUSTAINED_DATAPOINTS == 3


# --- 既存の呼び出し元の差し替え(529・666 など)との互換 ---


def test_an_empty_metrics_dict_is_not_a_backlog() -> None:
    assert handler_module._detect_watchlist_queue_backlog({}, _NOW) is None
