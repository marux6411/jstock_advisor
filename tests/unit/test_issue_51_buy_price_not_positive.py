"""Issue #51: 買付の価格が0円以下になるときは「価格なし」にする。

固定する不変条件:
  * 3段(打診・標準・積極)のうち1段でも0円以下になるなら、3段とも None(価格なし)。
    例外を出さない(負の基準価格でも、BuyPriceLevels の順序の検査より前に判定する)。
  * 3段とも1円以上になる基準価格では、結果は今までと同じ。
  * 価格なしの理由は BUY_PRICE_NOT_POSITIVE。NO_VALUATION_ANCHOR(基準価格が無い)は付けない。
  * 判定は WATCH_FOR_PRICE か NOT_ATTRACTIVE で、買い(BUY の系統)にはならない。
  * 既に保存された0円の価格は、今までどおり読める(型へ正の検査を足していない)。

境界(丸めは四捨五入): 1段が1円以上になるのは、基準価格 × (1 − 率) ≥ 0.5 のとき。
★ 銘柄・価格はすべて架空値。Productionへは一切アクセスしない。
"""

from __future__ import annotations

import logging
from decimal import Decimal

import pytest

from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import NearBuyConfig
from jstock_advisor.domain.entities.common import BuyPriceLevels
from jstock_advisor.domain.entities.enums import (
    BUY_FAMILY_ACTIONS,
    BuyAction,
    ConfidenceLevel,
)
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.domain.signals.buy_consistency import validate_buy_recommendation
from jstock_advisor.domain.signals.buy_decision import decide_buy_action
from jstock_advisor.domain.signals.near_buy import (
    meets_near_buy_continue_conditions,
    meets_near_buy_start_conditions,
)
from jstock_advisor.domain.valuation.buy_price_levels import (
    compute_buy_price_levels,
    compute_buy_price_levels_outcome,
)
from jstock_advisor.domain.valuation.margin_of_safety import (
    MarginOfSafetyResult,
    compute_margin_of_safety,
)
from tests.factories import build_recommendation

_CONFIG = load_config()
_MOS = _CONFIG.buy_decision.margin_of_safety
_MEDIUM = compute_margin_of_safety(ConfidenceLevel.MEDIUM, [], _MOS)
_HIGH = compute_margin_of_safety(ConfidenceLevel.HIGH, [], _MOS)
# 設定の上限(maximum_margin)まで上がった場合の率。
_CAPPED = MarginOfSafetyResult(
    entry_margin=Decimal(str(_MOS.maximum_margin.entry)),
    standard_margin=Decimal(str(_MOS.maximum_margin.standard)),
    strong_margin=Decimal(str(_MOS.maximum_margin.strong)),
)


def _assert_no_prices(levels: BuyPriceLevels) -> None:
    assert levels.entry is None
    assert levels.standard is None
    assert levels.strong is None


def _prices(levels: BuyPriceLevels) -> tuple[Decimal, Decimal, Decimal]:
    assert levels.entry is not None
    assert levels.standard is not None
    assert levels.strong is not None
    return (levels.entry.price, levels.standard.price, levels.strong.price)


# --- 前提: 今の設定の率(境界の値はこの率から決まる) ---


def test_premise_margins_of_current_config() -> None:
    assert (_MEDIUM.entry_margin, _MEDIUM.standard_margin, _MEDIUM.strong_margin) == (
        Decimal("0.20"),
        Decimal("0.25"),
        Decimal("0.30"),
    )
    assert (_HIGH.entry_margin, _HIGH.standard_margin, _HIGH.strong_margin) == (
        Decimal("0.05"),
        Decimal("0.15"),
        Decimal("0.20"),
    )
    assert (_CAPPED.entry_margin, _CAPPED.standard_margin, _CAPPED.strong_margin) == (
        Decimal("0.30"),
        Decimal("0.38"),
        Decimal("0.45"),
    )


# --- A. 境界(compute_buy_price_levels) ---


def test_a1_normal_anchor_is_unchanged() -> None:
    outcome = compute_buy_price_levels_outcome(Decimal("1000"), _MEDIUM)
    assert outcome.not_positive is False
    assert _prices(outcome.levels) == (Decimal("800"), Decimal("750"), Decimal("700"))


def test_a2_capped_margins_just_above_boundary_keep_one_yen_prices() -> None:
    # 0.91 × (0.70 / 0.62 / 0.55) = 0.637 / 0.5642 / 0.5005 → 3段とも1円。
    outcome = compute_buy_price_levels_outcome(Decimal("0.91"), _CAPPED)
    assert outcome.not_positive is False
    assert _prices(outcome.levels) == (Decimal("1"), Decimal("1"), Decimal("1"))


def test_a2b_high_margins_at_exact_boundary_keep_prices() -> None:
    # 0.625 × 0.80 = 0.5 ちょうど → 四捨五入で1円(境界の等号)。
    outcome = compute_buy_price_levels_outcome(Decimal("0.625"), _HIGH)
    assert outcome.not_positive is False
    assert _prices(outcome.levels) == (Decimal("1"), Decimal("1"), Decimal("1"))


@pytest.mark.parametrize(
    ("anchor", "margins", "label"),
    [
        (Decimal("0.90"), _CAPPED, "A3: 積極だけが0円"),
        (Decimal("0.70"), _MEDIUM, "A4: 打診1・標準1・積極0"),
        (Decimal("0.65"), _MEDIUM, "A5: 打診1・標準0・積極0"),
        (Decimal("0.6249"), _HIGH, "A5b: HIGHの境界の直下(積極0)"),
        (Decimal("0.5"), _MEDIUM, "A6: 打診も0円"),
        (Decimal("0"), _MEDIUM, "A7: 基準価格0"),
        (Decimal("-100"), _MEDIUM, "A8: 基準価格が負(従来は順序の検査で例外)"),
    ],
)
def test_a3_to_a8_any_level_not_positive_means_no_prices(
    anchor: Decimal, margins: MarginOfSafetyResult, label: str
) -> None:
    outcome = compute_buy_price_levels_outcome(anchor, margins)
    assert outcome.not_positive is True, label
    _assert_no_prices(outcome.levels)
    # 互換の入口も同じ結果(呼び出し元・既存テストが使う)。
    _assert_no_prices(compute_buy_price_levels(anchor, margins))


def test_a9_no_anchor_or_low_confidence_is_not_flagged_as_not_positive() -> None:
    low = compute_margin_of_safety(ConfidenceLevel.LOW, [], _MOS)
    for anchor, margins in ((None, _MEDIUM), (Decimal("1000"), low)):
        outcome = compute_buy_price_levels_outcome(anchor, margins)
        assert outcome.not_positive is False
        _assert_no_prices(outcome.levels)


def test_a10_warning_is_logged_once_without_stock_identifiers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="jstock_advisor.domain.valuation.buy_price_levels")
    compute_buy_price_levels_outcome(Decimal("0.65"), _MEDIUM)
    records = [r for r in caplog.records if r.name.endswith("buy_price_levels")]
    assert len(records) == 1
    message = records[0].getMessage()
    assert message == ("buy price levels not positive; no buy prices set levels_not_positive=2")


def test_a10b_no_warning_for_normal_or_missing_anchor(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jstock_advisor.domain.valuation.buy_price_levels")
    compute_buy_price_levels_outcome(Decimal("1000"), _MEDIUM)
    compute_buy_price_levels_outcome(None, _MEDIUM)
    assert [r for r in caplog.records if r.name.endswith("buy_price_levels")] == []


# --- B. 判定の分岐(価格なしの後) ---


def _decide(score: float, *, not_positive: bool, levels: BuyPriceLevels | None = None):
    return decide_buy_action(
        current_price=Decimal("1"),
        buy_price_levels=levels if levels is not None else BuyPriceLevels(),
        company_quality_score=score,
        business_days_to_earnings=30,
        valuation_dispersion_ratio=1.1,
        buy_prices_not_positive=not_positive,
        config=_CONFIG.buy_decision,
    )


def test_b1_b4_high_score_is_watch_for_price_with_new_reason() -> None:
    decision = _decide(90.0, not_positive=True)
    assert decision.action == BuyAction.WATCH_FOR_PRICE
    assert decision.raw_action == BuyAction.WATCH_FOR_PRICE
    codes = [r.code for r in decision.reasons]
    assert codes == ["BUY_PRICE_NOT_POSITIVE"]
    assert "1円未満" in decision.reasons[0].message
    assert "NO_VALUATION_ANCHOR" not in codes


def test_b2_low_score_is_not_attractive() -> None:
    decision = _decide(0.0, not_positive=True)
    assert decision.action == BuyAction.NOT_ATTRACTIVE
    codes = [r.code for r in decision.reasons]
    assert codes[0] == "BUY_PRICE_NOT_POSITIVE"
    assert "SCORE_BELOW_THRESHOLD" in codes
    assert "NO_VALUATION_ANCHOR" not in codes


def test_b3_never_buy_family_and_no_consistency_violation() -> None:
    for score in (0.0, 50.0, 90.0, 100.0):
        decision = _decide(score, not_positive=True)
        assert decision.action not in BUY_FAMILY_ACTIONS
        assert decision.action != BuyAction.MANUAL_REVIEW
        violations = validate_buy_recommendation(
            action=decision.action,
            current_price=Decimal("1"),
            entry_price=None,
            standard_price=None,
            strong_price=None,
            confidence=ConfidenceLevel.MEDIUM,
            business_days_to_earnings=30,
            valuation_dispersion_ratio=1.1,
            config=_CONFIG.buy_decision,
        )
        assert violations == []


def test_b4b_missing_anchor_keeps_no_valuation_anchor_reason() -> None:
    decision = _decide(90.0, not_positive=False)
    assert [r.code for r in decision.reasons] == ["NO_VALUATION_ANCHOR"]


def test_b4c_flag_is_ignored_when_prices_exist() -> None:
    # 価格が在るなら PRICE_TIER。フラグだけで価格なしの理由を付けない。
    levels = compute_buy_price_levels(Decimal("1000"), _MEDIUM)
    decision = _decide(90.0, not_positive=True, levels=levels)
    codes = [r.code for r in decision.reasons]
    assert codes[0] == "PRICE_TIER"
    assert "BUY_PRICE_NOT_POSITIVE" not in codes


def test_b7_price_none_cannot_start_or_continue_near_buy() -> None:
    config = NearBuyConfig(
        start_required_decline_pct=10.0,
        continue_required_decline_pct=12.0,
        min_company_quality_score=60.0,
        daily_max_notifications=5,
        max_stale_business_days=5,
    )
    # 価格なしでは打診までの下落率が None になる。
    assert not meets_near_buy_start_conditions(BuyAction.WATCH_FOR_PRICE, 90.0, None, config)
    assert not meets_near_buy_continue_conditions(BuyAction.WATCH_FOR_PRICE, None, config)


# --- C. 既にある0円以下の記録の読み込み ---


def _zero_price_recommendation_json() -> str:
    rec = build_recommendation(
        recommendation_id="rec-51-legacy",
        stock_code="0000",
        buy_action=BuyAction.WATCH_FOR_PRICE,
        raw_buy_action=BuyAction.WATCH_FOR_PRICE,
        price_at_recommendation=Decimal("1"),
        valuation_anchor=Decimal("0.65"),
        entry_buy_price=Decimal("1"),
        standard_buy_price=Decimal("0"),
        strong_buy_price=Decimal("0"),
    )
    payload = rec.model_dump(mode="json")
    payload["buy_prices"] = {
        "entry": {"price": "1", "rationale": "x"},
        "standard": {"price": "0", "rationale": "x"},
        "strong": {"price": "0", "rationale": "x"},
    }
    return Recommendation.model_validate(payload).model_dump_json()


def test_c1_existing_zero_price_record_still_loads() -> None:
    loaded = Recommendation.model_validate_json(_zero_price_recommendation_json())
    assert loaded.buy_prices is not None
    assert _prices(loaded.buy_prices) == (Decimal("1"), Decimal("0"), Decimal("0"))
    assert loaded.standard_buy_price == Decimal("0")
    assert loaded.strong_buy_price == Decimal("0")


def test_c2_existing_zero_price_record_with_legacy_field_names_still_loads() -> None:
    levels = BuyPriceLevels.model_validate(
        {
            "tentative": {"price": "1", "rationale": "x"},
            "standard": {"price": "0", "rationale": "x"},
            "aggressive": {"price": "0", "rationale": "x"},
        }
    )
    assert _prices(levels) == (Decimal("1"), Decimal("0"), Decimal("0"))
