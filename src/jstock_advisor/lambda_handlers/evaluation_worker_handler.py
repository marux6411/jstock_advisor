"""評価の worker Lambda(Issue #53。評価の行列の SQS trigger、BatchSize 1)。

1 銘柄のメッセージを評価する(評価の部品は SERIAL の定点評価と同じ)。設計と契約は
`services/evaluation_fanout_service.py` を参照。

* 再試行できる取得の失敗(429・403・5xx など。F-40 の分類)は、例外で返して SQS の再試行に任せる
  (3 回で終端の失敗の行列へ移る)。遮断器には 1 メッセージ 1 回だけ数える。
* 再試行できない取得の失敗は、その銘柄のメッセージだけを FAILED で終える(例外を返さない)。
* 推奨 1 件の想定外の例外は件数に残し、メッセージは失敗にしない。この worker が集計を行い、
  想定外の例外が 1 件以上あれば、監査の記録の後に例外を出して Errors の Alarm を保つ(#26)。
  そのメッセージは再び届くが、結果の行は 1 回だけ書かれるので、二重には数えない。
* ログに銘柄コード・推奨の識別子を出さない(件数と例外の型名だけ)。
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from jstock_advisor.config.loader import load_config
from jstock_advisor.domain.business_calendar import BusinessCalendar
from jstock_advisor.lambda_handlers._review_execution_mode import reject_execution_mode
from jstock_advisor.lambda_handlers.evaluation_handler import (
    EvaluationRunPartialFailureError,
    _build_time_budget,
    build_fanout_service,
)
from jstock_advisor.services.provider_factory import build_real_provider_bundle
from jstock_advisor.services.recommendation_evaluation_service import (
    RecommendationEvaluationService,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    # 親(evaluation_handler)と同じ: execution_mode / notification_mode の指定は黙殺せず拒否する
    # (SQS の event は Records だけなので、通常は何もしない。#287)
    reject_execution_mode(event, handler_name="evaluation_worker")
    now = dt.datetime.now(dt.UTC)
    config = load_config()
    calendar = BusinessCalendar.from_config(config.holiday_calendar)
    providers = build_real_provider_bundle(now, config)
    service = RecommendationEvaluationService(
        market_data_provider=providers.market_data, config=config, business_calendar=calendar
    )
    fanout = build_fanout_service(config, service, with_queue=False, with_schedule=False)
    budget = _build_time_budget(context)

    processed = 0
    unexpected = 0
    for record in event.get("Records", []):
        outcome = fanout.process_message(record["body"], now, budget)
        processed += 1
        logger.info(
            "evaluation worker done: state=%s counted=%s finalized=%s",
            outcome.state.value if outcome.state is not None else "NONE",
            outcome.counted,
            outcome.finalized is not None,
        )
        if outcome.finalized is not None:
            unexpected += outcome.finalized.unexpected_failure_count
    if unexpected > 0:
        raise EvaluationRunPartialFailureError(unexpected)
    return {"processed": processed}
