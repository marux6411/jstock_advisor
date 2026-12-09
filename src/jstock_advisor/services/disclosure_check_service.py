"""適時開示チェックサービス(schedule.yaml disclosure_check、要求仕様16節)。

保有銘柄について新規の適時開示を取得し、リスクキーワードを検出する。analyzeコマンド
実行時にも同じ開示データはstock_snapshot_service経由で取得されるが、判定処理の完了を
待たず速報として検知したい場合に単独で実行する(通知の送信・重複抑止は呼び出し側の
line_notification_service.notify_disclosure_riskが担当し、本サービスは検知のみを行う)。
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.jst import evaluation_date_jst
from jstock_advisor.domain.screening.rules import detect_disclosure_risk_keywords
from jstock_advisor.interfaces.disclosure import DisclosureProvider
from jstock_advisor.interfaces.types import Disclosure
from jstock_advisor.services.portfolio_service import PortfolioService

logger = logging.getLogger(__name__)
# Issue #20: 遅れて取り込んだ開示を速報の候補にした INFO を、運用者が追えるように出す
# (旧#413: INFO を出す module はログレベルを宣言する。Lambda の root の既定は WARNING)。
logger.setLevel(logging.INFO)

_LOOKBACK_DAYS = 7  # 直近何日分の開示を確認対象とするか
# Issue #20(USER 決定 2026-12-03): 提出から 7 日より後に取り込んだ開示を速報の対象にする
# 上限。提出がこれより前の開示は、遅れて取り込んでも速報しない(finder が 90 日より前の記録を
# 消すのと同じ日数)。provider へはこの日数で問い合わせ、下の条件で絞る。
_LATE_INGESTION_MAX_AGE_DAYS = 90


@dataclass(frozen=True)
class DisclosureRiskAlert:
    stock_code: str
    stock_name: str
    disclosure: Disclosure
    matched_keywords: list[str]
    # Issue #20: 提出から 7 日より後に取り込んだ開示の速報なら、提出日からの日数(お知らせの
    # 遅れの行に使う)。検知の窓(7 日)の中の開示は None(今と同じ速報)。
    late_ingestion_days: int | None = None


def _alert_target(
    disclosure: Disclosure, today: dt.date
) -> tuple[bool, int | None]:
    """Issue #20: 速報の対象か、遅れて取り込んだ開示ならその日数を返す。

    対象 = 次のどちらか(設計 #20 issuecomment-7351537684 の 2 節)。
      1. 公開日が直近 7 日以内(今と同じ。provider の `since` と同じ `published_at.date()`)
      2. 初めて取り込んだ日が直近 7 日以内で、かつ公開日が直近 90 日以内(遅れて取り込んだ)
    2 だけに当たるときは、公開日から今日までの日数を返す(お知らせの遅れの行)。
    """
    published_on = disclosure.published_at.date()
    window_start = today - dt.timedelta(days=_LOOKBACK_DAYS)
    if published_on >= window_start:
        return True, None
    ingested_on = disclosure.first_ingested_on
    if (
        ingested_on is not None
        and ingested_on >= window_start
        and published_on >= today - dt.timedelta(days=_LATE_INGESTION_MAX_AGE_DAYS)
    ):
        return True, (today - published_on).days
    return False, None


class DisclosureCheckService:
    def __init__(
        self,
        disclosure_provider: DisclosureProvider,
        config: AppConfig,
        portfolio_service: PortfolioService | None = None,
    ) -> None:
        self._disclosure = disclosure_provider
        self._config = config
        self._portfolio = portfolio_service or PortfolioService()

    def check_holdings(self, now: dt.datetime) -> list[DisclosureRiskAlert]:
        """保有銘柄の新規開示からリスクキーワードを検知する。

        Issue #53 Phase B2: 開示情報を取得できなかった銘柄については、
        リスク検知(=通知対象)としては一切扱わない。「取得できなかった」ことを
        「リスク開示あり」と同等に扱うと、EDINET障害がそのままLINEのリスク通知に
        なってしまうため。ただし完全に黙殺せず、運用者が障害を認識できるよう
        WARNINGログへ残す(通知件数は増やさない)。
        """
        alerts: list[DisclosureRiskAlert] = []
        today = evaluation_date_jst(now)
        # Issue #20: 遅れて取り込んだ開示も見るため、90 日で問い合わせ、`_alert_target` で絞る。
        since = today - dt.timedelta(days=_LATE_INGESTION_MAX_AGE_DAYS)
        for holding in self._portfolio.list_holdings():
            result = self._disclosure.get_disclosures(holding.stock_code, since)
            if not result.is_available:
                logger.warning(
                    "disclosure_check unavailable stock_code=%s reason=%s "
                    "(risk notification is not sent for this stock)",
                    holding.stock_code,
                    result.unavailable_reason,
                )
                continue
            for disclosure in result.disclosures:
                is_target, late_days = _alert_target(disclosure, today)
                if not is_target:
                    continue
                matched = detect_disclosure_risk_keywords(
                    [disclosure], self._config.sell.disclosure_risk_keywords
                )
                if late_days is not None:
                    logger.info(
                        "disclosure_check late-ingested candidate stock_code=%s doc_id=%s "
                        "submit_date=%s first_ingested_on=%s matched=%d",
                        holding.stock_code,
                        disclosure.source_document_id,
                        disclosure.published_at.date().isoformat(),
                        disclosure.first_ingested_on.isoformat()
                        if disclosure.first_ingested_on
                        else None,
                        len(matched),
                    )
                if matched:
                    alerts.append(
                        DisclosureRiskAlert(
                            holding.stock_code,
                            holding.stock_name,
                            disclosure,
                            matched,
                            late_ingestion_days=late_days,
                        )
                    )
        return alerts
