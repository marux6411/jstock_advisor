"""評価の予定の行の DynamoDB 実装(Issue #52)。

契約と設計の背景は `infrastructure/evaluation_schedule_store.py` を参照。

## 表(HASH = schedule_id)と GSI

```
予定の行  schedule_id = "{recommendation_id}#B60" など
          recommendation_id / axis / horizon / due_date / recommended_at /
          recommendation_type / stock_code / created_at
          pending = "P"(未評価の間だけ)/ due_key(GSI の RANGE)/ evaluated_at(済みにした時刻)
数の行    schedule_id = "#COUNTER#completed"   completed(済みにした組の累計)/ updated_at
          Issue #53: 分けた数の行 "#COUNTER#completed#00"〜"#63"(同じ属性)。済みにする組の
          schedule_id の hash で 1 行を選んで足す。読む時は元の 1 行と 64 行を全部足す
GSI       PENDING_INDEX: HASH = pending / RANGE = due_key(sparse。未評価の行だけが載る)
```

★ 評価の側が読むのは GSI の Query だけで、**表の Scan は行わない**。
★ 済みにする書込は、予定の行の Update(条件 = 未評価であること)と数の行の ADD を
  **1 つの TransactWriteItems** にまとめる(条件が成り立たなければ、どちらも書かない)。
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import Iterator
from typing import Any, Final

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from jstock_advisor.domain.entities.evaluation_schedule import (
    COMPLETED_COUNTER_ID,
    PENDING_PARTITION,
    EvaluationScheduleEntry,
    all_completed_counter_ids,
    completed_counter_id_for,
    due_key_upper_bound,
    validate_completed_counter_shards,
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

#: Issue #53: 数の行を分ける数(template の parameter `EvaluationCompletedCounterShards`)。
#: 未設定なら 1(#52 と同じ 1 行)。
COUNTER_SHARDS_ENV: Final = "EVALUATION_COMPLETED_COUNTER_SHARDS"

#: BatchWriteItem の 1 回の上限(AWS の仕様値)。
_BATCH_WRITE_LIMIT: Final = 25


def counter_shards_from_env() -> int:
    raw = os.environ.get(COUNTER_SHARDS_ENV, "").strip()
    return validate_completed_counter_shards(int(raw)) if raw else 1


def _is_conditional_failure(error: ClientError) -> bool:
    code = error.response["Error"]["Code"]
    if code == "ConditionalCheckFailedException":
        return True
    if code != "TransactionCanceledException":
        return False
    reasons = error.response.get("CancellationReasons") or []
    return any(reason.get("Code") == "ConditionalCheckFailed" for reason in reasons)


class DynamoEvaluationScheduleStore:
    def __init__(self, table_name: str, client: Any, counter_shards: int = 1) -> None:
        self._table = table_name
        self._client = client
        self._counter_shards = validate_completed_counter_shards(counter_shards)

    @classmethod
    def from_environment(cls) -> DynamoEvaluationScheduleStore:
        return cls(
            resolve_table_name(SCHEDULE_FILE_NAME),
            boto3.client("dynamodb"),
            counter_shards=counter_shards_from_env(),
        )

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
                    "Key": {
                        _HASH: serialize(
                            completed_counter_id_for(schedule_id, self._counter_shards)
                        )
                    },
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
        """数え直した値を書く。元の 1 行へ全部を書き、分けた 64 行は 0 にする(消さない)。

        Issue #53: 読む時は 65 行を全部足すので、和が `count` になる。評価の止まった時間帯に
        だけ実行すること(手順は docs/operations_manual.md)。
        """
        if count < 0:
            raise ValueError("count must be >= 0")
        requests = [
            {
                "PutRequest": {
                    "Item": {
                        _HASH: serialize(counter_id),
                        "completed": serialize(count if counter_id == COMPLETED_COUNTER_ID else 0),
                        "updated_at": serialize(now.isoformat()),
                    }
                }
            }
            for counter_id in all_completed_counter_ids()
        ]
        for start in range(0, len(requests), _BATCH_WRITE_LIMIT):
            pending: dict[str, Any] = {self._table: requests[start : start + _BATCH_WRITE_LIMIT]}
            while pending:
                response = self._client.batch_write_item(RequestItems=pending)
                pending = response.get("UnprocessedItems") or {}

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
        """元の 1 行と、分けた 64 行の和(Issue #53。1 回の BatchGetItem・強い整合性)。

        行の一部が無いときは 0 として足す。未処理の key は、返らなくなるまで読み直す。
        """
        keys: list[dict[str, Any]] = [
            {_HASH: serialize(counter_id)} for counter_id in all_completed_counter_ids()
        ]
        total = 0
        request: dict[str, Any] = {
            self._table: {
                "Keys": keys,
                "ConsistentRead": True,
                "ProjectionExpression": "#c",
                "ExpressionAttributeNames": {"#c": "completed"},
            }
        }
        while request:
            response = self._client.batch_get_item(RequestItems=request)
            for item in response.get("Responses", {}).get(self._table, []):
                total += int(_deserializer.deserialize(item.get("completed", serialize(0))))
            unprocessed = response.get("UnprocessedKeys") or {}
            request = unprocessed if unprocessed.get(self._table, {}).get("Keys") else {}
        return total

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
