"""買付価格3段階の算出(2026-07 BUYパイプライン再設計。要求仕様6節・11節)。

固定95%/90%/85%方式(旧`buy_price.py`)を廃止し、購入判断基準価格
(valuation_anchor)から安全余裕率(margin_of_safety)を差し引いて算出する。
entry(打診買い) >= standard(標準買い) >= strong(積極買い)の順序は
`BuyPriceLevels`側のバリデータで保証される。

Issue #51: 3段のうち1段でも0円以下になる場合は、価格を出さず「価格なし」
(`BuyPriceLevels()`。購入判断基準価格が無いときと同じ形)を返す。
安全余裕率は設定の検査で0.45以下に抑えられているため、0円以下になるのは
購入判断基準価格が1円未満のときだけである(丸めは四捨五入で下限が無い)。
判定は`BuyPriceLevelsOutcome.not_positive`を見て、理由を
`BUY_PRICE_NOT_POSITIVE`とする(`NO_VALUATION_ANCHOR`は基準価格が無いときだけ)。
★ 価格の型(`PriceWithRationale` / `BuyPriceLevels`)へ正の検査は足さない ★。
本番には0円以下の価格を持つ記録が既にあり、読み出しの検査にすると読めなくなるため。
守りは、新しく作る価格の計算の段階に置く。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal

from jstock_advisor.domain.entities.common import BuyPriceLevels, PriceWithRationale
from jstock_advisor.domain.valuation.fair_value import round_yen
from jstock_advisor.domain.valuation.margin_of_safety import MarginOfSafetyResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuyPriceLevelsOutcome:
    """`compute_buy_price_levels_outcome`の戻り値(Issue #51)。

    not_positive: 3段のうち1段でも0円以下になったため、価格なしにしたとき True。
    購入判断基準価格が無い・安全余裕率が使えないことによる価格なしは False。
    """

    levels: BuyPriceLevels
    not_positive: bool


def compute_buy_price_levels_outcome(
    valuation_anchor: Decimal | None, margin_result: MarginOfSafetyResult
) -> BuyPriceLevelsOutcome:
    if (
        valuation_anchor is None
        or not margin_result.allowed
        or margin_result.entry_margin is None
        or margin_result.standard_margin is None
        or margin_result.strong_margin is None
    ):
        return BuyPriceLevelsOutcome(levels=BuyPriceLevels(), not_positive=False)

    margins = (
        (margin_result.entry_margin, "打診買い"),
        (margin_result.standard_margin, "標準買い"),
        (margin_result.strong_margin, "積極買い"),
    )
    prices = [round_yen(valuation_anchor * (1 - margin)) for margin, _ in margins]
    # ★ BuyPriceLevels を作る前に調べる ★(負の基準価格では3段の順序が逆になり、
    # 作った時点で順序の検査が例外を出すため)。
    if any(price <= 0 for price in prices):
        # 本文に銘柄を入れない(呼び出し元のログが銘柄を持つ)。
        logger.warning(
            "buy price levels not positive; no buy prices set levels_not_positive=%d",
            sum(1 for price in prices if price <= 0),
        )
        return BuyPriceLevelsOutcome(levels=BuyPriceLevels(), not_positive=True)

    def _level(price: Decimal, margin: Decimal, label: str) -> PriceWithRationale:
        return PriceWithRationale(
            price=price,
            rationale=(
                f"購入判断基準価格({valuation_anchor}円)から"
                f"安全余裕{margin * 100:.0f}%を確保({label})"
            ),
        )

    (
        (entry_margin, entry_label),
        (standard_margin, standard_label),
        (
            strong_margin,
            strong_label,
        ),
    ) = margins
    return BuyPriceLevelsOutcome(
        levels=BuyPriceLevels(
            entry=_level(prices[0], entry_margin, entry_label),
            standard=_level(prices[1], standard_margin, standard_label),
            strong=_level(prices[2], strong_margin, strong_label),
        ),
        not_positive=False,
    )


def compute_buy_price_levels(
    valuation_anchor: Decimal | None, margin_result: MarginOfSafetyResult
) -> BuyPriceLevels:
    """3段の買付価格。1段でも0円以下なら価格なし(Issue #51)。"""
    return compute_buy_price_levels_outcome(valuation_anchor, margin_result).levels
