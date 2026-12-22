"""AI の CLI 実行の安全装置の契約テスト(Issue #8)。

装置が働くとき(目印のある AI で、許可の目印が無い)、許可した読取以外の AWS の呼出と、LINE の送信が、
送る前に拒否されること。人間・許可の目印がある AI・Lambda では何も変わらないこと。各入口のテストは、
同じ操作を人間として実行すると実際に書く・送ることも確かめる(拒否が空振りでないことの対照)。

時間意味論: 時計・営業日・timezone を扱わない(TIME_SEMANTICS_IMPACT = NO)。
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
import typer
from botocore.client import BaseClient
from botocore.session import Session
from typer.main import get_command
from typer.testing import CliRunner

from jstock_advisor.cli import (
    ai_execution,
    analyze,
    holding_decision,
    migrate,
    production_write_guard,
    watchlist_screening,
)
from jstock_advisor.cli.ai_execution import ExecutionKind
from jstock_advisor.cli.main import app
from jstock_advisor.domain.entities.watchlist import WatchlistItem
from jstock_advisor.infrastructure.collection_store import build_collection_store
from jstock_advisor.infrastructure.line import client as line_client
from jstock_advisor.migrations.target import target_backend
from jstock_advisor.services.incident_envelope_publisher import publish_incident_envelope
from jstock_advisor.services.watchlist_batch_finalizer import boto3 as finalizer_boto3
from tests.unit.test_issue_833_weekly_aggregate_cli_backend import Aws, _args
from tests.unit.test_issue_833_weekly_aggregate_cli_backend import aws as aws  # fixture

_RUNNER = CliRunner()
_REGION = "ap-northeast-1"
_SRC = Path(__file__).resolve().parents[2] / "src" / "jstock_advisor"
_ENV = "AWS_LAMBDA_FUNCTION_NAME"
_READS = {
    ("dynamodb", "GetItem"),
    ("dynamodb", "BatchGetItem"),
    ("dynamodb", "Query"),
    ("dynamodb", "Scan"),
    ("dynamodb", "DescribeTable"),
    ("s3", "GetObject"),
}
_CREDENTIALS = {
    ("sts", "AssumeRole"),
    ("sts", "AssumeRoleWithWebIdentity"),
    ("sso", "GetRoleCredentials"),
    ("sso-oidc", "CreateToken"),
}
#: botocore 1.43.55 の全操作。増減したら、許可する操作への影響を確かめて更新する。
_DYNAMODB_OPERATIONS = """
BatchExecuteStatement BatchGetItem BatchWriteItem CreateBackup CreateGlobalTable CreateTable
DeleteBackup DeleteItem DeleteResourcePolicy DeleteTable DescribeBackup DescribeContinuousBackups
DescribeContributorInsights DescribeEndpoints DescribeExport DescribeGlobalTable
DescribeGlobalTableSettings DescribeImport DescribeKinesisStreamingDestination DescribeLimits
DescribeTable DescribeTableReplicaAutoScaling DescribeTimeToLive
DisableKinesisStreamingDestination EnableKinesisStreamingDestination ExecuteStatement
ExecuteTransaction ExportTableToPointInTime GetItem GetResourcePolicy ImportTable ListBackups
ListContributorInsights ListExports ListGlobalTables ListImports ListTables ListTagsOfResource
PutItem PutResourcePolicy Query RestoreTableFromBackup RestoreTableToPointInTime Scan TagResource
TransactGetItems TransactWriteItems UntagResource UpdateContinuousBackups
UpdateContributorInsights UpdateGlobalTable UpdateGlobalTableSettings UpdateItem
UpdateKinesisStreamingDestination UpdateTable UpdateTableReplicaAutoScaling UpdateTimeToLive
"""
_S3_OPERATIONS = """
AbortMultipartUpload CompleteMultipartUpload CopyObject CreateBucket
CreateBucketMetadataConfiguration CreateBucketMetadataTableConfiguration CreateMultipartUpload
CreateSession DeleteBucket DeleteBucketAnalyticsConfiguration DeleteBucketCors
DeleteBucketEncryption DeleteBucketIntelligentTieringConfiguration
DeleteBucketInventoryConfiguration DeleteBucketLifecycle DeleteBucketMetadataConfiguration
DeleteBucketMetadataTableConfiguration DeleteBucketMetricsConfiguration
DeleteBucketOwnershipControls DeleteBucketPolicy DeleteBucketReplication DeleteBucketTagging
DeleteBucketWebsite DeleteObject DeleteObjectAnnotation DeleteObjectTagging DeleteObjects
DeletePublicAccessBlock GetBucketAbac GetBucketAccelerateConfiguration GetBucketAcl
GetBucketAnalyticsConfiguration GetBucketCors GetBucketEncryption
GetBucketIntelligentTieringConfiguration GetBucketInventoryConfiguration GetBucketLifecycle
GetBucketLifecycleConfiguration GetBucketLocation GetBucketLogging GetBucketMetadataConfiguration
GetBucketMetadataTableConfiguration GetBucketMetricsConfiguration GetBucketNotification
GetBucketNotificationConfiguration GetBucketOwnershipControls GetBucketPolicy GetBucketPolicyStatus
GetBucketReplication GetBucketRequestPayment GetBucketTagging GetBucketVersioning GetBucketWebsite
GetObject GetObjectAcl GetObjectAnnotation GetObjectAttributes GetObjectLegalHold
GetObjectLockConfiguration GetObjectRetention GetObjectTagging GetObjectTorrent
GetPublicAccessBlock HeadBucket HeadObject ListBucketAnalyticsConfigurations
ListBucketIntelligentTieringConfigurations ListBucketInventoryConfigurations
ListBucketMetricsConfigurations ListBuckets ListDirectoryBuckets ListMultipartUploads
ListObjectAnnotations ListObjectVersions ListObjects ListObjectsV2 ListParts PutBucketAbac
PutBucketAccelerateConfiguration PutBucketAcl PutBucketAnalyticsConfiguration PutBucketCors
PutBucketEncryption PutBucketIntelligentTieringConfiguration PutBucketInventoryConfiguration
PutBucketLifecycle PutBucketLifecycleConfiguration PutBucketLogging PutBucketMetricsConfiguration
PutBucketNotification PutBucketNotificationConfiguration PutBucketOwnershipControls PutBucketPolicy
PutBucketReplication PutBucketRequestPayment PutBucketTagging PutBucketVersioning PutBucketWebsite
PutObject PutObjectAcl PutObjectAnnotation PutObjectLegalHold PutObjectLockConfiguration
PutObjectRetention PutObjectTagging PutPublicAccessBlock RenameObject RestoreObject
SelectObjectContent UpdateBucketMetadataAnnotationTableConfiguration
UpdateBucketMetadataInventoryTableConfiguration UpdateBucketMetadataJournalTableConfiguration
UpdateObjectEncryption UploadPart UploadPartCopy WriteGetObjectResponse
"""


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (_ENV, "LINE_CHANNEL_ACCESS_TOKEN", "LINE_USER_ID", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", _REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)


@pytest.fixture
def as_kind(monkeypatch: pytest.MonkeyPatch) -> Callable[[ExecutionKind], None]:
    def apply(kind: ExecutionKind) -> None:
        monkeypatch.setattr(ai_execution, "EXECUTION_KIND", kind)

    return apply


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """許可の判定を通って、実際に送られようとした AWS の操作(moto の中へ届いたもの)。"""
    operations: list[str] = []
    original = BaseClient._make_request  # type: ignore[attr-defined]

    def record(self: Any, operation_model: Any, *args: Any, **kwargs: Any) -> Any:
        operations.append(operation_model.name)
        return original(self, operation_model, *args, **kwargs)

    monkeypatch.setattr(BaseClient, "_make_request", record)
    return operations


def _create_table(client: Any, name: str, *keys: str) -> None:
    client.create_table(
        TableName=f"jstock-{name}",
        KeySchema=[
            {"AttributeName": key, "KeyType": kind}
            for key, kind in zip(keys, ("HASH", "RANGE"), strict=False)
        ],
        AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in keys],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def cloud(_environment: None, sent: list[str]) -> Iterator[Any]:
    from moto import mock_aws

    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        _create_table(client, "batch_runs", "batch_id")
        _create_table(client, "watchlist_candidate_progress", "batch_id", "stock_code")
        _create_table(client, "watchlist", "stock_code")
        _create_table(client, "trading_pause_config", "config_id")
        _create_table(client, "holding_decision_runtime_config", "config_id")
        yield client


def _dump(client: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for table in client.list_tables()["TableNames"]:
        items = client.scan(TableName=table)["Items"]
        out[table] = sorted(json.dumps(item, sort_keys=True, default=str) for item in items)
    return out


def _run(args: list[str]) -> Any:
    return _RUNNER.invoke(app, args)


def _assert_rejected(result: Any) -> None:
    assert result.exit_code == 5, (result.exit_code, result.output, result.exception)
    assert result.stderr.count(production_write_guard.REJECTION_MESSAGE) == 1


_ALLOWED_NAMES = {operation for _, operation in _READS}


def _assert_rejected_then_written_by_a_human(
    args: list[str],
    client: Any,
    sent: list[str],
    as_kind: Callable[[ExecutionKind], None],
    *,
    written: set[str],
) -> None:
    before = _dump(client)
    sent.clear()
    as_kind(ExecutionKind.RESTRICTED_AI)
    _assert_rejected(_run(args))
    assert set(sent) <= _ALLOWED_NAMES, sent
    as_kind(ExecutionKind.HUMAN)
    assert _dump(client) == before
    sent.clear()
    _run(args)
    assert written & set(sent), sent


# --- 基準 1(a) 環境変数あり ---------------------------------------------------------------


def test_a_dynamodb_write(
    cloud: Any,
    sent: list[str],
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV, "f")
    _assert_rejected_then_written_by_a_human(
        ["watchlist", "add", "1234"], cloud, sent, as_kind, written={"PutItem", "UpdateItem"}
    )


@pytest.mark.parametrize("kind", ["s3", "sns", "lambda"])
def test_a_other_services(
    cloud: Any,
    sent: list[str],
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """S3 の保存・SNS の送信・Lambda の起動(どれも失敗を `except Exception` で握る形にする)。"""
    monkeypatch.setenv(_ENV, "f")
    monkeypatch.setenv("INCIDENT_NOTIFICATION_TOPIC_ARN", "topic")

    def act(*_a: Any, **_k: Any) -> Any:
        try:
            if kind == "s3":
                boto3.client("s3").put_object(Bucket="b", Key="k", Body=b"x")
            elif kind == "sns":
                publish_incident_envelope({})
            else:
                finalizer_boto3.client("lambda").invoke(FunctionName="x", Payload=b"{}")
        except Exception:  # noqa: BLE001, S110
            pass

    monkeypatch.setattr(holding_decision, "InvestmentThesisService", act)
    args = ["holding-decision", "show-thesis", "1234"]
    name = {"s3": "PutObject", "sns": "Publish", "lambda": "Invoke"}[kind]
    as_kind(ExecutionKind.RESTRICTED_AI)
    _assert_rejected(_run(args))
    assert name not in sent
    as_kind(ExecutionKind.HUMAN)
    _run(args)
    assert name in sent


# --- 基準 1(b) 環境変数が無くても書く経路 -------------------------------------------------


@pytest.mark.parametrize("command", ["abort", "retry-finalize", "retry-notification"])
@pytest.mark.parametrize("env", [None, "f"])
def test_b_batch_commands(
    cloud: Any,
    sent: list[str],
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    env: str | None,
) -> None:
    if env:
        monkeypatch.setenv(_ENV, env)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "t")
    monkeypatch.setenv("LINE_USER_ID", "u")
    monkeypatch.setattr(watchlist_screening, "build_real_provider_bundle", lambda *a: None)
    monkeypatch.setattr(watchlist_screening, "build_cached_provider_bundle", lambda *a: None)
    status = {
        "abort": "RUNNING",
        "retry-finalize": "FINALIZE_FAILED",
        "retry-notification": "NOTIFICATION_FAILED",
    }[command]
    cloud.put_item(
        TableName="jstock-batch_runs",
        Item={
            "batch_id": {"S": "b1"},
            "status": {"S": status},
            "job_type": {"S": "NEW_CANDIDATE_SCREENING"},
        },
    )
    args = ["watchlist-screening", command, "b1", "--execute"]
    if command == "abort":
        args += ["--reason", "test"]
    _assert_rejected_then_written_by_a_human(args, cloud, sent, as_kind, written={"UpdateItem"})


def test_b_retry_stock(
    cloud: Any, sent: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    cloud.put_item(
        TableName="jstock-watchlist_candidate_progress",
        Item={
            "batch_id": {"S": "b1"},
            "stock_code": {"S": "1234"},
            "status": {"S": "PENDING"},
            "attempt_count": {"N": "0"},
        },
    )
    args = ["watchlist-screening", "retry-stock", "b1", "1234", "--execute"]
    _assert_rejected_then_written_by_a_human(args, cloud, sent, as_kind, written={"UpdateItem"})


def test_b_reads_still_work(
    cloud: Any, sent: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    cloud.put_item(
        TableName="jstock-batch_runs", Item={"batch_id": {"S": "b1"}, "status": {"S": "RUNNING"}}
    )
    as_kind(ExecutionKind.RESTRICTED_AI)
    result = _run(["watchlist-screening", "batch-status", "b1"])
    assert result.exit_code == 0 and "RUNNING" in result.stdout
    assert _run(["watchlist-screening", "list-incomplete", "b1"]).exit_code == 0
    assert {"GetItem", "Query"} <= set(sent)


# --- 基準 1(c) 明示の指定 -----------------------------------------------------------------


def test_c_trading_pause_target_aws(
    cloud: Any, sent: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    common = ["--changed-by", "owner-a", "--reason", "t", "--target", "aws"]
    init = ["trading-pause", "init", *common]
    _assert_rejected_then_written_by_a_human(init, cloud, sent, as_kind, written={"PutItem"})
    change = ["trading-pause", "set", "--buy-sell", *common]
    _assert_rejected_then_written_by_a_human(
        change, cloud, sent, as_kind, written={"PutItem", "UpdateItem"}
    )


def test_c_holding_decision_target_aws(
    cloud: Any, sent: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    common = ["--changed-by", "owner-a", "--reason", "t", "--target", "aws"]
    init = ["holding-decision", "init-runtime-config", "--changed-by", "a", "--target", "aws"]
    _assert_rejected_then_written_by_a_human(init, cloud, sent, as_kind, written={"PutItem"})
    switch = ["holding-decision", "kill-switch", "on", *common]
    _assert_rejected_then_written_by_a_human(
        switch, cloud, sent, as_kind, written={"PutItem", "UpdateItem"}
    )


def test_c_target_local_with_the_variable_is_also_rejected(
    cloud: Any,
    sent: list[str],
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV, "f")
    args = ["trading-pause", "init", "--changed-by", "a", "--reason", "t", "--target", "local"]
    _assert_rejected_then_written_by_a_human(args, cloud, sent, as_kind, written={"PutItem"})


def test_c_migrate_target_aws(
    cloud: Any,
    sent: list[str],
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """移行の本体の代わりに、本体と同じ切替(target_backend)と保存先の選択で 1 件書く。"""

    def write(target: Any, **_k: Any) -> Any:
        with target_backend(target):
            store = build_collection_store(WatchlistItem, "watchlist.json", "stock_code", None)
            store.delete("1234")
        return SimpleNamespace(render_text=lambda: "done")

    monkeypatch.setattr(migrate, "run_migration", write)
    args = ["migrate", "holdings-owner", "run", "--target", "aws", "--no-dry-run"]
    _assert_rejected_then_written_by_a_human(args, cloud, sent, as_kind, written={"DeleteItem"})


def test_c_weekly_aggregate_backend_dynamodb(
    aws: Aws, sent: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    as_kind(ExecutionKind.RESTRICTED_AI)
    assert _run(_args("backfill")).exit_code == 0  # dry-run の読取は通る
    as_kind(ExecutionKind.HUMAN)
    _assert_rejected_then_written_by_a_human(
        _args("backfill", "--execute"),
        aws.client,
        sent,
        as_kind,
        written={"PutItem", "UpdateItem", "BatchWriteItem", "TransactWriteItems"},
    )


def test_batch_writer_and_paginator_pass_the_boundary(
    cloud: Any, sent: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    sent.clear()
    with (
        production_write_guard._installed(),
        pytest.raises(production_write_guard.AiProductionWriteRejected),
        boto3.resource("dynamodb").Table("jstock-watchlist").batch_writer() as batch,
    ):
        batch.put_item(Item={"stock_code": "1234"})
    with production_write_guard._installed():
        list(cloud.get_paginator("scan").paginate(TableName="jstock-watchlist"))
        with pytest.raises(production_write_guard.AiProductionWriteRejected):
            list(cloud.get_paginator("list_tables").paginate())
    assert sent == ["Scan"]


def test_local_only_commands_are_unchanged(
    sent: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    as_kind(ExecutionKind.RESTRICTED_AI)
    assert _run(["watchlist", "add", "1234"]).exit_code == 0
    result = _run(["watchlist", "list"])
    assert result.exit_code == 0 and "1234" in result.stdout
    assert sent == []


# --- 基準 2 LINE --------------------------------------------------------------------------


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """LINE の資格情報(偽の値)を設定し、HTTP の送信を記録する。"""
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "secret-token")
    monkeypatch.setenv("LINE_USER_ID", "user-id")
    urls: list[str] = []

    class Response:
        status = 200

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake(request: Any, *args: Any, **kwargs: Any) -> Response:
        urls.append(request.full_url)
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return urls


def _assert_line_rejected_then_sent(
    args: list[str], posts: list[str], as_kind: Callable[[ExecutionKind], None]
) -> None:
    as_kind(ExecutionKind.RESTRICTED_AI)
    _assert_rejected(_run(args))
    assert posts == []
    as_kind(ExecutionKind.PERMITTED_AI)
    _run(args)
    assert len(posts) == 1
    posts.clear()
    as_kind(ExecutionKind.HUMAN)
    _run(args)
    assert len(posts) == 1


def test_line_review_report(posts: list[str], as_kind: Callable[[ExecutionKind], None]) -> None:
    _assert_line_rejected_then_sent(["review", "report", "--notify"], posts, as_kind)


class _Sender:
    """通知の service の代わり。送信の失敗を `except Exception` で握りつぶす。"""

    def __init__(self, client: Any) -> None:
        self._client = client

    def send(self, *_a: Any, **_k: Any) -> bool:
        try:
            self._client.push_message("notice")
        except Exception:  # noqa: BLE001
            return False
        return True


@pytest.mark.parametrize("command", ["buy-candidates", "watchlist", "holdings", "disclosure-check"])
def test_line_analyze(
    posts: list[str],
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    def build(client: Any, *_a: Any) -> Any:
        _Sender(client).send()
        raise typer.Exit(code=0)

    monkeypatch.setattr(analyze, "_build_notification_service", build)
    _assert_line_rejected_then_sent(["analyze", command, "--notify"], posts, as_kind)


@pytest.mark.parametrize("command", ["retry-finalize", "retry-notification", "retry-stock", "run"])
def test_line_watchlist_screening(
    posts: list[str],
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    from tests.unit.test_issue_434_watchlist_screening_cli_credentials import _prepare_run

    cli = watchlist_screening
    if command == "run":
        _prepare_run(monkeypatch)
        monkeypatch.setattr(cli, "build_live_line_client_from_env", _live_client)
        args = ["watchlist-screening", "run"]
    else:
        status = "FINALIZE_FAILED" if command == "retry-finalize" else "NOTIFICATION_FAILED"
        monkeypatch.setattr(cli, "get_watchlist_batch", lambda _b: {"status": status})
        record = SimpleNamespace(
            stock_code="1234", status="PENDING", attempt_count=0, evaluation_result=None
        )
        monkeypatch.setattr(cli, "query_all_candidate_progress", lambda *a, **k: [record])
        for name in ("claim_candidate_lease", "complete_candidate"):
            monkeypatch.setattr(cli, name, lambda *a, **k: True)
        monkeypatch.setattr(cli, "_evaluate_candidate", lambda *a: _Outcome())
        for name in ("build_real_provider_bundle", "build_cached_provider_bundle"):
            monkeypatch.setattr(cli, name, lambda *a: None)
        for name in ("retry_finalize", "retry_notification", "maybe_finalize"):
            monkeypatch.setattr(cli, name, lambda *a: a[-1].send())
        monkeypatch.setattr(cli, "_build_notification_service", lambda _c, client: _Sender(client))
        args = ["watchlist-screening", command, "b1", "--execute"]
        if command == "retry-stock":
            args.insert(3, "1234")
    _assert_line_rejected_then_sent(args, posts, as_kind)


class _Outcome:
    def __getattr__(self, name: str) -> Any:
        return None


def _live_client() -> Any:
    return line_client.LiveLineClient("secret-token", "user-id")


@pytest.mark.parametrize("method", ["push_message", "reply_message", "reply_messages"])
def test_line_every_send_method(posts: list[str], method: str) -> None:
    args: dict[str, tuple[Any, ...]] = {
        "push_message": ("x",),
        "reply_message": ("r", "x"),
        "reply_messages": ("r", ["x"]),
    }
    with (
        production_write_guard._installed(),
        pytest.raises(production_write_guard.AiProductionWriteRejected),
    ):
        getattr(_live_client(), method)(*args[method])
    assert posts == []
    getattr(_live_client(), method)(*args[method])
    assert len(posts) == 1


def test_line_without_credentials_still_prints(as_kind: Callable[[ExecutionKind], None]) -> None:
    as_kind(ExecutionKind.RESTRICTED_AI)
    result = _run(["review", "report", "--notify"])
    assert result.exit_code == 0 and "ドライラン・未送信" in result.stdout


# --- 基準 3 許可の一覧 --------------------------------------------------------------------


def test_allowed_operations_are_fixed() -> None:
    assert production_write_guard.ALLOWED_OPERATIONS == _READS | _CREDENTIALS
    assert len(production_write_guard.ALLOWED_OPERATIONS) == 10


@pytest.mark.parametrize(
    ("service", "expected"), [("dynamodb", _DYNAMODB_OPERATIONS), ("s3", _S3_OPERATIONS)]
)
def test_botocore_operations_have_not_changed(service: str, expected: str) -> None:
    actual = set(Session().get_service_model(service).operation_names)
    assert actual == set(expected.split())


def test_every_operation_of_every_service_is_rejected_by_default() -> None:
    session = Session()
    services = session.get_available_services()
    assert len(services) > 300
    allowed = set()
    for service in services:
        for operation in session.get_service_model(service).operation_names:
            if production_write_guard.is_allowed(service, operation):
                allowed.add((service, operation))
    assert allowed == _READS | _CREDENTIALS
    assert not production_write_guard.is_allowed("signin", "CreateOAuth2Token")
    assert not production_write_guard.is_allowed("dynamodb", "SomeNewOperation")
    assert not production_write_guard.is_allowed("new-service", "GetItem")


# --- 基準 4 人間・許可あり・Lambda --------------------------------------------------------


@pytest.mark.parametrize("kind", [ExecutionKind.HUMAN, ExecutionKind.PERMITTED_AI])
@pytest.mark.parametrize("env", [None, "f"])
def test_nothing_is_replaced_for_a_human_or_a_permitted_ai(
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
    kind: ExecutionKind,
    env: str | None,
) -> None:
    if env:
        monkeypatch.setenv(_ENV, env)
    call = BaseClient._make_api_call  # type: ignore[attr-defined]
    post = line_client._post_messages
    seen: list[tuple[bool, bool, bool]] = []

    def observe(*_a: Any) -> Any:
        seen.append(
            (
                production_write_guard.is_installed(),
                BaseClient._make_api_call is call,  # type: ignore[attr-defined]
                line_client._post_messages is post,
            )
        )
        raise typer.Exit(code=3)

    monkeypatch.setattr(holding_decision, "InvestmentThesisService", observe)
    as_kind(kind)
    assert _run(["holding-decision", "show-thesis", "1234"]).exit_code == 3
    assert seen == [(False, True, True)]


def test_everything_is_restored_after_a_restricted_run(
    as_kind: Callable[[ExecutionKind], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    call = BaseClient._make_api_call  # type: ignore[attr-defined]
    post = line_client._post_messages

    def fail(*_a: Any) -> Any:
        assert production_write_guard.is_installed()
        raise ValueError("plain failure")

    monkeypatch.setattr(holding_decision, "InvestmentThesisService", fail)
    as_kind(ExecutionKind.RESTRICTED_AI)
    result = _run(["holding-decision", "show-thesis", "1234"])
    # 拒否と関係の無い失敗は、従来どおりの失敗のまま。
    assert isinstance(result.exception, ValueError)
    assert production_write_guard.REJECTION_MESSAGE not in result.output
    assert BaseClient._make_api_call is call  # type: ignore[attr-defined]
    assert line_client._post_messages is post


def test_importing_the_cli_replaces_nothing_and_a_human_run_does_not_import_botocore() -> None:
    code = (
        "import sys;"
        "from jstock_advisor.cli import production_write_guard as g;"
        "from typer.testing import CliRunner;"
        "import typer;"
        "app = typer.Typer(cls=g.GuardedRootGroup);"
        "app.callback()(lambda: None);"
        "app.command('x')(lambda: None);"
        "assert CliRunner().invoke(app, ['x']).exit_code == 0;"
        "assert 'botocore.client' not in sys.modules;"
        "assert not g.is_installed()"
    )
    env = {**os.environ, "PYTHONPATH": str(_SRC.parent), "PYTHONUTF8": "1"}
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _modules() -> list[Path]:
    return sorted(_SRC.rglob("*.py"))


def test_nothing_outside_the_cli_imports_the_cli() -> None:
    offenders = [
        path.relative_to(_SRC).as_posix()
        for path in _modules()
        if path.relative_to(_SRC).parts[0] != "cli"
        and any(
            name == "jstock_advisor.cli" or name.startswith("jstock_advisor.cli.")
            for name in _imports(path)
        )
    ]
    assert offenders == []


# --- 基準 6 文面・握りつぶし --------------------------------------------------------------

_SECRETS = ("secret-value-1", "jstock-secret-table", "arn:aws:dynamodb", "PutItem", "dynamodb")


def _rejecting_action() -> None:
    boto3.client("dynamodb").put_item(
        TableName="arn:aws:dynamodb:ap-northeast-1:000000000000:table/jstock-secret-table",
        Item={"k": {"S": "secret-value-1"}},
    )


def _swallow_exception() -> None:
    with contextlib.suppress(Exception):
        _rejecting_action()


def _swallow_base_exception() -> None:
    with contextlib.suppress(BaseException):
        _rejecting_action()


def _exit_zero() -> None:
    try:
        _rejecting_action()
    except BaseException:  # noqa: B036, BLE001
        raise typer.Exit(code=0) from None


def _exit_one() -> None:
    try:
        _rejecting_action()
    except BaseException:  # noqa: B036, BLE001
        raise typer.Exit(code=1) from None


def _sys_exit_zero() -> None:
    try:
        _rejecting_action()
    except BaseException:  # noqa: B036, BLE001
        sys.exit(0)


def _convert() -> None:
    try:
        _rejecting_action()
    except BaseException as exc:  # noqa: B036, BLE001
        raise RuntimeError("secret-value-1") from exc


@pytest.mark.parametrize(
    "action",
    [
        _rejecting_action,
        _swallow_exception,
        _swallow_base_exception,
        _exit_zero,
        _exit_one,
        _sys_exit_zero,
        _convert,
    ],
)
def test_the_rejection_is_never_swallowed_and_shows_no_values(
    as_kind: Callable[[ExecutionKind], None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    action: Callable[[], None],
) -> None:
    class Service:
        def get_thesis(self, _code: str) -> None:
            action()

    monkeypatch.setattr(holding_decision, "InvestmentThesisService", Service)
    as_kind(ExecutionKind.RESTRICTED_AI)
    with caplog.at_level("INFO"):
        result = _run(["holding-decision", "show-thesis", "1234"])
    _assert_rejected(result)
    visible = result.output + result.stderr + caplog.text
    assert [secret for secret in _SECRETS if secret in visible] == []


def test_except_exception_does_not_catch_the_rejection() -> None:
    assert not issubclass(production_write_guard.AiProductionWriteRejected, Exception)
    error = production_write_guard.AiProductionWriteRejected()
    assert str(error) == production_write_guard.REJECTION_MESSAGE
    assert [s for s in _SECRETS if s in production_write_guard.REJECTION_MESSAGE] == []


def test_a_previous_rejection_does_not_affect_the_next_run(
    as_kind: Callable[[ExecutionKind], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Service:
        def get_thesis(self, _code: str) -> None:
            _rejecting_action()

    as_kind(ExecutionKind.RESTRICTED_AI)
    with monkeypatch.context() as patch:
        patch.setattr(holding_decision, "InvestmentThesisService", Service)
        _assert_rejected(_run(["holding-decision", "show-thesis", "1234"]))
    assert _run(["watchlist", "list"]).exit_code == 0


# --- 基準 7 例外のコマンドが無い ----------------------------------------------------------


def _leaves(command: Any, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    children = getattr(command, "commands", None)
    if children is None:
        return [(path, command)]
    out: list[tuple[tuple[str, ...], Any]] = []
    for name, child in children.items():
        out += _leaves(child, (*path, name))
    return out


def test_every_command_runs_under_the_guard(as_kind: Callable[[ExecutionKind], None]) -> None:
    """全コマンドの本体を、実際の拒否を起こす関数へ差し替えて、root から 1 件ずつ呼ぶ。"""
    root = get_command(app)
    assert type(root) is production_write_guard.GuardedRootGroup
    leaves = _leaves(root)
    assert len(leaves) == 100
    as_kind(ExecutionKind.RESTRICTED_AI)
    for path, leaf in leaves:
        leaf.params = []
        leaf.callback = _swallow_exception
        with pytest.raises(BaseException) as caught:  # noqa: B017, PT011
            root.main(args=list(path), standalone_mode=True)
        assert getattr(caught.value, "code", None) == 5, path


def test_the_decision_takes_only_the_service_and_the_operation() -> None:
    source = (_SRC / "cli" / "production_write_guard.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "is_allowed"
    )
    assert [arg.arg for arg in allowed.args.args] == ["service", "operation"]
    # 環境変数・呼ばれたコマンドの名前を、判定に使わない。
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert names.isdisjoint({"environ", "getenv", "invoked_subcommand", "argv"})


# --- 境界を通らない経路が増えていないこと -------------------------------------------------


def _files_matching(pattern: str) -> set[str]:
    expression = re.compile(pattern)
    return {
        path.relative_to(_SRC).as_posix()
        for path in _modules()
        if expression.search(path.read_text(encoding="utf-8"))
    }


def test_http_senders_are_fixed() -> None:
    """`urlopen(` の文字列を含む file を固定する(正規表現)。

    ★ 網羅ではない ★。別名(`from urllib.request import urlopen as fetch`)・`build_opener`・
    別の HTTP の client の書き方によっては抜ける。網羅は Issue #17 の手段の一覧
    (`test_issue_17_cli_guard_egress_inventory.py`)が受け持つ。
    """
    assert _files_matching(r"\burlopen\(") == {
        "infrastructure/edinet/client.py",
        "infrastructure/github/client.py",
        "infrastructure/line/client.py",
        "services/candidate_universe_downloader.py",
    }
    assert _files_matching(r"import requests\b|import httpx|http\.client|import aiohttp") == set()


def test_nothing_bypasses_the_aws_boundary() -> None:
    """AWS の境界を迂回する代表の文字列が無いこと(正規表現)。

    ★ 網羅ではない ★。`from subprocess import run`・`import os, subprocess`・socket・thread・
    事前の束縛・`getattr` の文字列などは拾わない。網羅は Issue #17 の手段の一覧
    (`test_issue_17_cli_guard_egress_inventory.py`)が受け持つ。
    """
    pattern = r"generate_presigned|_make_request|URLLib3Session|import subprocess|os\.system\("
    assert _files_matching(pattern) == set()


def test_the_line_sender_is_only_referenced_through_its_module() -> None:
    assert _files_matching(r"import[^\n]*_post_messages") == set()
    assert _files_matching(r"_post_messages") == {
        "cli/production_write_guard.py",
        "infrastructure/line/client.py",
    }


def test_the_cli_does_not_reach_the_github_issue_writers() -> None:
    """GitHub へ書く経路は、Lambda の 2 handler からだけ到達する(import の関係)。"""
    graph = {
        "jstock_advisor." + path.relative_to(_SRC).with_suffix("").as_posix().replace("/", "."): {
            name for name in _imports(path) if name.startswith("jstock_advisor.")
        }
        for path in _modules()
    }
    pending = [name for name in graph if name.startswith("jstock_advisor.cli.")]
    reached: set[str] = set()
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        pending += [target for target in graph[name] if target in graph]
    assert "jstock_advisor.infrastructure.line.client" in reached
    assert "jstock_advisor.infrastructure.github.client" not in reached
