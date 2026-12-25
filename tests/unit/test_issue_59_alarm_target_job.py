"""#59: 異常の通知の topic へつながる全 Alarm の「対象」が、利用者向けの名称へ引かれる。

#53 で足した主の行列の最古のメッセージの Alarm(対象は QueueName の Dimension)は、キュー名が
`_QUEUE_NAME_TO_JOB` に無かったため『その他の処理』へ落ちていた。Alarm を足して対応表を忘れる
同じ形の漏れを、template から全 Alarm を集めて落とす。

  T1 主の行列の名前は『過去の推奨の評価』(IncidentJob.EVALUATION)へ引かれる
  T2 template の全 Alarm(AlarmActions が異常の通知の topic)の対象が OTHER 以外へ引かれる。
     対象の Dimension を持たない Alarm は、明示の一覧で固定する。#60 で、その 3 本は Alarm の
     名前から名称を決めるようにした(tests/unit/test_issue_60_alarm_name_job.py)
  T3 T2 の集め方の Dimension の順が handler と同じである
  T4 LINE の本文と起票の題・本文の「対象」が『過去の推奨の評価』になり、内部名が出ない

文面・handler・template は変えない(#59 は対応表に 1 行を足すだけ)。
"""

from __future__ import annotations

import copy
import datetime as dt
from pathlib import Path
from typing import Any

import pytest
import yaml

from jstock_advisor.domain.notification import incident_message
from jstock_advisor.domain.notification.incident_github_issue_message import (
    IncidentFailureStage,
    IncidentIssueNotice,
    build_incident_issue_body,
    build_incident_issue_title,
)
from jstock_advisor.domain.notification.incident_message import (
    IncidentJob,
    IncidentNotice,
    build_incident_message,
    resolve_incident_job,
)
from jstock_advisor.lambda_handlers import incident_notifier_handler as handler_module

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TEMPLATE_PATH = _REPO_ROOT / "infra" / "template.yaml"
_TOPIC_REF = {"Fn::Ref": "IncidentNotificationTopic"}
_SUB_PREFIX = "${AWS::StackName}-"
_AT = dt.datetime(2026, 12, 24, 0, 3, tzinfo=dt.UTC)  # 09:03 JST

# 対象の Dimension(FunctionName / QueueName)を持たない Alarm。handler は対象を "unknown" とする。
# #60 で、本文の「対象」は Alarm の名前の対応表から決めるようにした(fingerprint は変えない)。
# 知らない Alarm が Dimension 無しで増えたら、一覧の一致で落ちる。
_ALARMS_WITHOUT_TARGET_DIMENSION = frozenset(
    {
        "EvaluationScheduleWriteFailureAlarm",  # #52
        "AllocationShadowKeyConfigIssueAlarm",
        "AllocationShadowKeyAnomalyAlarm",
    }
)


def _load_resources() -> dict[str, Any]:
    class _Loader(yaml.SafeLoader):
        pass

    # test_infra_issue_349_dlq_alarms.py と同じ読み方(!Ref X -> {"Fn::Ref": "X"} 等)。
    _Loader.add_multi_constructor("!", lambda _l, suffix, node: {f"Fn::{suffix}": node.value})
    return yaml.load(_TEMPLATE_PATH.read_text(encoding="utf-8"), Loader=_Loader)["Resources"]


def _referenced_name(resources: dict[str, Any], value: object) -> str:
    """Dimension の Value(!Ref X / !GetAtt X.… / 文字列)から、stack の前置を除いた名前を返す。

    名前を取れない形は黙って飛ばさず、AssertionError にする(fail-closed)。
    """
    if isinstance(value, str):
        assert value.startswith(_SUB_PREFIX), value
        return value.removeprefix(_SUB_PREFIX)
    assert isinstance(value, dict) and len(value) == 1, value
    ((kind, ref),) = value.items()
    assert kind in ("Fn::Ref", "Fn::GetAtt"), value
    assert isinstance(ref, str), value
    logical_id = ref.split(".")[0]
    assert logical_id in resources, logical_id
    properties = resources[logical_id].get("Properties", {})
    name = properties.get("FunctionName") or properties.get("QueueName")
    assert isinstance(name, dict) and isinstance(name.get("Fn::Sub"), str), (logical_id, name)
    assert name["Fn::Sub"].startswith(_SUB_PREFIX), (logical_id, name)
    return name["Fn::Sub"].removeprefix(_SUB_PREFIX)


def _alarm_targets(resources: dict[str, Any]) -> tuple[dict[str, str], set[str]]:
    """異常の通知の topic へつながる全 Alarm を、(対象の名前のある Alarm → 名前, 対象の無い Alarm)
    に分ける。対象は handler と同じ順(`_ALARM_TARGET_DIMENSION_NAMES`)で最初の 1 つを取る。"""
    with_target: dict[str, str] = {}
    without_target: set[str] = set()
    for logical_id, resource in resources.items():
        if resource.get("Type") != "AWS::CloudWatch::Alarm":
            continue
        properties = resource.get("Properties", {})
        if _TOPIC_REF not in (properties.get("AlarmActions") or []):
            continue
        dimensions = properties.get("Dimensions") or []
        value = None
        for wanted in handler_module._ALARM_TARGET_DIMENSION_NAMES:
            value = next((d["Value"] for d in dimensions if d.get("Name") == wanted), None)
            if value is not None:
                break
        if value is None:
            without_target.add(logical_id)
        else:
            with_target[logical_id] = _referenced_name(resources, value)
    return with_target, without_target


def _unresolved(with_target: dict[str, str]) -> dict[str, str]:
    return {
        logical_id: name
        for logical_id, name in with_target.items()
        if resolve_incident_job(incident_message._STACK_PREFIX + name) is IncidentJob.OTHER
    }


# =================================================================================================
# T1
# =================================================================================================


def test_t1_the_oldest_message_alarm_names_the_evaluation_job() -> None:
    full = incident_message._STACK_PREFIX + "evaluation-queue"
    assert resolve_incident_job(full) is IncidentJob.EVALUATION
    assert resolve_incident_job("evaluation-queue") is IncidentJob.EVALUATION
    assert IncidentJob.EVALUATION.value == "過去の推奨の評価"


# =================================================================================================
# T2
# =================================================================================================


def test_t2_every_alarm_target_in_the_template_resolves_to_a_named_job() -> None:
    with_target, without_target = _alarm_targets(_load_resources())

    # 集め損ね(読み方の退行で 0 件になる等)を落とす下限。d3b7f226 では 23 本。
    assert len(with_target) >= 23
    assert "EvaluationQueueOldestMessageAlarm" in with_target
    assert with_target["EvaluationQueueOldestMessageAlarm"] == "evaluation-queue"
    assert _unresolved(with_target) == {}


def test_t2_alarms_without_a_target_dimension_are_exactly_the_known_ones() -> None:
    _, without_target = _alarm_targets(_load_resources())
    assert without_target == _ALARMS_WITHOUT_TARGET_DIMENSION


def test_t2_alarms_without_a_target_dimension_are_named_by_the_alarm_name() -> None:
    """#60: 対象は "unknown" のまま(fingerprint の入力)で、名称は Alarm の名前から決まる。"""
    target = handler_module._extract_alarm_target({"Trigger": {"Dimensions": []}})
    assert target == "unknown"
    assert resolve_incident_job(target) is IncidentJob.OTHER
    resources = _load_resources()
    for logical_id in _ALARMS_WITHOUT_TARGET_DIMENSION:
        alarm_name = resources[logical_id]["Properties"]["AlarmName"]["Fn::Sub"]
        name = incident_message._STACK_PREFIX + alarm_name.removeprefix(_SUB_PREFIX)
        job = incident_message.resolve_alarm_incident_job(target, name)
        assert job not in (IncidentJob.OTHER, IncidentJob.EVALUATION), logical_id


def test_t2_the_check_catches_an_alarm_pointed_at_an_unmapped_function() -> None:
    """集め方の自己検査: 既存の Alarm の対象を、対応表に無い関数へ向けると検知する。"""
    resources = copy.deepcopy(_load_resources())
    resources["UnmappedProbeFunction"] = {
        "Type": "AWS::Serverless::Function",
        "Properties": {"FunctionName": {"Fn::Sub": _SUB_PREFIX + "unmapped-probe"}},
    }
    alarm = resources["EvaluationWorkerFunctionErrorsAlarm"]["Properties"]
    alarm["Dimensions"] = [{"Name": "FunctionName", "Value": {"Fn::Ref": "UnmappedProbeFunction"}}]

    with_target, _ = _alarm_targets(resources)
    assert _unresolved(with_target) == {"EvaluationWorkerFunctionErrorsAlarm": "unmapped-probe"}


def test_t2_the_check_catches_a_new_alarm_without_a_target_dimension() -> None:
    resources = copy.deepcopy(_load_resources())
    resources["ProbeCustomMetricAlarm"] = {
        "Type": "AWS::CloudWatch::Alarm",
        "Properties": {"AlarmActions": [dict(_TOPIC_REF)], "MetricName": "Probe"},
    }
    _, without_target = _alarm_targets(resources)
    assert without_target != _ALARMS_WITHOUT_TARGET_DIMENSION


def test_t2_a_target_whose_name_cannot_be_read_fails_closed() -> None:
    resources = copy.deepcopy(_load_resources())
    alarm = resources["EvaluationQueueOldestMessageAlarm"]["Properties"]
    alarm["Dimensions"] = [{"Name": "QueueName", "Value": {"Fn::Ref": "NoSuchResource"}}]
    with pytest.raises(AssertionError):
        _alarm_targets(resources)


# =================================================================================================
# T3
# =================================================================================================


def test_t3_the_target_extraction_matches_the_handler_order() -> None:
    assert handler_module._ALARM_TARGET_DIMENSION_NAMES == ("FunctionName", "QueueName")


# =================================================================================================
# T4
# =================================================================================================


def _oldest_message_alarm_payload() -> dict[str, Any]:
    return {
        "AlarmName": incident_message._STACK_PREFIX + "evaluation-queue-oldest-message",
        "NewStateValue": "ALARM",
        "NewStateReason": "Threshold Crossed: 1 datapoint [10900.0] was greater than (10800.0).",
        "StateChangeTime": "2026-12-24T00:03:00.000+0000",
        "Trigger": {
            "MetricName": "ApproximateAgeOfOldestMessage",
            "Namespace": "AWS/SQS",
            "Dimensions": [
                {"name": "QueueName", "value": incident_message._STACK_PREFIX + "evaluation-queue"}
            ],
        },
    }


def test_t4_the_line_and_github_notices_name_the_evaluation_job() -> None:
    signal = handler_module._normalize_alarm_message(_oldest_message_alarm_payload(), _AT)
    job = resolve_incident_job(signal.job_name)
    assert job is IncidentJob.EVALUATION

    text = build_incident_message(IncidentNotice(job=job, occurred_at=signal.occurred_at))
    assert "対象: 過去の推奨の評価\n" in text

    notice = IncidentIssueNotice(
        job=job,
        occurred_at=signal.occurred_at,
        fingerprint="a" * 64,
        occurrence_count=1,
        failure_stage=IncidentFailureStage.CLOUDWATCH_ALARM,
    )
    title = build_incident_issue_title(notice)
    body = build_incident_issue_body(notice)
    assert "過去の推奨の評価で異常を検知しました" in title
    assert "対象: 過去の推奨の評価" in body

    for rendered in (text, title, body):
        assert "その他の処理" not in rendered
        assert "evaluation-queue" not in rendered
