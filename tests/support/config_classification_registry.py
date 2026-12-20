"""設定の分類の一覧(Issue #11)。

## 何のための一覧か

`config/` の値のうち、どれが判定・通知・保存に効くかを機械で検査できる表が
無かった。設定を足しても、分類を忘れたまま merge できた。本一覧は、設定の
**全ての末端の項目**と `config/` の**全ての file** を載せ、
`tests/unit/test_issue_11_config_classification_guard.py` が実物との完全一致を
検査する。

## 今は全件が「未分類」である

分類の確定は本 Issue の範囲外である。全件を `UNDETERMINED`(未分類)、理由
`E1_NOT_DONE`(読み手をまだ読んでいない)で登録している。

- 分類の語は `UNDETERMINED` だけを許す。`INCLUDE` / `EXCLUDE` などの語と、
  その根拠の形は、確定の作業の時に定める(今は書くとテストが落ちる)。
- 決定済みの件数は `decided_item_count()` / `decided_file_count()` で数え、
  テストが **0 であることを等号で**検査する。「未分類」を「分類済み」と
  読み違えないためである。

## 一覧の形

- `APP_CONFIG_LEAVES`: `AppConfig` の直下の field ごとに、末端の項目の path。
  - 入れ子の model は `.` でつなぐ。`list` の要素の model は `[]`、`dict` の値の
    model は `{}` を付けて展開する。要素が model でない `list` / `dict` は、
    それ自体を 1 項目とする。alias がある field は YAML の key で書く。
- `OUTSIDE_FILE_LEAVES`: `load_config` が読まない `config/` の file(専用の
  loader を持つ)ごとに、YAML の末端の key の path(MANAGER の判断 (a)。
  Issue #11 issuecomment-7403832074)。
- `DICT_KEYS`: key を持つ dict ごとの key の集合(MANAGER の判断 (b))。
  規則・業種・銘柄区分などを足したら、ここの 1 か所を直す。
- `CONFIG_FILES`: `config/` の全 file と、`load_config` が読むかどうか。

## 設定を足す・消す Issue へ

テストが落ちたら、本一覧(と `config_classification_baseline.py`)へ
`_PENDING` で登録し直す。分類を決めずに「決定済み」へ書き換えてはならない。

path は分けずに 1 行で書く。長い行には `# noqa: E501` を付けている。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

UNDETERMINED: Final = "UNDETERMINED"
ALLOWED_CLASSIFICATIONS: Final[frozenset[str]] = frozenset({UNDETERMINED})
ALLOWED_REASONS: Final[Mapping[str, str]] = {
    "E1_NOT_DONE": "判定・通知・保存の読み手を、まだ読んでいない",
}


@dataclass(frozen=True)
class Registration:
    """1 項目(または 1 file)の分類。"""

    classification: str
    reason: str
    note: str


@dataclass(frozen=True)
class FileRegistration:
    """`config/` の 1 file。"""

    read_by_load_config: bool
    registration: Registration


_PENDING: Final = Registration(
    classification=UNDETERMINED,
    reason="E1_NOT_DONE",
    note="分類は未確定。確定は Issue #11 の範囲外",
)


def outside_item_id(file_name: str, path: str) -> str:
    """外の file の項目を、AppConfig の項目と区別できる 1 つの文字列にする。"""
    return f"{file_name}:{path}"


def all_item_registrations() -> dict[str, Registration]:
    """全ての項目(AppConfig の末端 + 外の file の末端)と、その分類。"""
    items: dict[str, Registration] = {}
    for group in APP_CONFIG_LEAVES.values():
        items.update(group)
    for file_name, group in OUTSIDE_FILE_LEAVES.items():
        for path, registration in group.items():
            items[outside_item_id(file_name, path)] = registration
    return items


def is_decided(registration: Registration) -> bool:
    return registration.classification != UNDETERMINED


def decided_item_count() -> int:
    return sum(1 for r in all_item_registrations().values() if is_decided(r))


def decided_file_count() -> int:
    return sum(1 for f in CONFIG_FILES.values() if is_decided(f.registration))


def undetermined_items() -> frozenset[str]:
    return frozenset(k for k, r in all_item_registrations().items() if not is_decided(r))


def undetermined_files() -> frozenset[str]:
    return frozenset(k for k, f in CONFIG_FILES.items() if not is_decided(f.registration))


def progress_text(decided: int, total: int) -> str:
    """進捗の表示。未分類は決定済みに数えない。"""
    percent = 0 if total == 0 else decided * 100 // total
    return f"決定済み {decided} / {total}({percent}%)。未分類 {total - decided}"


APP_CONFIG_LEAVES: Final[Mapping[str, Mapping[str, Registration]]] = {
    "screening": {
        "screening.version": _PENDING,
        "screening.universe.exclude_reit": _PENDING,
        "screening.universe.exclude_etf": _PENDING,
        "screening.universe.min_avg_trading_value_20d_yen": _PENDING,
        "screening.total_yield.min_total_yield_pct": _PENDING,
        "screening.financial_health.max_payout_ratio_pct": _PENDING,
        "screening.financial_health.min_equity_ratio_pct": _PENDING,
        "screening.financial_health.require_positive_operating_cashflow": _PENDING,
        "screening.financial_health.exclude_negative_equity": _PENDING,
        "screening.financial_health.exclude_deficit_companies": _PENDING,
        "screening.corporate_events.exclude_recent_dividend_cut_announced": _PENDING,
        "screening.corporate_events.exclude_going_concern_doubt": _PENDING,
        "screening.corporate_events.scandal_or_delisting_risk_action": _PENDING,
        "screening.industry_specific_rules.financial_sector_action": _PENDING,
        "screening.industry_specific_rules.target_industry_classification": _PENDING,
        "screening.data_quality.max_data_age_business_days": _PENDING,
        "screening.data_quality.financial_reporting_lag_calendar_days": _PENDING,
    },
    "valuation": {
        "valuation.version": _PENDING,
        "valuation.fair_value_methods.enabled_methods": _PENDING,
        "valuation.fair_value_methods.aggregation_method": _PENDING,
        "valuation.fair_value_methods.method_weights": _PENDING,
        "valuation.target_yield_method.target_dividend_yield_pct": _PENDING,
        "valuation.target_yield_method.target_total_yield_pct": _PENDING,
        "valuation.per_method.lookback_years_primary": _PENDING,
        "valuation.per_method.lookback_years_fallback": _PENDING,
        "valuation.pbr_method.lookback_years_primary": _PENDING,
        "valuation.pbr_method.lookback_years_fallback": _PENDING,
        "valuation.historical_range_method.lookback_years": _PENDING,
        "valuation.historical_range_method.use_52_week_low": _PENDING,
        "valuation.historical_range_method.use_support_levels": _PENDING,
        "valuation.dcf_method.discount_rate_pct": _PENDING,
        "valuation.dcf_method.terminal_growth_rate_pct": _PENDING,
        "valuation.dcf_method.projection_years": _PENDING,
        "valuation.fair_value_usability.max_method_spread_ratio": _PENDING,
        "valuation.fair_value_usability.min_methods_required": _PENDING,
        "valuation.outlier_transition.below_52_week_low_min_ratio": _PENDING,
    },
    "profit_taking": {
        "profit_taking.version": _PENDING,
        "profit_taking.thresholds.unrealized_gain_watch_pct": _PENDING,
        "profit_taking.thresholds.unrealized_gain_partial_pct": _PENDING,
        "profit_taking.thresholds.unrealized_gain_full_pct": _PENDING,
        "profit_taking.thresholds.fair_value_excess_partial_pct": _PENDING,
        "profit_taking.thresholds.fair_value_excess_full_pct": _PENDING,
        "profit_taking.thresholds.total_yield_caution_pct": _PENDING,
        "profit_taking.thresholds.total_yield_strong_caution_pct": _PENDING,
        "profit_taking.price_position.watch_gain_pct": _PENDING,
        "profit_taking.price_position.partial_gain_pct": _PENDING,
        "profit_taking.price_position.full_gain_pct": _PENDING,
        "profit_taking.price_position.partial_upside_max_pct": _PENDING,
        "profit_taking.price_position.full_upside_max_pct": _PENDING,
        "profit_taking.price_position.ceiling_exceeded_pct": _PENDING,
        "profit_taking.mitigating_factors.fair_value_rising_with_earnings_growth.enabled": _PENDING,
        "profit_taking.mitigating_factors.fair_value_rising_with_earnings_growth.downgrade_levels": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.fair_value_rising_with_earnings_growth.min_consecutive_years": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.fair_value_rising_with_earnings_growth.within_business_days": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.continuous_dividend_increase.enabled": _PENDING,
        "profit_taking.mitigating_factors.continuous_dividend_increase.downgrade_levels": _PENDING,
        "profit_taking.mitigating_factors.continuous_dividend_increase.min_consecutive_years": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.continuous_dividend_increase.within_business_days": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.progressive_dividend_or_doe_policy.enabled": _PENDING,
        "profit_taking.mitigating_factors.progressive_dividend_or_doe_policy.downgrade_levels": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.progressive_dividend_or_doe_policy.min_consecutive_years": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.progressive_dividend_or_doe_policy.within_business_days": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.long_term_holding_benefit_imminent.enabled": _PENDING,
        "profit_taking.mitigating_factors.long_term_holding_benefit_imminent.downgrade_levels": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.long_term_holding_benefit_imminent.min_consecutive_years": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.long_term_holding_benefit_imminent.within_business_days": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.few_reinvestment_alternatives.enabled": _PENDING,
        "profit_taking.mitigating_factors.few_reinvestment_alternatives.downgrade_levels": _PENDING,
        "profit_taking.mitigating_factors.few_reinvestment_alternatives.min_consecutive_years": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.few_reinvestment_alternatives.within_business_days": _PENDING,  # noqa: E501
        "profit_taking.mitigating_factors.nisa_long_term_benefit.enabled": _PENDING,
        "profit_taking.mitigating_factors.nisa_long_term_benefit.downgrade_levels": _PENDING,
        "profit_taking.mitigating_factors.nisa_long_term_benefit.min_consecutive_years": _PENDING,
        "profit_taking.mitigating_factors.nisa_long_term_benefit.within_business_days": _PENDING,
        "profit_taking.event_proximity_notice.dividend_record_date_within_business_days": _PENDING,
        "profit_taking.event_proximity_notice.benefit_record_date_within_business_days": _PENDING,
        "profit_taking.event_proximity_notice.earnings_announcement_within_business_days": _PENDING,
        "profit_taking.condition_based_judgment.min_conditions_for_partial": _PENDING,
        "profit_taking.condition_based_judgment.min_moderate_conditions_for_full": _PENDING,
        "profit_taking.condition_based_judgment.forward_return_inferior_threshold_pct": _PENDING,
        "profit_taking.condition_based_judgment.timing_downgrade_block_margin_pct": _PENDING,
        "profit_taking.condition_based_judgment.min_fair_value_methods_for_full": _PENDING,
        "profit_taking.condition_based_judgment.max_fair_value_spread_ratio_for_full": _PENDING,
        "profit_taking.condition_based_judgment.bull_excess_margin_pct_for_full": _PENDING,
        "profit_taking.condition_based_judgment.min_business_days_to_earnings_for_fair_value_action": _PENDING,  # noqa: E501
        "profit_taking.condition_based_judgment.min_fair_value_methods_for_partial": _PENDING,
        "profit_taking.condition_based_judgment.max_fair_value_spread_ratio_for_partial": _PENDING,
        "profit_taking.trading_unit.default_trading_unit": _PENDING,
        "profit_taking.trading_unit.default_odd_lot_trading_available": _PENDING,
        "profit_taking.profit_protection.enabled": _PENDING,
        "profit_taking.profit_protection.candidate.min_current_gain_pct": _PENDING,
        "profit_taking.profit_protection.candidate.min_drawdown_from_peak_pct": _PENDING,
        "profit_taking.profit_protection.candidate.min_gain_giveback_ratio_pct": _PENDING,
        "profit_taking.profit_protection.strong.min_current_gain_pct": _PENDING,
        "profit_taking.profit_protection.strong.min_drawdown_from_peak_pct": _PENDING,
        "profit_taking.profit_protection.strong.min_gain_giveback_ratio_pct": _PENDING,
        "profit_taking.partial_sell_ratios.light": _PENDING,
        "profit_taking.partial_sell_ratios.standard": _PENDING,
        "profit_taking.partial_sell_ratios.strong": _PENDING,
        "profit_taking.partial_sell_ratios.very_strong": _PENDING,
    },
    "sell": {
        "sell.version": _PENDING,
        "sell.rules{}.enabled": _PENDING,
        "sell.rules{}.severity": _PENDING,
        "sell.rules{}.threshold_pct": _PENDING,
        "sell.rules{}.consecutive_quarters": _PENDING,
        "sell.rules{}.yoy_increase_threshold_pct": _PENDING,
        "sell.rules{}.equity_ratio_critical_pct": _PENDING,
        "sell.judgment.major_to_sell_min_count": _PENDING,
        "sell.judgment.critical_to_urgent_review_min_count": _PENDING,
        "sell.judgment.major_to_urgent_review_min_count": _PENDING,
        "sell.disclosure_risk_keywords": _PENDING,
    },
    "scoring": {
        "scoring.version": _PENDING,
        "scoring.weights.total_yield_attractiveness": _PENDING,
        "scoring.weights.dividend_sustainability": _PENDING,
        "scoring.weights.financial_health": _PENDING,
        "scoring.weights.undervaluation": _PENDING,
        "scoring.weights.shareholder_benefit_value": _PENDING,
        "scoring.weights.earnings_stability": _PENDING,
        "scoring.weights.price_stability": _PENDING,
        "scoring.total_yield_attractiveness.full_score_total_yield_pct": _PENDING,
        "scoring.total_yield_attractiveness.zero_score_total_yield_pct": _PENDING,
        "scoring.undervaluation.criteria_considered": _PENDING,
        "scoring.shareholder_benefit_value.utility_coefficients_default.cash_equivalent": _PENDING,
        "scoring.shareholder_benefit_value.utility_coefficients_default.versatile_point": _PENDING,
        "scoring.shareholder_benefit_value.utility_coefficients_default.in_house_service": _PENDING,
        "scoring.shareholder_benefit_value.utility_coefficients_default.in_house_product": _PENDING,
        "scoring.shareholder_benefit_value.utility_coefficients_default.discount_voucher": _PENDING,
        "scoring.shareholder_benefit_value.utility_coefficients_default.lottery_or_commemorative": _PENDING,  # noqa: E501
    },
    "schedule": {
        "schedule.version": _PENDING,
        "schedule.timezone": _PENDING,
        "schedule.jobs{}.description": _PENDING,
        "schedule.jobs{}.enabled": _PENDING,
        "schedule.jobs{}.days": _PENDING,
        "schedule.jobs{}.time": _PENDING,
        "schedule.jobs{}.times": _PENDING,
        "schedule.jobs{}.run_only_on_first_occurrence_of_month": _PENDING,
        "schedule.jobs{}.months": _PENDING,
        "schedule.evaluation_horizons_business_days": _PENDING,
    },
    "notification": {
        "notification.version": _PENDING,
        "notification.resend_after_days": _PENDING,
        "notification.price_change_resend_threshold_pct": _PENDING,
        "notification.buy_candidate_max_notifications_per_run": _PENDING,
        "notification.send_empty_summary": _PENDING,
        "notification.buy_candidates.notify_data_errors": _PENDING,
        "notification.operations.notify_batch_failure": _PENDING,
        "notification.operations.shareholder_benefit_registry_min_expected_entries": _PENDING,
        "notification.include_watchlist": _PENDING,
        "notification.include_holdings": _PENDING,
        "notification.fair_value_large_spread_ratio": _PENDING,
        "notification.notification_policy.near_buy.notify_every_business_day": _PENDING,
        "notification.notification_policy.watch_before_earnings.notify_every_business_day": _PENDING,  # noqa: E501
        "notification.trade_cooldown.enabled": _PENDING,
        "notification.trade_cooldown.buy_business_days": _PENDING,
        "notification.trade_cooldown.sell_business_days": _PENDING,
        "notification.trade_cooldown.partial_trade_business_days": _PENDING,
        "notification.watch_end_notification.enabled": _PENDING,
        "notification.watch_end_notification.min_consecutive_business_days": _PENDING,
        "notification.trade_event_reconciliation.max_records_per_run": _PENDING,
    },
    "data_validation": {
        "data_validation.version": _PENDING,
        "data_validation.discrepancy_threshold_pct": _PENDING,
        "data_validation.split_adjustment_lookback_days": _PENDING,
        "data_validation.split_consistency.lookback_years": _PENDING,
        "data_validation.split_consistency.typical_split_ratios": _PENDING,
        "data_validation.split_consistency.ratio_tolerance_pct": _PENDING,
        "data_validation.split_consistency.price_discontinuity_threshold_pct": _PENDING,
        "data_validation.anomaly_detection.fair_value_min_ratio": _PENDING,
        "data_validation.anomaly_detection.fair_value_max_ratio": _PENDING,
        "data_validation.anomaly_detection.fair_value_change_threshold_pct": _PENDING,
        "data_validation.anomaly_detection.profit_take_price_change_threshold_pct": _PENDING,
        "data_validation.anomaly_detection.reassessment_price_deviation_threshold_pct": _PENDING,
        "data_validation.anomaly_detection.dividend_yield_change_threshold_pts": _PENDING,
        "data_validation.anomaly_detection.eps_bps_dps_change_threshold_pct": _PENDING,
        "data_validation.consistency_validation.full_take_extreme_margin_pct": _PENDING,
        "data_validation.consistency_validation.reevaluation_vs_full_take_max_margin_pct": _PENDING,
        "data_validation.consistency_validation.min_reasons_for_full_take_on_gain_alone": _PENDING,
    },
    "evaluation": {
        "evaluation.version": _PENDING,
        "evaluation.severe_decline_after_buy_pct": _PENDING,
        "evaluation.exit_evaluation.decline_confirms_good_call_pct": _PENDING,
        "evaluation.exit_evaluation.rally_flags_too_early_or_too_sensitive_pct": _PENDING,
    },
    "holiday_calendar": {
        "holiday_calendar.recurring_market_closures.dates_mm_dd": _PENDING,
        "holiday_calendar.additional_closures.dates": _PENDING,
    },
    "stock_classification": {
        "stock_classification.version": _PENDING,
        "stock_classification.income.min_dividend_yield_pct": _PENDING,
        "stock_classification.income.max_payout_ratio_pct": _PENDING,
        "stock_classification.growth.min_consecutive_growth_quarters": _PENDING,
        "stock_classification.value.max_pbr": _PENDING,
        "stock_classification.value.max_per": _PENDING,
        "stock_classification.cyclical.industry_keywords": _PENDING,
        "stock_classification.defensive.industry_keywords": _PENDING,
        "stock_classification.turnaround.min_consecutive_improvement_quarters": _PENDING,
        "stock_classification.asset_play.max_pbr": _PENDING,
        "stock_classification.asset_play.min_equity_ratio_pct": _PENDING,
        "stock_classification.event_driven.disclosure_keywords": _PENDING,
        "stock_classification.dividend_growth.min_consecutive_dividend_increase_years": _PENDING,
        "stock_classification.dividend_growth.min_dividend_growth_pct": _PENDING,
        "stock_classification.quality.min_equity_ratio_pct": _PENDING,
        "stock_classification.quality.min_roe_pct": _PENDING,
        "stock_classification.quality.require_earnings_trend_non_decreasing": _PENDING,
    },
    "momentum": {
        "momentum.version": _PENDING,
        "momentum.moving_averages.windows": _PENDING,
        "momentum.moving_averages.slope_lookback_days": _PENDING,
        "momentum.high_low.high_window_days_short": _PENDING,
        "momentum.high_low.high_window_days_long": _PENDING,
        "momentum.high_low.drawdown_window_days": _PENDING,
        "momentum.volume.short_window_days": _PENDING,
        "momentum.volume.long_window_days": _PENDING,
        "momentum.rsi.period": _PENDING,
        "momentum.rsi.overbought_threshold": _PENDING,
        "momentum.rsi.oversold_threshold": _PENDING,
        "momentum.macd.fast_period": _PENDING,
        "momentum.macd.slow_period": _PENDING,
        "momentum.macd.signal_period": _PENDING,
        "momentum.trailing_stop.trailing_pct": _PENDING,
        "momentum.trend_classification.strong_trend_rsi_threshold": _PENDING,
        "momentum.sector_etf_map": _PENDING,
    },
    "confidence": {
        "confidence.version": _PENDING,
        "confidence.scoring.base_score": _PENDING,
        "confidence.scoring.penalty_stale_data": _PENDING,
        "confidence.scoring.penalty_low_primary_source_rate": _PENDING,
        "confidence.scoring.penalty_corporate_action_inconsistent": _PENDING,
        "confidence.scoring.penalty_financial_period_incomparable": _PENDING,
        "confidence.scoring.penalty_low_method_agreement": _PENDING,
        "confidence.scoring.penalty_missing_data": _PENDING,
        "confidence.scoring.penalty_untraced_one_time_factors": _PENDING,
        "confidence.scoring.penalty_cross_rule_disagreement": _PENDING,
        "confidence.scoring.penalty_financial_data_stale": _PENDING,
        "confidence.scoring.high_threshold": _PENDING,
        "confidence.scoring.medium_threshold": _PENDING,
        "confidence.max_data_freshness_days": _PENDING,
        "confidence.min_primary_source_rate": _PENDING,
        "confidence.high_confidence_disallow.min_business_days_to_earnings": _PENDING,
        "confidence.high_confidence_disallow.max_days_since_split_for_unconfirmed_adjustment": _PENDING,  # noqa: E501
        "confidence.high_confidence_disallow.max_fair_value_method_spread_ratio": _PENDING,
        "confidence.high_confidence_disallow.min_independent_evidence_groups_for_high": _PENDING,
        "confidence.judgment_safety_ladder.min_data_quality_score_for_strong_action": _PENDING,
        "confidence.judgment_safety_ladder.max_latest_earnings_age_days": _PENDING,
        "confidence.judgment_safety_ladder.min_business_days_to_earnings_for_strong_action": _PENDING,  # noqa: E501
    },
    "earnings_window": {
        "earnings_window.version": _PENDING,
        "earnings_window.approaching_window_business_days": _PENDING,
        "earnings_window.recently_reported_calendar_days": _PENDING,
        "earnings_window.profit_taking_suppression_business_days": _PENDING,
        "earnings_window.fiscal_period_reporting_lag_days": _PENDING,
        "earnings_window.maximum_data_reflection_wait_hours": _PENDING,
        "earnings_window.stale_earnings_relevance_days": _PENDING,
    },
    "portfolio_concentration": {
        "portfolio_concentration.version": _PENDING,
        "portfolio_concentration.single_stock_weight_threshold_pct": _PENDING,
    },
    "buy_decision": {
        "buy_decision.version": _PENDING,
        "buy_decision.score_thresholds.strong_buy": _PENDING,
        "buy_decision.score_thresholds.buy": _PENDING,
        "buy_decision.score_thresholds.small_entry": _PENDING,
        "buy_decision.score_thresholds.watch": _PENDING,
        "buy_decision.valuation_dispersion.low_max": _PENDING,
        "buy_decision.valuation_dispersion.medium_max": _PENDING,
        "buy_decision.valuation_dispersion.auto_buy_block": _PENDING,
        "buy_decision.valuation_dispersion.anchor_block": _PENDING,
        "buy_decision.earnings_window.block_buy_business_days": _PENDING,
        "buy_decision.earnings_window.add_margin_business_days": _PENDING,
        "buy_decision.earnings_window.added_margin": _PENDING,
        "buy_decision.margin_of_safety.confidence.high.entry": _PENDING,
        "buy_decision.margin_of_safety.confidence.high.standard": _PENDING,
        "buy_decision.margin_of_safety.confidence.high.strong": _PENDING,
        "buy_decision.margin_of_safety.confidence.medium.entry": _PENDING,
        "buy_decision.margin_of_safety.confidence.medium.standard": _PENDING,
        "buy_decision.margin_of_safety.confidence.medium.strong": _PENDING,
        "buy_decision.margin_of_safety.maximum_margin.entry": _PENDING,
        "buy_decision.margin_of_safety.maximum_margin.standard": _PENDING,
        "buy_decision.margin_of_safety.maximum_margin.strong": _PENDING,
        "buy_decision.margin_of_safety.minimum_margin_gap": _PENDING,
        "buy_decision.margin_of_safety.adjustment_multipliers.entry": _PENDING,
        "buy_decision.margin_of_safety.adjustment_multipliers.standard": _PENDING,
        "buy_decision.margin_of_safety.adjustment_multipliers.strong": _PENDING,
        "buy_decision.margin_of_safety.adjustments.earnings_within_3_business_days": _PENDING,
        "buy_decision.margin_of_safety.adjustments.earnings_within_7_business_days": _PENDING,
        "buy_decision.margin_of_safety.adjustments.high_valuation_dispersion": _PENDING,
        "buy_decision.margin_of_safety.adjustments.very_high_valuation_dispersion": _PENDING,
        "buy_decision.margin_of_safety.adjustments.industry_model_not_applied": _PENDING,
        "buy_decision.margin_of_safety.adjustments.cyclical_industry": _PENDING,
        "buy_decision.margin_of_safety.adjustments.small_cap_or_low_liquidity": _PENDING,
        "buy_decision.margin_of_safety.adjustments.volatile_earnings": _PENDING,
        "buy_decision.margin_of_safety.adjustments.temporary_earnings_boost_risk": _PENDING,
        "buy_decision.margin_of_safety.adjustments.major_customer_dependency": _PENDING,
        "buy_decision.margin_of_safety.adjustments.data_quality_warning": _PENDING,
        "buy_decision.undervaluation_category_caps.valuation_multiple": _PENDING,
        "buy_decision.undervaluation_category_caps.yield": _PENDING,
        "buy_decision.undervaluation_category_caps.fair_value": _PENDING,
        "buy_decision.undervaluation_category_caps.market_price_action": _PENDING,
        "buy_decision.near_buy.start_required_decline_pct": _PENDING,
        "buy_decision.near_buy.continue_required_decline_pct": _PENDING,
        "buy_decision.near_buy.min_company_quality_score": _PENDING,
        "buy_decision.near_buy.daily_max_notifications": _PENDING,
        "buy_decision.near_buy.max_stale_business_days": _PENDING,
    },
    "add_on": {
        "add_on.version": _PENDING,
        "add_on.enabled": _PENDING,
        "add_on.block_add_on_single_stock_ratio": _PENDING,
        "add_on.block_add_on_sector_ratio": _PENDING,
        "add_on.block_on_sell_signal": _PENDING,
        "add_on.require_holding_data_consistency": _PENDING,
        "add_on.block_add_on_on_odd_lot": _PENDING,
    },
    "watchlist_screening": {
        "watchlist_screening.enabled": _PENDING,
        "watchlist_screening.scheduled_run_enabled": _PENDING,
        "watchlist_screening.notification_enabled": _PENDING,
        "watchlist_screening.universe_failure_notification_enabled": _PENDING,
        "watchlist_screening.candidate_universe.provider": _PENDING,
        "watchlist_screening.candidate_universe.csv_path": _PENDING,
        "watchlist_screening.candidate_universe.jpx_listed_issues_url": _PENDING,
        "watchlist_screening.candidate_universe.jpx_400_weight_url": _PENDING,
        "watchlist_screening.candidate_universe.target_market_segments": _PENDING,
        "watchlist_screening.candidate_universe.listed_issues_max_stale_hours": _PENDING,
        "watchlist_screening.candidate_universe.jpx400_max_stale_hours": _PENDING,
        "watchlist_screening.screening_data_provider": _PENDING,
        "watchlist_screening.screening_policy": _PENDING,
        "watchlist_screening.max_watchlist_additions_per_run": _PENDING,
        "watchlist_screening.max_missing_fields": _PENDING,
        "watchlist_screening.thresholds.minimum_market_cap_yen": _PENDING,
        "watchlist_screening.thresholds.require_positive_operating_cash_flow": _PENDING,
        "watchlist_screening.thresholds.exclude_dividend_cut_announced": _PENDING,
        "watchlist_screening.thresholds.exclude_debt_excess": _PENDING,
        "watchlist_screening.thresholds.exclude_deficit": _PENDING,
        "watchlist_screening.thresholds.exclude_going_concern_doubt": _PENDING,
        "watchlist_screening.thresholds.exclude_etf": _PENDING,
        "watchlist_screening.thresholds.exclude_reit": _PENDING,
        "watchlist_screening.scoring.minimum_total_score": _PENDING,
        "watchlist_screening.scoring.dividend_yield.weight": _PENDING,
        "watchlist_screening.scoring.dividend_yield.zero_at_pct": _PENDING,
        "watchlist_screening.scoring.dividend_yield.full_at_pct": _PENDING,
        "watchlist_screening.scoring.equity_ratio.weight": _PENDING,
        "watchlist_screening.scoring.equity_ratio.zero_at_pct": _PENDING,
        "watchlist_screening.scoring.equity_ratio.full_at_pct": _PENDING,
        "watchlist_screening.scoring.payout_ratio.weight": _PENDING,
        "watchlist_screening.scoring.payout_ratio.healthy_min_pct": _PENDING,
        "watchlist_screening.scoring.payout_ratio.healthy_max_pct": _PENDING,
        "watchlist_screening.scoring.dividend_growth.weight": _PENDING,
        "watchlist_screening.scoring.dividend_growth.zero_at_years": _PENDING,
        "watchlist_screening.scoring.dividend_growth.full_at_years": _PENDING,
        "watchlist_screening.scoring.shareholder_benefit.weight": _PENDING,
        "watchlist_screening.scoring.shareholder_benefit.yield_full_at_pct": _PENDING,
        "watchlist_screening.scoring.shareholder_benefit.presence_only_score_ratio": _PENDING,
        "watchlist_screening.monitoring_score.base_score": _PENDING,
        "watchlist_screening.monitoring_score.additional_type_bonus": _PENDING,
        "watchlist_screening.monitoring_score.max_type_bonus": _PENDING,
        "watchlist_screening.monitoring_score.equity_ratio_bonus": _PENDING,
        "watchlist_screening.monitoring_score.positive_operating_cashflow_bonus": _PENDING,
        "watchlist_screening.monitoring_score.no_deficit_bonus": _PENDING,
        "watchlist_screening.monitoring_score.no_recent_dividend_cut_bonus": _PENDING,
        "watchlist_screening.monitoring_score.market_cap_bonus": _PENDING,
        "watchlist_screening.batch_processing_timeout_hours": _PENDING,
        "watchlist_screening.batch_record_ttl_hours": _PENDING,
        "watchlist_screening.candidate_progress_ttl_hours": _PENDING,
        "watchlist_screening.max_timeout_finalize_rows_per_run": _PENDING,
        "watchlist_screening.allow_partial_result_on_timeout": _PENDING,
        "watchlist_screening.high_throttle_rate_threshold_pct": _PENDING,
        "watchlist_screening.staged_rollout.candidate_limit": _PENDING,
        "watchlist_screening.staged_rollout.market_segment_filter": _PENDING,
        "watchlist_screening.max_scoring_field_missing_rate_pct": _PENDING,
        "watchlist_screening.finalizing_stuck_threshold_minutes": _PENDING,
        "watchlist_screening.max_finalize_retry_attempts": _PENDING,
        "watchlist_screening.data_cache.price_cache_ttl_hours": _PENDING,
        "watchlist_screening.data_cache.financial_cache_ttl_hours": _PENDING,
        "watchlist_screening.data_cache.negative_cache_ttl_minutes": _PENDING,
        "watchlist_screening.max_data_error_rate_pct": _PENDING,
        "watchlist_screening.max_not_found_rate_pct": _PENDING,
        "watchlist_screening.max_terminal_failure_rate_pct": _PENDING,
        "watchlist_screening.max_required_field_missing_rate_pct": _PENDING,
        "watchlist_screening.max_notification_retry_attempts": _PENDING,
        "watchlist_screening.stock_display_name.jpx_name_negative_cache_ttl_seconds": _PENDING,
        "watchlist_screening.rotation.enabled": _PENDING,
        "watchlist_screening.auto_removal.enabled": _PENDING,
        "watchlist_screening.auto_removal.minimum_age_days": _PENDING,
        "watchlist_screening.auto_removal.consecutive_not_qualified_required": _PENDING,
        "watchlist_screening.auto_removal.minimum_not_qualified_span_days": _PENDING,
        "watchlist_screening.auto_removal.stale_recheck_days": _PENDING,
        "watchlist_screening.auto_removal.maximum_unconfirmed_days": _PENDING,
        "watchlist_screening.auto_removal.readd_cooldown_days": _PENDING,
        "watchlist_screening.auto_removal.total_count_cap": _PENDING,
    },
    "holding_decision": {
        "holding_decision.version": _PENDING,
        "holding_decision.scoring_model_version": _PENDING,
        "holding_decision.company_quality_weights.financial_health_equity_ratio": _PENDING,
        "holding_decision.company_quality_weights.financial_health_debt_excess": _PENDING,
        "holding_decision.company_quality_weights.cash_generation_cf_income_ratio": _PENDING,
        "holding_decision.company_quality_weights.cash_generation_cf_streak": _PENDING,
        "holding_decision.company_quality_weights.profitability_roe": _PENDING,
        "holding_decision.company_quality_weights.profitability_eps_stability": _PENDING,
        "holding_decision.company_quality_weights.stability_operating_income": _PENDING,
        "holding_decision.company_quality_weights.stability_deficit": _PENDING,
        "holding_decision.company_quality_weights.governance_going_concern": _PENDING,
        "holding_decision.company_quality_weights.governance_listing_risk": _PENDING,
        "holding_decision.company_quality_score_thresholds.equity_ratio_pct.zero_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.equity_ratio_pct.full_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.cf_income_ratio.zero_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.cf_income_ratio.full_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.cf_streak_quarters.zero_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.cf_streak_quarters.full_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.roe.zero_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.roe.full_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.cv_based_stability.zero_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.cv_based_stability.full_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.profit_quarter_ratio.zero_at": _PENDING,
        "holding_decision.company_quality_score_thresholds.profit_quarter_ratio.full_at": _PENDING,
        "holding_decision.investment_thesis_weights.dividend_policy": _PENDING,
        "holding_decision.investment_thesis_weights.total_yield": _PENDING,
        "holding_decision.investment_thesis_weights.benefit_condition": _PENDING,
        "holding_decision.investment_thesis_weights.profit_cf_premise": _PENDING,
        "holding_decision.investment_thesis_weights.financial_premise": _PENDING,
        "holding_decision.investment_thesis_weights.custom_conditions": _PENDING,
        "holding_decision.judgment_category_thresholds.strong_hold_min": _PENDING,
        "holding_decision.judgment_category_thresholds.hold_min": _PENDING,
        "holding_decision.judgment_category_thresholds.caution_min": _PENDING,
        "holding_decision.judgment_category_thresholds.partial_sell_consideration_min": _PENDING,
        "holding_decision.judgment_category_thresholds.sell_watch_min": _PENDING,
        "holding_decision.judgment_category_thresholds.sell_consideration_min": _PENDING,
        "holding_decision.notify_below_score": _PENDING,
        "holding_decision.hard_gate.score_cap": _PENDING,
        "holding_decision.coverage_thresholds.overall_minimum": _PENDING,
        "holding_decision.coverage_thresholds.company_quality_minimum": _PENDING,
        "holding_decision.coverage_thresholds.investment_thesis_minimum": _PENDING,
        "holding_decision.coverage_thresholds.risk_deduction_block_minimum": _PENDING,
        "holding_decision.coverage_thresholds.risk_deduction_confidence_minimum": _PENDING,
        "holding_decision.confidence_thresholds.high_minimum": _PENDING,
        "holding_decision.confidence_thresholds.medium_minimum": _PENDING,
        "holding_decision.confidence_thresholds.low_minimum": _PENDING,
        "holding_decision.renotification.renotify_score_deterioration": _PENDING,
        "holding_decision.renotification.renotify_on_decision_change": _PENDING,
        "holding_decision.renotification.renotify_on_new_hard_gate": _PENDING,
        "holding_decision.renotification.renotify_after_earnings": _PENDING,
        "holding_decision.renotification.renotify_on_sell_price_change_pct": _PENDING,
        "holding_decision.fresh_within_days": _PENDING,
        "holding_decision.stale_after_days": _PENDING,
        "holding_decision.baseline_activation_max_retries": _PENDING,
        "holding_decision.top_positive_reasons_count": _PENDING,
        "holding_decision.top_negative_reasons_count": _PENDING,
        "holding_decision.runtime_config_cache_ttl_seconds": _PENDING,
        "holding_decision.investment_thesis_collapse_threshold": _PENDING,
    },
    "holding_decision_risk": {
        "holding_decision_risk.version": _PENDING,
        "holding_decision_risk.category_caps.business_cashflow_deterioration": _PENDING,
        "holding_decision_risk.category_caps.shareholder_return_deterioration": _PENDING,
        "holding_decision_risk.category_caps.financial_crisis": _PENDING,
        "holding_decision_risk.category_caps.governance_and_listing_risk": _PENDING,
        "holding_decision_risk.category_caps.structural_change": _PENDING,
        "holding_decision_risk.factors.persistence_single_occurrence": _PENDING,
        "holding_decision_risk.factors.persistence_two_periods": _PENDING,
        "holding_decision_risk.factors.persistence_structural": _PENDING,
        "holding_decision_risk.factors.confidence_primary_source_confirmed": _PENDING,
        "holding_decision_risk.factors.confidence_secondary_source_only": _PENDING,
        "holding_decision_risk.signals{}.base_points": _PENDING,
        "holding_decision_risk.signals{}.category": _PENDING,
        "holding_decision_risk.signals{}.hard_gate_excluded": _PENDING,
    },
    "holding_decision_ratio": {
        "holding_decision_ratio.version": _PENDING,
        "holding_decision_ratio.clamp.ratio_clamp_min": _PENDING,
        "holding_decision_ratio.clamp.ratio_clamp_max": _PENDING,
        "holding_decision_ratio.clamp.roe_clamp_min": _PENDING,
        "holding_decision_ratio.clamp.roe_clamp_max": _PENDING,
        "holding_decision_ratio.min_operating_income_absolute_yen": _PENDING,
        "holding_decision_ratio.min_mean_for_cv_yen": _PENDING,
        "holding_decision_ratio.outlier_clip_zscore": _PENDING,
        "holding_decision_ratio.min_periods_for_stability_score": _PENDING,
    },
    "investment_thesis_template": {
        "investment_thesis_template.version": _PENDING,
        "investment_thesis_template.min_total_yield_pct": _PENDING,
        "investment_thesis_template.dividend_cut_tolerance": _PENDING,
        "investment_thesis_template.require_positive_operating_cashflow_trend": _PENDING,
    },
    "industry_scoring_policy": {
        "industry_scoring_policy.version": _PENDING,
        "industry_scoring_policy.financial_industry_policy.financial_model_version": _PENDING,
        "industry_scoring_policy.financial_industry_policy.supported_financial_categories": _PENDING,  # noqa: E501
        "industry_scoring_policy.financial_industry_policy.categories{}.deferred": _PENDING,
    },
    "review_improvement": {
        "review_improvement.version": _PENDING,
        "review_improvement.evaluation_horizon_days": _PENDING,
        "review_improvement.weekly_review_enabled": _PENDING,
        "review_improvement.issue_creation_enabled": _PENDING,
        "review_improvement.history_weeks_for_comparison": _PENDING,
        "review_improvement.github_issue_claim_timeout_minutes": _PENDING,
        "review_improvement.min_sample_count": _PENDING,
        "review_improvement.min_success_rate_pct": _PENDING,
        "review_improvement.min_average_excess_return_pct": _PENDING,
        "review_improvement.success_rate_drop_threshold_points": _PENDING,
        "review_improvement.critical_success_rate_drop_threshold_points": _PENDING,
        "review_improvement.critical_average_excess_return_pct": _PENDING,
        "review_improvement.consecutive_bad_weeks_for_issue": _PENDING,
        "review_improvement.issue_labels": _PENDING,
    },
    "decision_evaluation": {
        "decision_evaluation.horizons_business_days": _PENDING,
    },
    "historical_valuation": {
        "historical_valuation.model_version": _PENDING,
        "historical_valuation.min_data_points_required": _PENDING,
        "historical_valuation.per_weight": _PENDING,
        "historical_valuation.pbr_weight": _PENDING,
        "historical_valuation.outlier_detection_min_data_points": _PENDING,
        "historical_valuation.outlier_mad_threshold": _PENDING,
        "historical_valuation.per_absolute_min": _PENDING,
        "historical_valuation.per_absolute_max": _PENDING,
        "historical_valuation.pbr_absolute_min": _PENDING,
        "historical_valuation.pbr_absolute_max": _PENDING,
        "historical_valuation.full_confidence_data_points": _PENDING,
        "historical_valuation.coverage_high_threshold": _PENDING,
        "historical_valuation.coverage_medium_threshold": _PENDING,
        "historical_valuation.category_thresholds.very_cheap": _PENDING,
        "historical_valuation.category_thresholds.cheap": _PENDING,
        "historical_valuation.category_thresholds.expensive": _PENDING,
        "historical_valuation.category_thresholds.very_expensive": _PENDING,
    },
    "timing_score": {
        "timing_score.model_version": _PENDING,
        "timing_score.trend_quality_weight": _PENDING,
        "timing_score.price_vs_ma20_weight": _PENDING,
        "timing_score.price_vs_ma60_weight": _PENDING,
        "timing_score.rsi_weight": _PENDING,
        "timing_score.macd_weight": _PENDING,
        "timing_score.drawdown_weight": _PENDING,
        "timing_score.volume_weight": _PENDING,
        "timing_score.trend_slope_full_scale_pct": _PENDING,
        "timing_score.rsi_oversold_boundary": _PENDING,
        "timing_score.rsi_neutral_boundary": _PENDING,
        "timing_score.rsi_sweet_spot_boundary": _PENDING,
        "timing_score.rsi_caution_boundary": _PENDING,
        "timing_score.rsi_overheat_boundary": _PENDING,
        "timing_score.drawdown_near_high_pct": _PENDING,
        "timing_score.drawdown_pullback_pct": _PENDING,
        "timing_score.drawdown_neutral_pct": _PENDING,
        "timing_score.ma20_breakdown_pct": _PENDING,
        "timing_score.ma20_pullback_low_pct": _PENDING,
        "timing_score.ma20_near_high_pct": _PENDING,
        "timing_score.ma20_overheat_pct": _PENDING,
        "timing_score.ma60_breakdown_pct": _PENDING,
        "timing_score.ma60_pullback_low_pct": _PENDING,
        "timing_score.ma60_near_high_pct": _PENDING,
        "timing_score.ma60_overheat_pct": _PENDING,
        "timing_score.volume_low_threshold": _PENDING,
        "timing_score.volume_moderate_low": _PENDING,
        "timing_score.volume_moderate_high": _PENDING,
        "timing_score.volume_extreme_threshold": _PENDING,
        "timing_score.overheat_five_day_return_pct_threshold": _PENDING,
        "timing_score.overheat_rsi_threshold": _PENDING,
        "timing_score.overheat_drawdown_pct_threshold": _PENDING,
        "timing_score.overheat_penalty_points": _PENDING,
        "timing_score.min_coverage_required": _PENDING,
        "timing_score.coverage_high_threshold": _PENDING,
        "timing_score.coverage_medium_threshold": _PENDING,
        "timing_score.category_thresholds.strong_tailwind": _PENDING,
        "timing_score.category_thresholds.tailwind": _PENDING,
        "timing_score.category_thresholds.headwind": _PENDING,
        "timing_score.category_thresholds.strong_headwind": _PENDING,
    },
    "earnings_surprise": {
        "earnings_surprise.model_version": _PENDING,
        "earnings_surprise.analyst_consensus_weight": _PENDING,
        "earnings_surprise.analyst_consensus_strong_negative_pct": _PENDING,
        "earnings_surprise.analyst_consensus_negative_pct": _PENDING,
        "earnings_surprise.analyst_consensus_positive_pct": _PENDING,
        "earnings_surprise.analyst_consensus_strong_positive_pct": _PENDING,
        "earnings_surprise.min_coverage_required": _PENDING,
        "earnings_surprise.coverage_high_threshold": _PENDING,
        "earnings_surprise.coverage_medium_threshold": _PENDING,
        "earnings_surprise.category_thresholds.strong_positive": _PENDING,
        "earnings_surprise.category_thresholds.positive": _PENDING,
        "earnings_surprise.category_thresholds.negative": _PENDING,
        "earnings_surprise.category_thresholds.strong_negative": _PENDING,
    },
    "earnings_trend": {
        "earnings_trend.model_version": _PENDING,
        "earnings_trend.operating_income_trend_weight": _PENDING,
        "earnings_trend.operating_cashflow_trend_weight": _PENDING,
        "earnings_trend.dividend_direction_weight": _PENDING,
        "earnings_trend.acceleration_weight": _PENDING,
        "earnings_trend.trend_strong_decline_pct": _PENDING,
        "earnings_trend.trend_decline_pct": _PENDING,
        "earnings_trend.trend_improve_pct": _PENDING,
        "earnings_trend.trend_strong_improve_pct": _PENDING,
        "earnings_trend.acceleration_full_scale_pct": _PENDING,
        "earnings_trend.dividend_actual_cut_score": _PENDING,
        "earnings_trend.dividend_forecast_cut_score": _PENDING,
        "earnings_trend.dividend_maintained_score": _PENDING,
        "earnings_trend.dividend_increase_score": _PENDING,
        "earnings_trend.min_coverage_required": _PENDING,
        "earnings_trend.coverage_high_threshold": _PENDING,
        "earnings_trend.coverage_medium_threshold": _PENDING,
        "earnings_trend.category_thresholds.strong_improving": _PENDING,
        "earnings_trend.category_thresholds.improving": _PENDING,
        "earnings_trend.category_thresholds.deteriorating": _PENDING,
        "earnings_trend.category_thresholds.strong_deteriorating": _PENDING,
    },
    "entry_exit_price": {
        "entry_exit_price.entry.model_version": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.high.max": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.high.starter": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.high.preferred": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.high.strong": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.medium.max": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.medium.starter": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.medium.preferred": _PENDING,
        "entry_exit_price.entry.margin_by_confidence_fraction.medium.strong": _PENDING,
        "entry_exit_price.entry.historical_valuation_margin_adjustment_fraction.historically_very_cheap": _PENDING,  # noqa: E501
        "entry_exit_price.entry.historical_valuation_margin_adjustment_fraction.cheap": _PENDING,
        "entry_exit_price.entry.historical_valuation_margin_adjustment_fraction.normal": _PENDING,
        "entry_exit_price.entry.historical_valuation_margin_adjustment_fraction.expensive": _PENDING,  # noqa: E501
        "entry_exit_price.entry.historical_valuation_margin_adjustment_fraction.very_expensive": _PENDING,  # noqa: E501
        "entry_exit_price.entry.timing_nudge_strength_fraction.strong_tailwind": _PENDING,
        "entry_exit_price.entry.timing_nudge_strength_fraction.tailwind": _PENDING,
        "entry_exit_price.entry.timing_nudge_strength_fraction.neutral": _PENDING,
        "entry_exit_price.entry.timing_nudge_strength_fraction.headwind": _PENDING,
        "entry_exit_price.entry.timing_nudge_strength_fraction.strong_headwind": _PENDING,
        "entry_exit_price.entry.min_price_gap_fraction": _PENDING,
        "entry_exit_price.entry.historical_valuation_overlay_weight": _PENDING,
        "entry_exit_price.entry.timing_overlay_weight": _PENDING,
        "entry_exit_price.entry.technical_ma_overlay_weight": _PENDING,
        "entry_exit_price.entry.min_coverage_required": _PENDING,
        "entry_exit_price.entry.coverage_high_threshold": _PENDING,
        "entry_exit_price.entry.coverage_medium_threshold": _PENDING,
        "entry_exit_price.exit.model_version": _PENDING,
        "entry_exit_price.exit.historical_valuation_adjustment_fraction.historically_very_cheap": _PENDING,  # noqa: E501
        "entry_exit_price.exit.historical_valuation_adjustment_fraction.cheap": _PENDING,
        "entry_exit_price.exit.historical_valuation_adjustment_fraction.normal": _PENDING,
        "entry_exit_price.exit.historical_valuation_adjustment_fraction.expensive": _PENDING,
        "entry_exit_price.exit.historical_valuation_adjustment_fraction.very_expensive": _PENDING,
        "entry_exit_price.exit.timing_adjustment_fraction.strong_tailwind": _PENDING,
        "entry_exit_price.exit.timing_adjustment_fraction.tailwind": _PENDING,
        "entry_exit_price.exit.timing_adjustment_fraction.neutral": _PENDING,
        "entry_exit_price.exit.timing_adjustment_fraction.headwind": _PENDING,
        "entry_exit_price.exit.timing_adjustment_fraction.strong_headwind": _PENDING,
        "entry_exit_price.exit.partial_zone_width_fraction": _PENDING,
        "entry_exit_price.exit.min_price_gap_fraction": _PENDING,
        "entry_exit_price.exit.loss_tolerance_fraction": _PENDING,
        "entry_exit_price.exit.review_return_threshold_fraction": _PENDING,
        "entry_exit_price.exit.historical_valuation_overlay_weight": _PENDING,
        "entry_exit_price.exit.timing_overlay_weight": _PENDING,
        "entry_exit_price.exit.min_coverage_required": _PENDING,
        "entry_exit_price.exit.coverage_high_threshold": _PENDING,
        "entry_exit_price.exit.coverage_medium_threshold": _PENDING,
    },
    "market_sector_environment": {
        "market_sector_environment.market.model_version": _PENDING,
        "market_sector_environment.market.component_weights.trend_structure": _PENDING,
        "market_sector_environment.market.component_weights.medium_term_return": _PENDING,
        "market_sector_environment.market.component_weights.drawdown": _PENDING,
        "market_sector_environment.market.trend_classification_score.strong_uptrend": _PENDING,
        "market_sector_environment.market.trend_classification_score.uptrend": _PENDING,
        "market_sector_environment.market.trend_classification_score.neutral": _PENDING,
        "market_sector_environment.market.trend_classification_score.downtrend": _PENDING,
        "market_sector_environment.market.trend_classification_score.strong_downtrend": _PENDING,
        "market_sector_environment.market.ma_slope_lookback_days": _PENDING,
        "market_sector_environment.market.return_score_scale_pct": _PENDING,
        "market_sector_environment.market.drawdown_window_days": _PENDING,
        "market_sector_environment.market.drawdown_neutral_threshold_pct": _PENDING,
        "market_sector_environment.market.drawdown_scale_pct": _PENDING,
        "market_sector_environment.market.min_bars_ma60": _PENDING,
        "market_sector_environment.market.min_bars_return_60d": _PENDING,
        "market_sector_environment.market.max_bar_staleness_business_days": _PENDING,
        "market_sector_environment.market.min_coverage_required": _PENDING,
        "market_sector_environment.market.coverage_high_threshold": _PENDING,
        "market_sector_environment.market.coverage_medium_threshold": _PENDING,
        "market_sector_environment.market.category_thresholds.strong_tailwind": _PENDING,
        "market_sector_environment.market.category_thresholds.tailwind": _PENDING,
        "market_sector_environment.market.category_thresholds.headwind": _PENDING,
        "market_sector_environment.market.category_thresholds.strong_headwind": _PENDING,
        "market_sector_environment.sector.model_version": _PENDING,
        "market_sector_environment.sector.component_weights.trend_structure": _PENDING,
        "market_sector_environment.sector.component_weights.medium_term_return": _PENDING,
        "market_sector_environment.sector.component_weights.relative_strength": _PENDING,
        "market_sector_environment.sector.trend_classification_score.strong_uptrend": _PENDING,
        "market_sector_environment.sector.trend_classification_score.uptrend": _PENDING,
        "market_sector_environment.sector.trend_classification_score.neutral": _PENDING,
        "market_sector_environment.sector.trend_classification_score.downtrend": _PENDING,
        "market_sector_environment.sector.trend_classification_score.strong_downtrend": _PENDING,
        "market_sector_environment.sector.ma_slope_lookback_days": _PENDING,
        "market_sector_environment.sector.return_score_scale_pct": _PENDING,
        "market_sector_environment.sector.relative_strength_scale_pct": _PENDING,
        "market_sector_environment.sector.min_bars_return_60d": _PENDING,
        "market_sector_environment.sector.max_bar_staleness_business_days": _PENDING,
        "market_sector_environment.sector.min_coverage_required": _PENDING,
        "market_sector_environment.sector.coverage_high_threshold": _PENDING,
        "market_sector_environment.sector.coverage_medium_threshold": _PENDING,
        "market_sector_environment.sector.category_thresholds.strong_tailwind": _PENDING,
        "market_sector_environment.sector.category_thresholds.tailwind": _PENDING,
        "market_sector_environment.sector.category_thresholds.headwind": _PENDING,
        "market_sector_environment.sector.category_thresholds.strong_headwind": _PENDING,
        "market_sector_environment.environment.model_version": _PENDING,
        "market_sector_environment.environment.composite_weights.market": _PENDING,
        "market_sector_environment.environment.composite_weights.sector": _PENDING,
        "market_sector_environment.environment.sector_missing_confidence_cap": _PENDING,
        "market_sector_environment.environment.min_coverage_required": _PENDING,
        "market_sector_environment.environment.coverage_high_threshold": _PENDING,
        "market_sector_environment.environment.coverage_medium_threshold": _PENDING,
        "market_sector_environment.environment.category_thresholds.strong_tailwind": _PENDING,
        "market_sector_environment.environment.category_thresholds.tailwind": _PENDING,
        "market_sector_environment.environment.category_thresholds.headwind": _PENDING,
        "market_sector_environment.environment.category_thresholds.strong_headwind": _PENDING,
    },
    "shareholder_return_policies": {
        "shareholder_return_policies.version": _PENDING,
        "shareholder_return_policies.policies[].stock_code": _PENDING,
        "shareholder_return_policies.policies[].policy_type": _PENDING,
        "shareholder_return_policies.policies[].status": _PENDING,
        "shareholder_return_policies.policies[].source_type": _PENDING,
        "shareholder_return_policies.policies[].source_reference": _PENDING,
        "shareholder_return_policies.policies[].source_date": _PENDING,
        "shareholder_return_policies.policies[].evidence_text": _PENDING,
        "shareholder_return_policies.policies[].checked_at": _PENDING,
    },
    "incident_notification": {
        "incident_notification.version": _PENDING,
        "incident_notification.dedup_window_minutes": _PENDING,
        "incident_notification.claim_stale_minutes": _PENDING,
        "incident_notification.issue_creation_enabled": _PENDING,
        "incident_notification.github_issue_claim_timeout_minutes": _PENDING,
        "incident_notification.issue_labels": _PENDING,
    },
}

OUTSIDE_FILE_LEAVES: Final[Mapping[str, Mapping[str, Registration]]] = {
    "allocation_policy.yaml": {
        "version": _PENDING,
        "policy_id": _PENDING,
        "comparison_key": _PENDING,
        "min_raer_to_allocate": _PENDING,
        "max_single_stock_amount": _PENDING,
        "max_single_stock_ratio": _PENDING,
        "max_sector_ratio": _PENDING,
        "max_high_risk_ratio": _PENDING,
        "high_risk_flags": _PENDING,
        "tier_quantity_caps.ENTRY": _PENDING,
        "tier_quantity_caps.STANDARD": _PENDING,
        "tier_quantity_caps.STRONG": _PENDING,
        "unknown_price_tier_as": _PENDING,
    },
    "allocation_shadow.yaml": {
        "version": _PENDING,
        "mode": _PENDING,
        "min_remaining_seconds": _PENDING,
        "time_limit_seconds": _PENDING,
        "io_timeout_seconds": _PENDING,
    },
    "incident_issue_limits.yaml": {
        "version": _PENDING,
        "new_issue_min_interval_minutes": _PENDING,
        "new_issue_limit_per_fingerprint": _PENDING,
        "new_issue_limit_global": _PENDING,
        "auto_stop_denied_threshold": _PENDING,
    },
    "judgment_safety_shadow.yaml": {
        "version": _PENDING,
        "mode": _PENDING,
        "g3_required_inputs": _PENDING,
    },
    "raer_coefficients.yaml": {
        "version": _PENDING,
        "model_version": _PENDING,
        "fv_confidence_factor.HIGH": _PENDING,
        "fv_confidence_factor.MEDIUM": _PENDING,
        "fv_confidence_factor.LOW": _PENDING,
        "quality.deduction_max": _PENDING,
        "quality.max_score": _PENDING,
        "risk_deductions.earnings_within_3_business_days": _PENDING,
        "risk_deductions.earnings_within_7_business_days": _PENDING,
        "risk_deductions.cyclical_industry": _PENDING,
        "risk_deductions.major_customer_dependency": _PENDING,
        "risk_deductions.temporary_earnings_boost_risk": _PENDING,
        "risk_deductions.small_cap_or_low_liquidity": _PENDING,
        "risk_deduction_cap": _PENDING,
        "trend_deduction_scale": _PENDING,
        "min_applied_axes": _PENDING,
        "required_axes": _PENDING,
    },
    "rotation_observation.yaml": {
        "version": _PENDING,
        "mode": _PENDING,
    },
    "valuation_confidence_shadow.yaml": {
        "version": _PENDING,
        "mode": _PENDING,
    },
}

DICT_KEYS: Final[Mapping[str, frozenset[str]]] = {
    "valuation.fair_value_methods.method_weights": frozenset(
        {
            "dcf",
            "historical_range",
            "pbr",
            "per",
            "target_yield",
        }
    ),
    "sell.rules": frozenset(
        {
            "accounting_problem",
            "balance_sheet_insolvency",
            "continuous_operating_cashflow_decline",
            "continuous_operating_income_decline",
            "dividend_cut",
            "dividend_omission",
            "financial_health_severe_deterioration",
            "interest_bearing_debt_surge",
            "investment_premise_broken",
            "large_earnings_guidance_downgrade",
            "listing_maintenance_risk",
            "long_term_holding_condition_unfavorable_change",
            "major_scandal",
            "regulatory_capital_breach",
            "shareholder_benefit_abolished",
            "shareholder_benefit_major_downgrade",
            "unfavorable_dividend_policy_change",
        }
    ),
    "schedule.jobs": frozenset(
        {
            "daily_buy_candidates_analysis",
            "daily_holdings_watchlist_analysis",
            "disclosure_check",
            "monthly_review",
            "point_in_time_evaluation",
            "quarterly_logic_review",
            "weekly_review",
        }
    ),
    "schedule.evaluation_horizons_business_days": frozenset(
        {
            "BUY",
            "FULL_PROFIT_TAKE",
            "HOLD",
            "PARTIAL_PROFIT_TAKE",
            "SELL",
            "URGENT_REVIEW",
            "WATCH_BUY",
            "all_types_common",
        }
    ),
    "momentum.sector_etf_map": frozenset(
        {
            "Advertising Agencies",
            "Agricultural Inputs",
            "Airlines",
            "Airports & Air Services",
            "Aluminum",
            "Apparel Retail",
            "Asset Management",
            "Auto Manufacturers",
            "Auto Parts",
            "Banks - Diversified",
            "Banks - Regional",
            "Beverages-Brewers",
            "Beverages-Non-Alcoholic",
            "Beverages-Wineries & Distilleries",
            "Biotechnology",
            "Broadcasting",
            "Building Materials",
            "Building Products & Equipment",
            "Business Equipment & Supplies",
            "Capital Markets",
            "Chemicals",
            "Coking Coal",
            "Communication Equipment",
            "Computer Hardware",
            "Confectioners",
            "Consulting Services",
            "Consumer Electronics",
            "Copper",
            "Credit Services",
            "Department Stores",
            "Discount Stores",
            "Drug Manufacturers - General",
            "Drug Manufacturers - Specialty & Generic",
            "Education & Training Services",
            "Electrical Equipment & Parts",
            "Electronic Components",
            "Electronic Gaming & Multimedia",
            "Electronics & Computer Distribution",
            "Engineering & Construction",
            "Entertainment",
            "Farm & Heavy Construction Machinery",
            "Farm Products",
            "Financial Conglomerates",
            "Food Distribution",
            "Grocery Stores",
            "Health Information Services",
            "Home Improvement Retail",
            "Industrial Distribution",
            "Information Technology Services",
            "Insurance - Diversified",
            "Insurance - Life",
            "Insurance - Property & Casualty",
            "Insurance Brokers",
            "Integrated Freight & Logistics",
            "Internet Content & Information",
            "Internet Retail",
            "Leisure",
            "Marine Shipping",
            "Medical Devices",
            "Medical Distribution",
            "Medical Instruments & Supplies",
            "Metal Fabrication",
            "Mortgage Finance",
            "Oil & Gas E&P",
            "Oil & Gas Equipment & Services",
            "Oil & Gas Integrated",
            "Oil & Gas Refining & Marketing",
            "Other Industrial Metals & Mining",
            "Other Precious Metals & Mining",
            "Packaged Foods",
            "Packaging & Containers",
            "Paper & Paper Products",
            "Personal Services",
            "Pharmaceutical Retailers",
            "Publishing",
            "Railroads",
            "Real Estate - Development",
            "Real Estate - Diversified",
            "Real Estate Services",
            "Residential Construction",
            "Scientific & Technical Instruments",
            "Security & Protection Services",
            "Semiconductor Equipment & Materials",
            "Semiconductors",
            "Software - Application",
            "Software - Infrastructure",
            "Specialty Business Services",
            "Specialty Chemicals",
            "Specialty Industrial Machinery",
            "Specialty Retail",
            "Staffing & Employment Services",
            "Steel",
            "Telecom Services",
            "Textile Manufacturing",
            "Thermal Coal",
            "Tools & Accessories",
            "Trucking",
            "Utilities - Diversified",
            "Utilities - Independent Power Producers",
            "Utilities - Regulated Electric",
            "Utilities - Regulated Gas",
            "Utilities - Renewable",
        }
    ),
    "holding_decision_risk.signals": frozenset(
        {
            "accounting_problem",
            "balance_sheet_insolvency",
            "continuous_operating_cashflow_decline",
            "continuous_operating_income_decline",
            "dividend_cut",
            "dividend_omission",
            "financial_health_severe_deterioration",
            "interest_bearing_debt_surge",
            "investment_premise_broken",
            "large_earnings_guidance_downgrade",
            "listing_maintenance_risk",
            "long_term_holding_condition_unfavorable_change",
            "major_scandal",
            "shareholder_benefit_abolished",
            "shareholder_benefit_major_downgrade",
            "unfavorable_dividend_policy_change",
        }
    ),
    "industry_scoring_policy.financial_industry_policy.categories": frozenset(
        {
            "BANKING",
            "INSURANCE",
            "OTHER_FINANCIAL",
            "SECURITIES",
        }
    ),
    "review_improvement.min_sample_count": frozenset(
        {
            "BUY",
            "FULL_PROFIT_TAKE",
            "HOLD",
            "PARTIAL_PROFIT_TAKE",
            "SELL",
            "URGENT_REVIEW",
            "WATCH_BUY",
            "default",
        }
    ),
    "review_improvement.min_success_rate_pct": frozenset(
        {
            "BUY",
            "FULL_PROFIT_TAKE",
            "HOLD",
            "PARTIAL_PROFIT_TAKE",
            "REVIEW",
            "SELL",
            "URGENT_REVIEW",
            "WATCH",
            "WATCH_BUY",
        }
    ),
}

CONFIG_FILES: Final[Mapping[str, FileRegistration]] = {
    "add_on_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "allocation_policy.yaml": FileRegistration(read_by_load_config=False, registration=_PENDING),
    "allocation_shadow.yaml": FileRegistration(read_by_load_config=False, registration=_PENDING),
    "buy_decision_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "confidence_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "data_validation_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "decision_evaluation.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "earnings_surprise_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "earnings_trend_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "earnings_window_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "entry_exit_price_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "evaluation_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "historical_valuation_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "holding_decision_ratio_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "holding_decision_risk_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "holding_decision_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "holiday_calendar.json": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "incident_issue_limits.yaml": FileRegistration(
        read_by_load_config=False, registration=_PENDING
    ),
    "incident_notification.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "industry_scoring_policy.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "investment_thesis_template.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "judgment_safety_shadow.yaml": FileRegistration(
        read_by_load_config=False, registration=_PENDING
    ),
    "market_sector_environment_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "momentum_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "notification_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "portfolio_concentration_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "profit_taking_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "raer_coefficients.yaml": FileRegistration(read_by_load_config=False, registration=_PENDING),
    "review_improvement.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "rotation_observation.yaml": FileRegistration(read_by_load_config=False, registration=_PENDING),
    "schedule.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "scoring_weights.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "screening_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "sell_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "shareholder_return_policies.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "stock_classification_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
    "timing_score_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "valuation_confidence_shadow.yaml": FileRegistration(
        read_by_load_config=False, registration=_PENDING
    ),
    "valuation_rules.yaml": FileRegistration(read_by_load_config=True, registration=_PENDING),
    "watchlist_screening_rules.yaml": FileRegistration(
        read_by_load_config=True, registration=_PENDING
    ),
}
