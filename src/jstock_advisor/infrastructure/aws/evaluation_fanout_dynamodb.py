"""評価の fan-out の run の状態の DynamoDB 実装と、評価の行列の SQS 実装(Issue #53)。

契約と行の意味は `infrastructure/evaluation_fanout_store.py` を参照。

## 表(HASH = run_id / RANGE = item_key。template の EvaluationFanoutStateTable)

```
run の行        run_id = "2026-12-28"   item_key = "RUN"
結果の行        run_id = "2026-12-28"   item_key = "R#{message_id}"
印の行          run_id = "2026-12-28"   item_key = "PF#{message_id}"
最新の run      run_id = "#POINTER"     item_key = "LATEST"
失敗の状態の行  run_id = "#FAIL"        item_key = "{銘柄コードの hash}"
```

★ 行の削除・Scan はしない。結果の行は `run_id` の Query(`begins_with(item_key, "R#")`)で読む。
★ `expires_at`(TTL)で古い行を消す。run の行・結果の行は 35 日、失敗の状態の行は 90 日。
"""

from __future__ import annotations

import datetime as dt
import json
import os
from typing import Any, Final

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from jstock_advisor.infrastructure.aws.dynamodb_transaction import serialize
from jstock_advisor.infrastructure.evaluation_fanout_store import (
    MessageResult,
    MessageState,
    RunState,
    RunStatus,
    stock_key,
)

#: 表の名前・行列の URL を渡す環境変数(template が配線する)。
STATE_TABLE_ENV: Final = "EVALUATION_FANOUT_STATE_TABLE"
QUEUE_URL_ENV: Final = "EVALUATION_FANOUT_QUEUE_URL"
TERMINAL_QUEUE_URL_ENV: Final = "EVALUATION_FANOUT_TERMINAL_QUEUE_URL"

_RUN_KEY: Final = "RUN"
_RESULT_PREFIX: Final = "R#"
_PF_PREFIX: Final = "PF#"
_POINTER_PARTITION: Final = "#POINTER"
_POINTER_KEY: Final = "LATEST"
_FAIL_PARTITION: Final = "#FAIL"

_RUN_TTL: Final = dt.timedelta(days=35)
_FAIL_TTL: Final = dt.timedelta(days=90)

#: SQS の SendMessageBatch の上限(AWS の仕様値: 10 件・合計 256KiB)。余裕を取って 250,000 byte。
_SQS_BATCH_MAX_ENTRIES: Final = 10
_SQS_BATCH_MAX_BYTES: Final = 250_000

#: 結果の行に書く数の項目(MessageResult の field と同じ名前)。
_RESULT_INT_FIELDS: Final = (
    "due_pairs",
    "recommendations",
    "recommendations_scanned",
    "evaluated",
    "business_evaluated",
    "calendar_evaluated",
    "skipped",
    "business_skipped",
    "calendar_skipped",
    "concurrent_conflicts",
    "aggregate_commit_failures",
    "unexpected_failures",
    "invalid_base_prices",
    "missing",
    "provider_calls",
    "schedule_mark_failures",
    "failure_streak",
)

_deserializer = TypeDeserializer()


def _is_conditional_failure(error: ClientError) -> bool:
    return error.response["Error"]["Code"] == "ConditionalCheckFailedException"


def _ttl(now: dt.datetime, keep: dt.timedelta) -> int:
    return int((now + keep).timestamp())


def _plain(item: dict[str, Any]) -> dict[str, Any]:
    return {k: _deserializer.deserialize(v) for k, v in item.items()}


def _run_from_item(item: dict[str, Any]) -> RunState:
    raw = _plain(item)
    total = raw.get("total_messages")
    due_pairs = raw.get("dispatched_due_pairs")
    due_recommendations = raw.get("dispatched_due_recommendations")
    previous = raw.get("previous_run_id")
    return RunState(
        run_id=str(raw["run_id"]),
        status=RunStatus(str(raw["status"])),
        started_at=dt.datetime.fromisoformat(str(raw["started_at"])),
        completed_baseline=int(raw.get("completed_baseline", 0)),
        previous_run_id=str(previous) if previous else None,
        total_messages=int(total) if total is not None else None,
        dispatched_due_pairs=int(due_pairs) if due_pairs is not None else None,
        dispatched_due_recommendations=(
            int(due_recommendations) if due_recommendations is not None else None
        ),
        completed_messages=int(raw.get("completed_messages", 0)),
        provider_failure_count=int(raw.get("provider_failure_count", 0)),
        late_completed_messages=int(raw.get("late_completed_messages", 0)),
        late_evaluated_count=int(raw.get("late_evaluated_count", 0)),
        finalized_with_inflight=bool(raw.get("finalized_with_inflight", False)),
    )


class DynamoEvaluationFanoutStore:
    def __init__(self, table_name: str, client: Any, now: Any = None) -> None:
        self._table = table_name
        self._client = client
        self._now = now or (lambda: dt.datetime.now(dt.UTC))

    @classmethod
    def from_environment(cls) -> DynamoEvaluationFanoutStore:
        return cls(os.environ[STATE_TABLE_ENV], boto3.client("dynamodb"))

    def _key(self, run_id: str, item_key: str) -> dict[str, Any]:
        return {"run_id": serialize(run_id), "item_key": serialize(item_key)}

    # --- run の行 ------------------------------------------------------------

    def create_run(self, state: RunState) -> bool:
        item: dict[str, Any] = {
            "run_id": state.run_id,
            "item_key": _RUN_KEY,
            "status": state.status.value,
            "started_at": state.started_at.isoformat(),
            "completed_baseline": state.completed_baseline,
            "completed_messages": 0,
            "provider_failure_count": 0,
            "late_completed_messages": 0,
            "late_evaluated_count": 0,
            "expires_at": _ttl(self._now(), _RUN_TTL),
        }
        if state.previous_run_id:
            item["previous_run_id"] = state.previous_run_id
        try:
            self._client.put_item(
                TableName=self._table,
                Item={k: serialize(v) for k, v in item.items()},
                ConditionExpression="attribute_not_exists(run_id)",
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                return False
            raise
        return True

    def get_run(self, run_id: str) -> RunState | None:
        response = self._client.get_item(
            TableName=self._table, Key=self._key(run_id, _RUN_KEY), ConsistentRead=True
        )
        item = response.get("Item")
        return _run_from_item(item) if item else None

    def set_dispatched(
        self, run_id: str, total_messages: int, *, due_pairs: int, due_recommendations: int
    ) -> RunState | None:
        try:
            response = self._client.update_item(
                TableName=self._table,
                Key=self._key(run_id, _RUN_KEY),
                UpdateExpression="SET #t = :n, #p = :p, #r = :r, #s = :running",
                ConditionExpression="#s = :dispatching",
                ExpressionAttributeNames={
                    "#t": "total_messages",
                    "#p": "dispatched_due_pairs",
                    "#r": "dispatched_due_recommendations",
                    "#s": "status",
                },
                ExpressionAttributeValues={
                    ":n": serialize(total_messages),
                    ":p": serialize(due_pairs),
                    ":r": serialize(due_recommendations),
                    ":running": serialize(RunStatus.RUNNING.value),
                    ":dispatching": serialize(RunStatus.DISPATCHING.value),
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                return None
            raise
        return _run_from_item(response["Attributes"])

    def add_completed(self, run_id: str, *, evaluated: int) -> RunState | None:
        # 状態を見てから足す先を選ぶ。条件付きで足すので、見た後に状態が変わったら(集計に
        # 入った)条件が外れ、遅れて終えた数の側へ足し直す。
        for late in (False, True):
            if late:
                expression = "ADD #lm :one, #le :ev"
                condition = "attribute_exists(run_id) AND #s IN (:finalizing, :finalized)"
                names = {"#lm": "late_completed_messages", "#le": "late_evaluated_count"}
                values = {":one": serialize(1), ":ev": serialize(evaluated)}
            else:
                expression = "ADD #c :one"
                condition = "attribute_exists(run_id) AND NOT (#s IN (:finalizing, :finalized))"
                names = {"#c": "completed_messages"}
                values = {":one": serialize(1)}
            try:
                response = self._client.update_item(
                    TableName=self._table,
                    Key=self._key(run_id, _RUN_KEY),
                    UpdateExpression=expression,
                    ConditionExpression=condition,
                    ExpressionAttributeNames={**names, "#s": "status"},
                    ExpressionAttributeValues={
                        **values,
                        ":finalizing": serialize(RunStatus.FINALIZING.value),
                        ":finalized": serialize(RunStatus.FINALIZED.value),
                    },
                    ReturnValues="ALL_NEW",
                )
            except ClientError as e:
                if _is_conditional_failure(e):
                    continue
                raise
            return _run_from_item(response["Attributes"])
        return None  # run の行が無い

    def mark_provider_failure_once(self, run_id: str, message_id: str) -> bool:
        try:
            self._client.put_item(
                TableName=self._table,
                Item={
                    "run_id": serialize(run_id),
                    "item_key": serialize(f"{_PF_PREFIX}{message_id}"),
                    "expires_at": serialize(_ttl(self._now(), _RUN_TTL)),
                },
                ConditionExpression="attribute_not_exists(run_id)",
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                return False
            raise
        # 印を書いた後・足す前に止まると、1 つ少なく数える(遮断が遅れる側。設計 F2 で許した)。
        self._client.update_item(
            TableName=self._table,
            Key=self._key(run_id, _RUN_KEY),
            UpdateExpression="ADD #p :one",
            ConditionExpression="attribute_exists(run_id)",
            ExpressionAttributeNames={"#p": "provider_failure_count"},
            ExpressionAttributeValues={":one": serialize(1)},
        )
        return True

    def try_begin_finalize(self, run_id: str, allowed: frozenset[RunStatus]) -> bool:
        statuses = sorted(s.value for s in allowed)
        placeholders = {f":s{i}": serialize(v) for i, v in enumerate(statuses)}
        try:
            self._client.update_item(
                TableName=self._table,
                Key=self._key(run_id, _RUN_KEY),
                UpdateExpression="SET #s = :finalizing",
                ConditionExpression=f"#s IN ({', '.join(placeholders)})",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    **placeholders,
                    ":finalizing": serialize(RunStatus.FINALIZING.value),
                },
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                return False
            raise
        return True

    def complete_finalize(self, run_id: str, *, finalized_with_inflight: bool) -> None:
        self._client.update_item(
            TableName=self._table,
            Key=self._key(run_id, _RUN_KEY),
            UpdateExpression="SET #s = :finalized, #f = :inflight",
            ConditionExpression="#s = :finalizing",
            ExpressionAttributeNames={"#s": "status", "#f": "finalized_with_inflight"},
            ExpressionAttributeValues={
                ":finalized": serialize(RunStatus.FINALIZED.value),
                ":finalizing": serialize(RunStatus.FINALIZING.value),
                ":inflight": serialize(finalized_with_inflight),
            },
        )

    # --- 結果の行 --------------------------------------------------------------

    def put_result(self, run_id: str, result: MessageResult) -> bool:
        item: dict[str, Any] = {
            "run_id": run_id,
            "item_key": f"{_RESULT_PREFIX}{result.message_id}",
            "message_id": result.message_id,
            "state": result.state.value,
            "budget_exhausted": result.budget_exhausted,
            "recovered": result.recovered,
            "expires_at": _ttl(self._now(), _RUN_TTL),
        }
        for name in _RESULT_INT_FIELDS:
            item[name] = int(getattr(result, name))
        try:
            self._client.put_item(
                TableName=self._table,
                Item={k: serialize(v) for k, v in item.items()},
                ConditionExpression="attribute_not_exists(run_id)",
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                return False
            raise
        return True

    def list_results(self, run_id: str) -> list[MessageResult]:
        kwargs: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "#r = :r AND begins_with(#k, :p)",
            "ExpressionAttributeNames": {"#r": "run_id", "#k": "item_key"},
            "ExpressionAttributeValues": {
                ":r": serialize(run_id),
                ":p": serialize(_RESULT_PREFIX),
            },
            "ConsistentRead": True,
        }
        results: list[MessageResult] = []
        while True:
            response = self._client.query(**kwargs)
            for raw_item in response.get("Items", []):
                raw = _plain(raw_item)
                values: dict[str, Any] = {
                    name: int(raw.get(name, 0)) for name in _RESULT_INT_FIELDS
                }
                results.append(
                    MessageResult(
                        message_id=str(raw["message_id"]),
                        state=MessageState(str(raw["state"])),
                        budget_exhausted=bool(raw.get("budget_exhausted", False)),
                        recovered=bool(raw.get("recovered", False)),
                        **values,
                    )
                )
            last = response.get("LastEvaluatedKey")
            if not last:
                return results
            kwargs["ExclusiveStartKey"] = last

    # --- 最新の run ----------------------------------------------------------

    def get_latest_run_id(self) -> str | None:
        response = self._client.get_item(
            TableName=self._table,
            Key=self._key(_POINTER_PARTITION, _POINTER_KEY),
            ConsistentRead=True,
        )
        item = response.get("Item")
        if not item:
            return None
        return str(_plain(item)["latest_run_id"])

    def set_latest_run_id(self, run_id: str) -> None:
        self._client.update_item(
            TableName=self._table,
            Key=self._key(_POINTER_PARTITION, _POINTER_KEY),
            UpdateExpression="SET #l = :r",
            ExpressionAttributeNames={"#l": "latest_run_id"},
            ExpressionAttributeValues={":r": serialize(run_id)},
        )

    # --- 失敗の状態の行(G2) ----------------------------------------------------

    def record_failure(self, stock_code: str, run_id: str, category: str) -> int:
        key = self._key(_FAIL_PARTITION, stock_key(stock_code))
        expires = serialize(_ttl(self._now(), _FAIL_TTL))
        try:
            # 同じ run_id で 2 回目なら、条件が外れて何も書かない(重複の配信)。
            response = self._client.update_item(
                TableName=self._table,
                Key=key,
                UpdateExpression=(
                    "SET #d = if_not_exists(#d, :zero) + :one, #l = :run, #c = :cat, "
                    "#x = :exp, #f = if_not_exists(#f, :run)"
                ),
                ConditionExpression="attribute_not_exists(#l) OR #l <> :run OR #d = :zero",
                ExpressionAttributeNames={
                    "#d": "consecutive_failed_days",
                    "#l": "last_failed_on",
                    "#c": "failure_category",
                    "#x": "expires_at",
                    "#f": "first_failed_on",
                },
                ExpressionAttributeValues={
                    ":zero": serialize(0),
                    ":one": serialize(1),
                    ":run": serialize(run_id),
                    ":cat": serialize(category),
                    ":exp": expires,
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as e:
            if not _is_conditional_failure(e):
                raise
            current = self._client.get_item(TableName=self._table, Key=key, ConsistentRead=True)
            return int(_plain(current.get("Item", {})).get("consecutive_failed_days", 1))
        return int(_plain(response["Attributes"])["consecutive_failed_days"])

    def clear_failure(self, stock_code: str) -> bool:
        try:
            self._client.update_item(
                TableName=self._table,
                Key=self._key(_FAIL_PARTITION, stock_key(stock_code)),
                UpdateExpression="SET #d = :zero REMOVE #f",
                ConditionExpression="#d > :zero",
                ExpressionAttributeNames={"#d": "consecutive_failed_days", "#f": "first_failed_on"},
                ExpressionAttributeValues={":zero": serialize(0)},
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                return False  # 行が無い・既に 0
            raise
        return True


class SqsEvaluationQueue:
    """評価の行列の SQS 実装。送るのは主の行列だけ。数を読むのは主と終端の失敗の行列。"""

    def __init__(self, queue_url: str, terminal_queue_url: str, client: Any) -> None:
        self._queue_url = queue_url
        self._terminal_queue_url = terminal_queue_url
        self._client = client

    @classmethod
    def from_environment(cls) -> SqsEvaluationQueue:
        return cls(
            os.environ[QUEUE_URL_ENV], os.environ[TERMINAL_QUEUE_URL_ENV], boto3.client("sqs")
        )

    def send(self, bodies: list[str]) -> None:
        batch: list[str] = []
        size = 0
        for body in bodies:
            body_size = len(body.encode("utf-8"))
            if batch and (
                len(batch) >= _SQS_BATCH_MAX_ENTRIES or size + body_size > _SQS_BATCH_MAX_BYTES
            ):
                self._send_batch(batch)
                batch, size = [], 0
            batch.append(body)
            size += body_size
        if batch:
            self._send_batch(batch)

    def _send_batch(self, bodies: list[str]) -> None:
        entries = [{"Id": str(i), "MessageBody": body} for i, body in enumerate(bodies)]
        for _attempt in range(3):
            response = self._client.send_message_batch(QueueUrl=self._queue_url, Entries=entries)
            failed = {f["Id"] for f in response.get("Failed", [])}
            if not failed:
                return
            entries = [e for e in entries if e["Id"] in failed]
        raise RuntimeError(f"evaluation fanout send failed for {len(entries)} message(s)")

    def depth(self) -> int:
        total = 0
        for url in (self._queue_url, self._terminal_queue_url):
            attributes = self._client.get_queue_attributes(
                QueueUrl=url,
                AttributeNames=[
                    "ApproximateNumberOfMessages",
                    "ApproximateNumberOfMessagesNotVisible",
                ],
            )["Attributes"]
            total += int(attributes.get("ApproximateNumberOfMessages", 0))
            total += int(attributes.get("ApproximateNumberOfMessagesNotVisible", 0))
        return total


def message_body_size(body: dict[str, Any]) -> int:
    """メッセージの本文の byte 数(dispatcher が分ける時の目安に使う)。"""
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
