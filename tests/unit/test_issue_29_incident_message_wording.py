"""Issue #29: 異常の通知の文面(USER 決定 = 案 2。#29 issuecomment-7402748978)。

確かめること(設計 issuecomment-7402540763 の 5 節と、調査 issuecomment-7544735883 の 4 節):

    C1  UNHANDLED の 1 行目が、記録の存在を含意しない(「記録しました」を書かない)
    C2  Alarm 経路(payload に件数なし)は、累計の回数を「同じエラーの通知: N回目(初回 M/D)」で
        出し、「件数」を出さない。初回が無いときは括弧ごと出さない
    C3  S-4・S-7(連続日数あり)は「連続日数」「継続中」だけを出す(同じ値の「件数」を重ねない)
    C4  HANDLED の「件数」は今までどおり(その回の件数)。回数の行は出さない
    C5  初回の日付は JST の暦日の「月/日」(0 で埋めない。年は出さない)
    C6  中継は「その回の件数」と「累計の回数」を分けて渡す(件数が無ければ回数を件数へ入れる、
        という以前の渡し方に戻らない)。状態の記録の初回が読めなければ None にする

時刻は全て固定の値(wall clock・freezegun は使わない)。AWS は使わない(中継の状態の記録は
monkeypatch で差し替える)。
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from jstock_advisor.domain.notification import incident_message
from jstock_advisor.domain.notification.incident_message import (
    IncidentJob,
    IncidentNotice,
    build_incident_message,
)
from jstock_advisor.domain.notification.incident_signal import FailureClass
from jstock_advisor.infrastructure.aws import incident_state_tracker as tracker
from jstock_advisor.lambda_handlers import incident_notifier_handler as handler_module

_UTC = dt.UTC
_HEADLINE = "⚠️ 本番処理でエラーが発生しました。詳しい内容はシステムのログに残っています。"
_HANDLED_HEADLINE = "⚠️ 本番処理の一部で問題が発生しました。"
_OCCURRED_AT = dt.datetime(2026, 12, 10, 9, 8, tzinfo=_UTC)  # JST 18:08
_FIRST_SEEN_AT = dt.datetime(2026, 11, 4, 0, 0, tzinfo=_UTC)  # JST 11/4 09:00
_NOW = dt.datetime(2026, 12, 10, 9, 10, tzinfo=_UTC)


def _notice(**kwargs: Any) -> IncidentNotice:
    base: dict[str, Any] = {"job": IncidentJob.EVALUATION, "occurred_at": _OCCURRED_AT}
    base.update(kwargs)
    return IncidentNotice(**base)


# --- C1 1 行目 -----------------------------------------------------------------------------


def test_c1_unhandled_headline_does_not_imply_a_record() -> None:
    text = build_incident_message(_notice(occurrence_count=1))

    assert text.splitlines()[0] == _HEADLINE
    assert "記録しました" not in text
    assert "調査情報" not in text


def test_c1_handled_headline_is_unchanged() -> None:
    text = build_incident_message(
        _notice(failure_class=FailureClass.HANDLED_FAILURE, failure_count=3)
    )

    assert text.splitlines()[0] == _HANDLED_HEADLINE


# --- C2 Alarm 経路の回数の行 ----------------------------------------------------------------


def test_c2_the_example_decided_by_the_user_is_produced_exactly() -> None:
    """USER 決定の例: 評価の 22 回目の通知(初回 11/4)。「件数」の行は無い。"""
    text = build_incident_message(_notice(occurrence_count=22, first_seen_at=_FIRST_SEEN_AT))

    assert text == (
        f"{_HEADLINE}\n対象: 過去の推奨の評価\n発生時刻: 18:08\n同じエラーの通知: 22回目(初回 11/4)"
    )


def test_c2_without_first_seen_the_parentheses_are_omitted() -> None:
    text = build_incident_message(_notice(occurrence_count=1))

    assert text.endswith("\n発生時刻: 18:08\n同じエラーの通知: 1回目")
    assert "(" not in text and "初回" not in text


def test_c2_an_unhandled_count_is_not_shown_as_a_failure_count() -> None:
    """UNHANDLED では、件数を受け取っても「件数」として出さない(累計の回数の行だけ)。"""
    text = build_incident_message(
        _notice(failure_count=5, occurrence_count=2, first_seen_at=_FIRST_SEEN_AT)
    )

    assert "件数" not in text
    assert text.endswith("同じエラーの通知: 2回目(初回 11/4)")


def test_c2_without_occurrence_count_no_count_line_is_shown() -> None:
    text = build_incident_message(_notice())

    assert text == f"{_HEADLINE}\n対象: 過去の推奨の評価\n発生時刻: 18:08"


# --- C3 S-4・S-7 ---------------------------------------------------------------------------


def test_c3_consecutive_days_are_shown_without_a_duplicate_count() -> None:
    text = build_incident_message(
        _notice(
            job=IncidentJob.WATCHLIST_SCREENING,
            failure_count=4,
            consecutive_days=4,
            is_ongoing=True,
            occurrence_count=7,
            first_seen_at=_FIRST_SEEN_AT,
        )
    )

    assert text == (
        f"{_HEADLINE}\n対象: ウォッチリスト自動追加\n発生時刻: 18:08\n連続日数: 4日\n継続中: はい"
    )


# --- C4 HANDLED ----------------------------------------------------------------------------


def test_c4_handled_keeps_the_count_of_this_run_and_has_no_occurrence_line() -> None:
    text = build_incident_message(
        _notice(
            failure_class=FailureClass.HANDLED_FAILURE,
            failure_count=3,
            occurrence_count=9,
            first_seen_at=_FIRST_SEEN_AT,
        )
    )

    assert text == f"{_HANDLED_HEADLINE}\n対象: 過去の推奨の評価\n発生時刻: 18:08\n件数: 3件"


def test_c4_handled_without_a_count_has_no_count_line() -> None:
    text = build_incident_message(
        _notice(failure_class=FailureClass.HANDLED_FAILURE, occurrence_count=9)
    )

    assert "件数" not in text and "同じエラーの通知" not in text


# --- C5 初回の日付(JST の暦日) --------------------------------------------------------------


@pytest.mark.parametrize(
    ("first_seen_at", "expected"),
    [
        (dt.datetime(2026, 11, 3, 14, 59, tzinfo=_UTC), "11/3"),  # JST 11/3 23:59
        (dt.datetime(2026, 11, 3, 15, 0, tzinfo=_UTC), "11/4"),  # JST 11/4 00:00
        (dt.datetime(2026, 12, 31, 15, 0, tzinfo=_UTC), "1/1"),  # 年をまたぐ(JST 1/1)
        (dt.datetime(2026, 1, 8, 0, 0, tzinfo=_UTC), "1/8"),  # 月・日を 0 で埋めない
        (dt.datetime(2026, 10, 10, 0, 0, tzinfo=_UTC), "10/10"),
        (dt.datetime(2026, 11, 4, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=9))), "11/4"),
    ],
)
def test_c5_first_seen_is_shown_as_the_jst_month_and_day(
    first_seen_at: dt.datetime, expected: str
) -> None:
    text = build_incident_message(_notice(occurrence_count=3, first_seen_at=first_seen_at))

    assert text.endswith(f"同じエラーの通知: 3回目(初回 {expected})")


# --- C6 中継の渡し方 -----------------------------------------------------------------------


class _RecordingLineClient:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def push_message(self, text: str) -> None:
        self.sent.append(text)


def _alarm_message() -> dict[str, Any]:
    return {
        "AlarmName": "jstock-advisor-evaluation-errors",
        "NewStateValue": "ALARM",
        "NewStateReason": "Threshold Crossed",
        "StateChangeTime": "2026-12-10T09:08:00.000+0000",
        "Trigger": {
            "MetricName": "Errors",
            "Dimensions": [{"name": "FunctionName", "value": "jstock-advisor-evaluation"}],
        },
    }


def _internal_message(**overrides: Any) -> dict[str, Any]:
    message: dict[str, Any] = {
        "source": "watchlist_reconciler",
        "job_name": "watchlist-dispatcher",
        "failure_stage": "SCHEDULE",
        "failure_type": "MISSED_SCHEDULE",
        "reason_code": "WATCHLIST_MISSED_SCHEDULE",
        "occurred_at": "2026-12-10T09:08:00+00:00",
    }
    message.update(overrides)
    return message


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """中継の状態の記録と LINE を差し替え、組み立てに渡った IncidentNotice を記録する。"""
    captured: dict[str, Any] = {"state": None, "notices": []}
    line = _RecordingLineClient()
    captured["line"] = line

    def _get_state(fingerprint: str) -> dict[str, Any] | None:
        state: dict[str, Any] | None = captured["state"]
        return state

    original_build = build_incident_message

    def _capturing_build(notice: IncidentNotice) -> str:
        captured["notices"].append(notice)
        return original_build(notice)

    monkeypatch.setattr(tracker, "get_incident_state", _get_state)
    monkeypatch.setattr(tracker, "mark_sent", lambda *a, **k: None)
    monkeypatch.setattr(tracker, "release_claim", lambda *a, **k: None)
    monkeypatch.setattr(handler_module, "build_live_line_client_from_env", lambda: line)
    monkeypatch.setattr(handler_module, "build_incident_message", _capturing_build)
    return captured


def _send(signal: Any) -> None:
    error = handler_module._send_line(
        "fp", "token", tracker.IncidentClaimOutcome.CLAIMED_NEW, signal, _NOW
    )
    assert error is None


def test_c6_alarm_path_passes_the_occurrence_count_and_first_seen_separately(
    relay: dict[str, Any],
) -> None:
    relay["state"] = {"occurrence_count": 22, "first_seen_at": "2026-11-04T00:00:00+00:00"}

    _send(handler_module._normalize_alarm_message(_alarm_message(), _NOW))

    notice = relay["notices"][0]
    assert notice.failure_count is None  # 回数を件数へ入れない
    assert notice.occurrence_count == 22
    assert notice.first_seen_at == _FIRST_SEEN_AT
    assert relay["line"].sent[0].endswith("\n同じエラーの通知: 22回目(初回 11/4)")
    assert "件数" not in relay["line"].sent[0]


def test_c6_alarm_path_without_state_is_the_first_occurrence_without_a_date(
    relay: dict[str, Any],
) -> None:
    relay["state"] = None

    _send(handler_module._normalize_alarm_message(_alarm_message(), _NOW))

    assert relay["line"].sent[0].endswith("\n同じエラーの通知: 1回目")


def test_c6_consecutive_days_payload_shows_only_the_days(relay: dict[str, Any]) -> None:
    relay["state"] = {"occurrence_count": 4, "first_seen_at": "2026-12-07T00:00:00+00:00"}

    _send(
        handler_module._normalize_internal_message(
            _internal_message(failure_count=4, consecutive_days=4, is_ongoing=True), _NOW
        )
    )

    notice = relay["notices"][0]
    assert notice.failure_count == 4  # payload の値はそのまま渡す(本文に出すかは組み立てが決める)
    sent = relay["line"].sent[0]
    assert sent.endswith("\n連続日数: 4日\n継続中: はい")
    assert "件数" not in sent and "同じエラーの通知" not in sent


def test_c6_handled_payload_keeps_its_count(relay: dict[str, Any]) -> None:
    relay["state"] = {"occurrence_count": 5, "first_seen_at": "2026-12-01T00:00:00+00:00"}
    message = _internal_message(
        job_name="buy-candidates",
        failure_stage="CANDIDATE_ANALYSIS",
        failure_type="UNHANDLED_EXCEPTION",
        reason_code="BUY_CANDIDATES_ANALYSIS_FAILED",
        failure_count=2,
        failure_class="HANDLED_FAILURE",
    )

    _send(handler_module._normalize_internal_message(message, _NOW))

    sent = relay["line"].sent[0]
    assert sent.startswith(_HANDLED_HEADLINE + "\n")
    assert sent.endswith("\n件数: 2件")
    assert "同じエラーの通知" not in sent


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (None, None),
        ({}, None),
        ({"first_seen_at": None}, None),
        ({"first_seen_at": 20261104}, None),
        ({"first_seen_at": "not-a-date"}, None),
        ({"first_seen_at": "2026-11-04T00:00:00"}, None),  # timezone の無い値は使わない
        ({"first_seen_at": "2026-11-04T00:00:00+00:00"}, _FIRST_SEEN_AT),
    ],
)
def test_c6_first_seen_is_read_from_the_state_or_none(
    state: dict[str, Any] | None, expected: dt.datetime | None
) -> None:
    assert handler_module._first_seen_at(state) == expected


def test_the_month_day_helper_is_the_only_new_date_format() -> None:
    """本文の日付は、組み立ての 1 か所(`_month_day_jst`)だけで作る。"""
    assert incident_message._month_day_jst(_FIRST_SEEN_AT) == "11/4"
