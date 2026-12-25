"""#60: 対象の Dimension を持たない Alarm の通知の「対象」を、Alarm の名前から決める。

#59 の T2 で、対象の Dimension(関数名・キュー名)を持たない Alarm が 3 本あり、通知の「対象」が
『その他の処理』になることを固定した。#60 では、本文を組み立てる時に Alarm の名前の対応表を引く
(案 1。MANAGER の設計確認)。名前は USER が決めた(3 本とも新しい名前)。

  N1 3 本の Alarm の通知(LINE の本文・起票の題と本文)の「対象」が、USER の決めた名前になる
  N2 fingerprint は変わらない(signal の job_name は "unknown" のまま。修正の前の値を literal で固定)
  N3 template の、対象の Dimension を持たず topic へつながる Alarm の名前が、全部対応表にある
  N4 Dimension で引けた job が、Alarm の名前の対応表より先に使われる(#59 の T2 の結果は変わらない)
  N5 Internal payload(Alarm 由来でない signal)の経路は、Alarm の名前の対応表を引かない
  N6 対応表に無い Alarm の名前と、文字列でない値は『その他の処理』
  O1-T template の全 Alarm = topic へつながる集合 + 明示の除外(Ref 以外の形で topic を指すと落ちる)

文面の型・template・fingerprint の入力・signal の型・正規化は変えない。
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import types
from typing import Any

import pytest

from jstock_advisor.domain.notification import incident_message
from jstock_advisor.domain.notification.incident_fingerprint import compute_fingerprint
from jstock_advisor.domain.notification.incident_github_issue_message import (
    build_incident_issue_body,
    build_incident_issue_title,
)
from jstock_advisor.domain.notification.incident_message import (
    IncidentJob,
    resolve_alarm_incident_job,
    resolve_incident_job,
)
from jstock_advisor.lambda_handlers import incident_notifier_handler as handler_module
from tests.unit import test_issue_59_alarm_target_job as t59

# test_issue_503_incident_notifier_handler.py の moto の table(autouse)を、そのまま使う。
from tests.unit.test_issue_503_incident_notifier_handler import (  # noqa: F401
    _RecordingLineClient,
    incident_state_table,
)

_PREFIX = incident_message._STACK_PREFIX
_AT = dt.datetime(2026, 12, 25, 0, 3, tzinfo=dt.UTC)  # 09:03 JST

#: USER の判断(#60 issuecomment-8058171937): 3 本とも新しい名前。(2)(3) は同じ名前。
_EXPECTED = {
    "EvaluationScheduleWriteFailureAlarm": "評価の予定の記録",
    "AllocationShadowKeyConfigIssueAlarm": "資金配分の試験計算",
    "AllocationShadowKeyAnomalyAlarm": "資金配分の試験計算",
}

#: 3 本の Alarm の名前(stack の前置を除く)と MetricName。template と突き合わせる(N3)。
_ALARMS = {
    "EvaluationScheduleWriteFailureAlarm": ("evaluation-schedule-write-failure", "WriteFailure"),
    "AllocationShadowKeyConfigIssueAlarm": ("allocation-shadow-key-config-issue", "KeyConfigIssue"),
    "AllocationShadowKeyAnomalyAlarm": ("allocation-shadow-key-anomaly", "KeyAnomaly"),
}

#: 修正の前(origin/main bcdc688e)に、同じ payload から計算した fingerprint。固定の literal。
_FINGERPRINT_BEFORE = {
    "EvaluationScheduleWriteFailureAlarm": (
        "06c0bdf7f184b78a5710e28cdbda830950d8fdaacc8cfd208b2659195f39d46e"
    ),
    "AllocationShadowKeyConfigIssueAlarm": (
        "8556b25fc80e2cfd5df5476f5f30e76021804b5e711b881b5e76b29d74a62495"
    ),
    "AllocationShadowKeyAnomalyAlarm": (
        "510a53e3d666e8c26e316e92c23c3000519d5e716bd72dec7354d335b07196ff"
    ),
}

#: topic へつながらない Alarm の明示の除外(O1-T)。通知の handler 自身の Errors の Alarm は、
#: 自己再帰を避けるため AlarmActions を持たない。
_ALARMS_NOT_CONNECTED_TO_THE_TOPIC = frozenset({"IncidentNotifierFunctionErrorsAlarm"})


def _payload(logical_id: str) -> dict[str, Any]:
    alarm_name, metric_name = _ALARMS[logical_id]
    return {
        "AlarmName": _PREFIX + alarm_name,
        "NewStateValue": "ALARM",
        "NewStateReason": (
            "Threshold Crossed: 1 datapoint [3.0] was greater than or equal to the threshold (1.0)."
        ),
        "StateChangeTime": "2026-12-25T00:03:00.000+0000",
        # Namespace は架空の値(fingerprint・名称の決め方のどちらにも使わない)。
        "Trigger": {"MetricName": metric_name, "Namespace": "Probe/Namespace", "Dimensions": []},
    }


def _alarm_name_of(resources: dict[str, Any], logical_id: str) -> str:
    """template の AlarmName(!Sub "${AWS::StackName}-…")から前置を除いた名前。fail-closed。"""
    name = resources[logical_id]["Properties"].get("AlarmName")
    assert isinstance(name, dict) and isinstance(name.get("Fn::Sub"), str), (logical_id, name)
    assert name["Fn::Sub"].startswith(t59._SUB_PREFIX), (logical_id, name)
    return name["Fn::Sub"].removeprefix(t59._SUB_PREFIX)


def _unnamed_alarms_without_target(resources: dict[str, Any]) -> dict[str, str]:
    """対象の Dimension を持たず topic へつながる Alarm のうち、名前で引けないもの。"""
    _, without_target = t59._alarm_targets(resources)
    names = {logical_id: _alarm_name_of(resources, logical_id) for logical_id in without_target}
    return {
        logical_id: name
        for logical_id, name in names.items()
        if resolve_alarm_incident_job("unknown", _PREFIX + name) is IncidentJob.OTHER
    }


def _classify_alarms(resources: dict[str, Any]) -> tuple[set[str], set[str]]:
    """全 Alarm を (topic へつながる, AlarmActions を持たない) に分ける。

    AlarmActions の要素が `!Ref IncidentNotificationTopic` と完全に一致しない形(`!GetAtt`・`!Sub`
    の ARN・文字列・別の topic)は、どちらにも数えず AssertionError にする(fail-closed)。
    """
    connected: set[str] = set()
    without_actions: set[str] = set()
    for logical_id, resource in resources.items():
        if resource.get("Type") != "AWS::CloudWatch::Alarm":
            continue
        actions = resource.get("Properties", {}).get("AlarmActions") or []
        if not actions:
            without_actions.add(logical_id)
            continue
        assert all(action == t59._TOPIC_REF for action in actions), (logical_id, actions)
        connected.add(logical_id)
    return connected, without_actions


# =================================================================================================
# N1
# =================================================================================================


@pytest.mark.parametrize("logical_id", sorted(_EXPECTED))
def test_n1_the_alarm_name_names_the_job(logical_id: str) -> None:
    alarm_name, _ = _ALARMS[logical_id]
    job = resolve_alarm_incident_job("unknown", _PREFIX + alarm_name)
    assert job.value == _EXPECTED[logical_id]

    signal = handler_module._normalize_alarm_message(_payload(logical_id), _AT)
    assert handler_module._resolve_notice_job(signal).value == _EXPECTED[logical_id]


def test_n1_the_new_names_are_the_two_new_members() -> None:
    assert IncidentJob.EVALUATION_SCHEDULE.value == "評価の予定の記録"
    assert IncidentJob.ALLOCATION_SHADOW.value == "資金配分の試験計算"


@pytest.mark.parametrize("logical_id", sorted(_EXPECTED))
def test_n1_the_line_and_github_notices_name_the_job(
    logical_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = _RecordingLineClient()
    monkeypatch.setattr(handler_module, "build_live_line_client_from_env", lambda: line)
    issues: list[Any] = []

    def _capture(notice: Any, *_args: Any, **_kwargs: Any) -> Any:
        issues.append(notice)
        return types.SimpleNamespace(auto_stop_notification_due=False)

    monkeypatch.setattr(
        handler_module.incident_github_issue_service, "process_incident_issue", _capture
    )
    event = {"Records": [{"Sns": {"Message": json.dumps(_payload(logical_id))}}]}

    assert handler_module.handler(event, None) == {"processed": 1}

    name = _EXPECTED[logical_id]
    assert len(line.sent) == 1
    assert f"\n対象: {name}\n" in line.sent[0]
    assert len(issues) == 1
    title = build_incident_issue_title(issues[0])
    body = build_incident_issue_body(issues[0])
    assert f"{name}で異常を検知しました" in title
    assert f"対象: {name}" in body
    alarm_name, _ = _ALARMS[logical_id]
    for rendered in (line.sent[0], title, body):
        assert "その他の処理" not in rendered
        assert alarm_name not in rendered


# =================================================================================================
# N2
# =================================================================================================


@pytest.mark.parametrize("logical_id", sorted(_EXPECTED))
def test_n2_the_fingerprint_is_unchanged(logical_id: str) -> None:
    signal = handler_module._normalize_alarm_message(_payload(logical_id), _AT)
    assert signal.job_name == "unknown"
    fingerprint_input = handler_module._build_fingerprint_input(signal)
    assert fingerprint_input.job_name == "unknown"
    assert compute_fingerprint(fingerprint_input) == _FINGERPRINT_BEFORE[logical_id]


# =================================================================================================
# N3
# =================================================================================================


def test_n3_every_alarm_without_a_target_is_named_by_its_alarm_name() -> None:
    resources = t59._load_resources()
    _, without_target = t59._alarm_targets(resources)

    assert without_target == set(_EXPECTED)
    assert {lid: _alarm_name_of(resources, lid) for lid in without_target} == {
        lid: alarm_name for lid, (alarm_name, _) in _ALARMS.items()
    }
    assert _unnamed_alarms_without_target(resources) == {}


def test_n3_the_alarm_name_table_has_only_the_alarms_in_the_template() -> None:
    assert set(incident_message._ALARM_NAME_TO_JOB) == {name for name, _ in _ALARMS.values()}


def test_n3_the_check_catches_a_new_alarm_without_a_target_or_a_name() -> None:
    resources = copy.deepcopy(t59._load_resources())
    resources["ProbeCustomMetricAlarm"] = {
        "Type": "AWS::CloudWatch::Alarm",
        "Properties": {
            "AlarmName": {"Fn::Sub": t59._SUB_PREFIX + "probe-custom-metric"},
            "AlarmActions": [dict(t59._TOPIC_REF)],
            "MetricName": "Probe",
        },
    }
    assert _unnamed_alarms_without_target(resources) == {
        "ProbeCustomMetricAlarm": "probe-custom-metric"
    }


def test_n3_an_alarm_name_that_cannot_be_read_fails_closed() -> None:
    resources = copy.deepcopy(t59._load_resources())
    resources["EvaluationScheduleWriteFailureAlarm"]["Properties"]["AlarmName"] = "plain-name"
    with pytest.raises(AssertionError):
        _unnamed_alarms_without_target(resources)


# =================================================================================================
# N4
# =================================================================================================


def test_n4_the_target_wins_over_the_alarm_name() -> None:
    mapped_alarm_name = _PREFIX + "allocation-shadow-key-anomaly"
    assert (
        resolve_alarm_incident_job(_PREFIX + "evaluation", mapped_alarm_name)
        is IncidentJob.EVALUATION
    )
    assert (
        resolve_alarm_incident_job(_PREFIX + "evaluation-queue", mapped_alarm_name)
        is IncidentJob.EVALUATION
    )


def test_n4_every_alarm_with_a_target_keeps_its_job() -> None:
    resources = t59._load_resources()
    with_target, _ = t59._alarm_targets(resources)
    assert len(with_target) >= 23
    for logical_id, target in with_target.items():
        alarm_name = _PREFIX + _alarm_name_of(resources, logical_id)
        before = resolve_incident_job(_PREFIX + target)
        assert before is not IncidentJob.OTHER, logical_id
        assert resolve_alarm_incident_job(_PREFIX + target, alarm_name) is before, logical_id


# =================================================================================================
# N5
# =================================================================================================


def test_n5_an_internal_payload_does_not_use_the_alarm_name_table() -> None:
    signal = handler_module._normalize_internal_message(
        {
            "source": "watchlist_batch_reconciler",
            "job_name": "no-such-job",
            "failure_stage": "reconcile",
            "failure_type": "Probe",
            "reason_code": _PREFIX + "evaluation-schedule-write-failure",
        },
        _AT,
    )
    assert signal.error_message == _PREFIX + "evaluation-schedule-write-failure"
    assert handler_module._resolve_notice_job(signal) is IncidentJob.OTHER


def test_n5_an_internal_payload_still_resolves_by_its_job_name() -> None:
    signal = handler_module._normalize_internal_message(
        {
            "source": "watchlist_batch_reconciler",
            "job_name": "watchlist-batch-reconciler",
            "failure_stage": "reconcile",
            "failure_type": "Probe",
            "reason_code": "probe_reason",
        },
        _AT,
    )
    assert handler_module._resolve_notice_job(signal) is IncidentJob.WATCHLIST_SCREENING


# =================================================================================================
# N6
# =================================================================================================


@pytest.mark.parametrize(
    "alarm_name",
    [
        "jstock-evaluation-schedule-write-failure",  # 前置が違う(最初の `-` までを落とさない)
        "x" + _PREFIX + "evaluation-schedule-write-failure",
        _PREFIX + "evaluation-schedule-write-failure-x",  # 末尾が違う
        _PREFIX + "evaluation-schedule-write-failur",
        _PREFIX + "Evaluation-Schedule-Write-Failure",  # 大小文字が違う
        _PREFIX + "allocation-shadow-key",
        "",
        "unknown",
        None,
        123,
        b"evaluation-schedule-write-failure",
    ],
)
def test_n6_an_unknown_or_non_string_alarm_name_falls_back_to_other(alarm_name: object) -> None:
    assert resolve_alarm_incident_job("unknown", alarm_name) is IncidentJob.OTHER


def test_n6_the_name_without_the_prefix_is_still_read() -> None:
    """関数名と同じ読み方(前置は完全一致のときだけ除く。旧#1003 の T4 と同じ形)。"""
    assert (
        resolve_alarm_incident_job("unknown", "evaluation-schedule-write-failure")
        is IncidentJob.EVALUATION_SCHEDULE
    )


# =================================================================================================
# O1-T
# =================================================================================================


def test_o1_every_alarm_is_connected_to_the_topic_or_explicitly_excluded() -> None:
    resources = t59._load_resources()
    alarms = {k for k, v in resources.items() if v.get("Type") == "AWS::CloudWatch::Alarm"}
    connected, without_actions = _classify_alarms(resources)

    assert without_actions == _ALARMS_NOT_CONNECTED_TO_THE_TOPIC
    assert connected | without_actions == alarms
    with_target, without_target = t59._alarm_targets(resources)
    assert set(with_target) | without_target == connected  # #59 の T2 の集め方が全部を拾う


@pytest.mark.parametrize(
    "action",
    [
        {"Fn::GetAtt": "IncidentNotificationTopic.TopicArn"},
        {"Fn::Sub": "arn:aws:sns:${AWS::Region}:${AWS::AccountId}:probe-topic"},
        "arn:aws:sns:ap-northeast-1:000000000000:probe-topic",
        {"Fn::Ref": "ProbeOtherTopic"},
    ],
)
def test_o1_an_alarm_pointing_at_the_topic_another_way_fails_closed(action: object) -> None:
    resources = copy.deepcopy(t59._load_resources())
    resources["ProbeOtherFormAlarm"] = {
        "Type": "AWS::CloudWatch::Alarm",
        "Properties": {"AlarmActions": [action], "MetricName": "Probe"},
    }
    with pytest.raises(AssertionError):
        _classify_alarms(resources)


def test_o1_an_alarm_without_actions_is_not_silently_excluded() -> None:
    resources = copy.deepcopy(t59._load_resources())
    resources["ProbeSilentAlarm"] = {
        "Type": "AWS::CloudWatch::Alarm",
        "Properties": {"MetricName": "Probe"},
    }
    _, without_actions = _classify_alarms(resources)
    assert without_actions != _ALARMS_NOT_CONNECTED_TO_THE_TOPIC
