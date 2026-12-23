"""評価の予定の行の DynamoDB 実装(Issue #52)。

契約と設計の背景は `infrastructure/evaluation_schedule_store.py` を参照。

## 表(HASH = schedule_id)と GSI

```
予定の行  schedule_id = "{recommendation_id}#B60" など
          recommendation_id / axis / horizon / due_date / recommended_at /
          recommendation_type / stock_code / created_at
          pending = "P"(未評価の間だけ)/ due_key(GSI の RANGE)/ evaluated_at(済みにした時刻)
数の行    schedule_id = "#COUNTER#completed"   completed(済みにした組の累計)/ updated_at
GSI       PENDING_INDEX: HASH = pending / RANGE = due_key(sparse。未評価の行だけが載る)
```

★ 評価の側が読むのは GSI の Query だけで、**表の Scan は行わない**。
★ 済みにする書込は、予定の行の Update(条件 = 未評価であること)と数の行の ADD を
  **1 つの TransactWriteItems** にまとめる(条件が成り立たなければ、どちらも書かない)。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from typing import Any, Final

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from jstock_advisor.domain.entities.evaluation_schedule import (
    COMPLETED_COUNTER_ID,
    PENDING_PARTITION,
    EvaluationScheduleEntry,
    due_key_upper_bound,
)
from jstock_advisor.infrastructure.aws.dynamodb_transaction import (
    serialize,
    transact_write_items_with_conflict_retry,
)
from jstock_advisor.infrastructure.collection_store import resolve_table_name
from jstock_advisor.infrastructure.evaluation_schedule_store import (
    SCHEDULE_FILE_NAME,
    entry_from_json,
)

#: GSI の名前(template.yaml の EvaluationScheduleTable と一致させる)。
PENDING_INDEX: Final = "pending-due-index"

_HASH: Final = "schedule_id"
_deserializer = TypeDeserializer()


def _is_conditional_failure(error: ClientError) -> bool:
    code = error.response["Error"]["Code"]
    if code == "ConditionalCheckFailedException":
        return True
    if code != "TransactionCanceledException":
        return False
    reasons = error.response.get("CancellationReasons") or []
    return any(reason.get("Code") == "ConditionalCheckFailed" for reason in reasons)


class DynamoEvaluationScheduleStore:
    def __init__(self, table_name: str, client: Any) -> None:
        self._table = table_name
        self._client = client

    @classmethod
    def from_environment(cls) -> DynamoEvaluationScheduleStore:
        return cls(resolve_table_name(SCHEDULE_FILE_NAME), boto3.client("dynamodb"))

    # --- 書込 -----------------------------------------------------------

    def put_if_absent(self, entry: EvaluationScheduleEntry) -> bool:
        item = {
            "schedule_id": entry.schedule_id,
            "recommendation_id": entry.recommendation_id,
            "axis": entry.axis,
            "horizon": entry.horizon,
            "due_date": entry.due_date.isoformat(),
            "recommended_at": entry.recommended_at.isoformat(),
            "recommendation_type": entry.recommendation_type.value,
            "stock_code": entry.stock_code,
            "pending": PENDING_PARTITION,
            "due_key": entry.due_key,
        }
        try:
            self._client.put_item(
                TableName=self._table,
                Item={k: serialize(v) for k, v in item.items()},
                ConditionExpression="attribute_not_exists(#id)",
                ExpressionAttributeNames={"#id": _HASH},
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                return False
            raise
        return True

    def mark_completed(self, schedule_id: str, now: dt.datetime) -> bool:
        items = [
            self._complete_update(schedule_id, now),
            {
                "Update": {
                    "TableName": self._table,
                    "Key": {_HASH: serialize(COMPLETED_COUNTER_ID)},
                    "UpdateExpression": "ADD #c :one SET #u = :now",
                    "ExpressionAttributeNames": {"#c": "completed", "#u": "updated_at"},
                    "ExpressionAttributeValues": {
                        ":one": serialize(1),
                        ":now": serialize(now.isoformat()),
                    },
                }
            },
        ]
        try:
            transact_write_items_with_conflict_retry(self._client, items)
        except ClientError as e:
            if _is_conditional_failure(e):
                return False  # 行が無い・既に済み。予定の行も数の行も書かれていない
            raise
        return True

    def force_complete(self, schedule_id: str, now: dt.datetime) -> bool:
        update = self._complete_update(schedule_id, now)["Update"]
        try:
            self._client.update_item(**update)
        except ClientError as e:
            if _is_conditional_failure(e):
                return False
            raise
        return True

    def set_completed_count(self, count: int, now: dt.datetime) -> None:
        if count < 0:
            raise ValueError("count must be >= 0")
        self._client.put_item(
            TableName=self._table,
            Item={
                _HASH: serialize(COMPLETED_COUNTER_ID),
                "completed": serialize(count),
                "updated_at": serialize(now.isoformat()),
            },
        )

    # --- 読取 -----------------------------------------------------------

    def iter_pending(self, until: dt.date | None = None) -> Iterator[EvaluationScheduleEntry]:
        kwargs: dict[str, Any] = {
            "TableName": self._table,
            "IndexName": PENDING_INDEX,
            "ExpressionAttributeNames": {"#p": "pending"},
            "ExpressionAttributeValues": {":p": serialize(PENDING_PARTITION)},
            "KeyConditionExpression": "#p = :p",
        }
        if until is not None:
            kwargs["KeyConditionExpression"] = "#p = :p AND #k <= :until"
            kwargs["ExpressionAttributeNames"]["#k"] = "due_key"
            kwargs["ExpressionAttributeValues"][":until"] = serialize(due_key_upper_bound(until))
        while True:
            response = self._client.query(**kwargs)
            for raw in response.get("Items", []):
                yield entry_from_json({k: _deserializer.deserialize(v) for k, v in raw.items()})
            last = response.get("LastEvaluatedKey")
            if not last:
                return
            kwargs["ExclusiveStartKey"] = last

    def get_completed_count(self) -> int:
        response = self._client.get_item(
            TableName=self._table,
            Key={_HASH: serialize(COMPLETED_COUNTER_ID)},
            ConsistentRead=True,
        )
        item = response.get("Item")
        if item is None:
            return 0
        return int(_deserializer.deserialize(item.get("completed", serialize(0))))

    # --- 内部 -----------------------------------------------------------

    def _complete_update(self, schedule_id: str, now: dt.datetime) -> dict[str, Any]:
        return {
            "Update": {
                "TableName": self._table,
                "Key": {_HASH: serialize(schedule_id)},
                "UpdateExpression": "REMOVE #p SET #e = :now",
                "ConditionExpression": "attribute_exists(#p)",
                "ExpressionAttributeNames": {"#p": "pending", "#e": "evaluated_at"},
                "ExpressionAttributeValues": {":now": serialize(now.isoformat())},
            }
        }
