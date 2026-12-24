"""評価の終端の失敗の handler Lambda(Issue #53。終端の失敗の行列の SQS trigger)。

主の行列で 3 回失敗したメッセージを受け取り、結果の行を TERMINAL_FAILED で書いて、run の終えた数に
足す(集計が進むようにする)。組は未評価のまま残り、翌日の Query に再び現れる。再投入はしない。
この handler 自身が 3 回失敗したメッセージは、真の DLQ へ移る(滞留の Alarm で知らせる)。
ログに銘柄コード・推奨の識別子を出さない。
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from jstock_advisor.config.loader import load_config
from jstock_advisor.lambda_handlers._review_execution_mode import reject_execution_mode
from jstock_advisor.lambda_handlers.evaluation_handler import (
    EvaluationRunPartialFailureError,
    build_fanout_service,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    # 親(evaluation_handler)と同じ: execution_mode / notification_mode の指定は拒否する(#287)
    reject_execution_mode(event, handler_name="evaluation_terminal_failure")
    now = dt.datetime.now(dt.UTC)
    config = load_config()
    fanout = build_fanout_service(config, None, with_queue=False, with_schedule=False)
    recorded = 0
    unexpected = 0
    for record in event.get("Records", []):
        outcome = fanout.record_terminal_failure(record["body"], now)
        recorded += 1 if outcome.counted else 0
        if outcome.finalized is not None:
            unexpected += outcome.finalized.unexpected_failure_count
    logger.info("evaluation terminal failure handler done: recorded=%d", recorded)
    if unexpected > 0:
        raise EvaluationRunPartialFailureError(unexpected)
    return {"recorded": recorded}
