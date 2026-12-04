"""Issue #26: 推奨1件の異常で、残りの推奨の評価が毎日止まる不具合の修正。

背景: 本番の評価(evaluation Lambda)は 2026-11-04 から平日は毎日、ある推奨 1 件の評価で
`decimal.DivisionByZero` を出して止まっていた(買付の標準価格が 0 の推奨。#24 の調査)。
評価は古い順に処理するため、その推奨より後ろの推奨は毎日評価されなかった。

固定する契約(設計 = #26 issuecomment-7402367362。MANAGER の確認 = 7402433410。
USER 決定 = 7402728946):

1. 買付の標準価格が 0 以下なら、`buy_price_based_return_pct` だけ None にし、
   評価の記録は保存する。
2. 推奨時点の株価が 0 以下なら、株価を取りに行く前に理由付きで飛ばし、保存しない(件数を数える)。
3. 推奨1件の予期しない例外は受け止め、後ろの推奨の評価を続ける(件数を数える)。
4. WARNING には推奨の識別子と例外の型名だけを出す(銘柄コード・例外の本文・金額を出さない)。
5. handler は、失敗が1件以上なら、監査の記録の**後**に例外を出す(Errors alarm を保つ)。
6. 再実行(非同期の再試行に相当)で、保存は増えない。
7. CLI(`jstock evaluation run`)は失敗の件数を表示し、1件以上なら終了コード 1。

実装で設計から変えた 2 点(既存の契約を保つため。PR に記録する):
- 件数は `EvaluationRunOutcome` に置き、`EvaluationRunSummary` には足さない(summary は全項目を
  監査の記録へ残す契約〔#113〕があり、監査の記録は変えないため)。
- 株価の取得の失敗(provider の障害)は受け止めず、今までどおり run から外へ出す
  (#59 Phase B2 の契約。障害中に推奨ごとに provider を呼び続けない)。

識別子・価格は架空。銘柄コードは mock の株価がある値(テスト用の fixture)を使う。
"""

from __future__ import annotations

import datetime as dt
import logging
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from jstock_advisor.cli import evaluation as evaluation_cli
from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.business_calendar import BusinessCalendar
from jstock_advisor.domain.entities.common import BuyPriceLevels, PriceWithRationale
from jstock_advisor.domain.entities.enums import ConfidenceLevel, RecommendationType
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.infrastructure.local_repository.evaluation_repository import (
    EvaluationResultRepository,
)
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    RecommendationRepository,
)
from jstock_advisor.lambda_handlers import evaluation_handler
from jstock_advisor.providers.market_data.mock_impl import MockMarketDataProvider
from jstock_advisor.services.recommendation_evaluation_service import (
    EvaluationRunOutcome,
    EvaluationRunSummary,
    RecommendationEvaluationService,
)
from tests.factories import build_recommendation

# 値は架空。銘柄コードは mock の株価がある値を使い、WARNING に出ないことの検査にも使う。
_STOCK_CODE = "2914"
_NOW = dt.datetime(2024, 3, 1, tzinfo=dt.UTC)
_OLDER = dt.datetime(2024, 1, 4, tzinfo=dt.UTC)
_NEWER = dt.datetime(2024, 1, 5, tzinfo=dt.UTC)
_SERVICE_LOGGER = "jstock_advisor.services.recommendation_evaluation_service"


@pytest.fixture
def config() -> AppConfig:
    return load_config()


@pytest.fixture
def calendar(config: AppConfig) -> BusinessCalendar:
    return BusinessCalendar.from_config(config.holiday_calendar)


def _rec(
    recommendation_id: str,
    recommended_at: dt.datetime,
    *,
    standard_price: Decimal = Decimal("2000"),
    price_at_recommendation: Decimal = Decimal("2200"),
) -> Recommendation:
    return build_recommendation(
        recommendation_id=recommendation_id,
        stock_code=_STOCK_CODE,
        stock_name="架空銘柄",
        recommended_at=recommended_at,
        recommendation_type=RecommendationType.BUY,
        buy_prices=BuyPriceLevels(
            standard=PriceWithRationale(price=standard_price, rationale="架空"),
        ),
        price_at_recommendation=price_at_recommendation,
        confidence=ConfidenceLevel.HIGH,
        rule_version="v1-mvp",
    )


class _CountingMarketData(MockMarketDataProvider):
    """株価の取得を、銘柄ごとではなく呼出しの総数で数える。"""

    def __init__(self, now: dt.datetime) -> None:
        super().__init__(now=now)
        self.price_history_calls = 0

    def get_price_history(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        self.price_history_calls += 1
        return super().get_price_history(*args, **kwargs)


def _service(
    tmp_path: Path,
    config: AppConfig,
    calendar: BusinessCalendar,
    market_data: MockMarketDataProvider | None = None,
) -> tuple[RecommendationEvaluationService, RecommendationRepository, EvaluationResultRepository]:
    recommendations = RecommendationRepository(store_dir=tmp_path)
    evaluations = EvaluationResultRepository(store_dir=tmp_path)
    service = RecommendationEvaluationService(
        market_data_provider=market_data or MockMarketDataProvider(now=_NOW),  # type: ignore[arg-type]
        config=config,
        business_calendar=calendar,
        recommendation_repository=recommendations,
        evaluation_repository=evaluations,
    )
    return service, recommendations, evaluations


def _run(service: RecommendationEvaluationService) -> EvaluationRunOutcome:
    return service.run_due_evaluations_single_pass(_NOW, calendar_horizon_days=7)


# --- 合格基準 1: 標準価格 0 ----------------------------------------------------------------


def test_zero_standard_price_is_saved_without_buy_price_return_and_run_continues(
    tmp_path: Path, config: AppConfig, calendar: BusinessCalendar
) -> None:
    """最も古い推奨の標準価格が 0 でも run は止まらず、その推奨も後ろの推奨も保存される。"""
    service, recommendations, evaluations = _service(tmp_path, config, calendar)
    recommendations.save(_rec("rec-zero-standard", _OLDER, standard_price=Decimal("0")))
    recommendations.save(_rec("rec-normal", _NEWER))

    outcome = _run(service)

    zero = evaluations.list_by_recommendation("rec-zero-standard")
    normal = evaluations.list_by_recommendation("rec-normal")
    assert zero, "標準価格 0 の推奨の評価が保存されていない"
    assert normal, "後ろの推奨の評価が保存されていない(run が止まった)"
    assert all(r.buy_price_based_return_pct is None for r in zero)
    assert all(r.price_return_pct is not None for r in zero)
    assert all(r.buy_price_based_return_pct is not None for r in normal)
    assert outcome.unexpected_failure_count == 0
    assert outcome.invalid_base_price_count == 0


# --- 合格基準 2: 推奨時点の株価 0 --------------------------------------------------------------


def test_zero_recommendation_price_is_skipped_before_fetch_and_not_saved(
    tmp_path: Path, config: AppConfig, calendar: BusinessCalendar
) -> None:
    """推奨時点の株価が 0 の推奨は、株価を取りに行かずに理由付きで飛ばし、保存しない。"""
    market_data = _CountingMarketData(_NOW)
    service, recommendations, evaluations = _service(tmp_path, config, calendar, market_data)
    recommendations.save(_rec("rec-zero-price", _OLDER, price_at_recommendation=Decimal("0")))

    outcome = _run(service)

    assert market_data.price_history_calls == 0, "飛ばす前に株価を取りに行っている"
    assert evaluations.list_by_recommendation("rec-zero-price") == []
    assert outcome.invalid_base_price_count == 1
    assert outcome.unexpected_failure_count == 0
    reasons = {reason for _code, _horizon, reason in outcome.skipped_due_to_data_error}
    assert reasons == {"推奨時点の株価が0以下のため評価できません"}
    assert outcome.summary.skipped_due_to_data_error_count >= 1


def test_zero_recommendation_price_does_not_stop_later_recommendations(
    tmp_path: Path, config: AppConfig, calendar: BusinessCalendar
) -> None:
    service, recommendations, evaluations = _service(tmp_path, config, calendar)
    recommendations.save(_rec("rec-zero-price", _OLDER, price_at_recommendation=Decimal("0")))
    recommendations.save(_rec("rec-normal", _NEWER))

    outcome = _run(service)

    assert evaluations.list_by_recommendation("rec-normal")
    assert outcome.invalid_base_price_count == 1


# --- 合格基準 3: 予期しない例外 --------------------------------------------------------------


def _fail_for(service: RecommendationEvaluationService, recommendation_id: str) -> None:
    """特定の推奨の評価でだけ例外を出す(本文に銘柄コードと金額を入れ、漏れを検査する)。"""
    original = service._evaluate_one

    def _evaluate_one(recommendation: Recommendation, *args: Any, **kwargs: Any) -> Any:
        if recommendation.recommendation_id == recommendation_id:
            raise ValueError(f"secret body {recommendation.stock_code} 12345円")
        return original(recommendation, *args, **kwargs)

    service._evaluate_one = _evaluate_one  # type: ignore[method-assign]


def test_unexpected_exception_on_one_recommendation_does_not_stop_the_rest(
    tmp_path: Path, config: AppConfig, calendar: BusinessCalendar
) -> None:
    service, recommendations, evaluations = _service(tmp_path, config, calendar)
    recommendations.save(_rec("rec-broken", _OLDER))
    recommendations.save(_rec("rec-normal", _NEWER))
    _fail_for(service, "rec-broken")

    outcome = _run(service)

    assert evaluations.list_by_recommendation("rec-broken") == []
    assert evaluations.list_by_recommendation("rec-normal")
    assert outcome.unexpected_failure_count == 1


# --- 合格基準 4: WARNING の中身 ------------------------------------------------------------


def test_warnings_carry_only_identifier_and_exception_type(
    tmp_path: Path,
    config: AppConfig,
    calendar: BusinessCalendar,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, recommendations, _ = _service(tmp_path, config, calendar)
    recommendations.save(_rec("rec-broken", _OLDER))
    recommendations.save(_rec("rec-zero-standard", _NEWER, standard_price=Decimal("0")))
    recommendations.save(_rec("rec-zero-price", _NEWER, price_at_recommendation=Decimal("0")))
    _fail_for(service, "rec-broken")

    with caplog.at_level(logging.WARNING, logger=_SERVICE_LOGGER):
        _run(service)

    messages = [
        r.getMessage()
        for r in caplog.records
        if r.name == _SERVICE_LOGGER and r.levelno == logging.WARNING
    ]
    failed = [m for m in messages if "evaluation failed for one recommendation" in m]
    omitted = [m for m in messages if "evaluation buy price base not positive" in m]
    skipped = [m for m in messages if "evaluation recommendation price not positive" in m]
    assert failed == [
        "evaluation failed for one recommendation; continuing "
        "recommendation_id=rec-broken exception=ValueError"
    ]
    assert omitted and all("recommendation_id=rec-zero-standard" in m for m in omitted)
    assert skipped == [
        "evaluation recommendation price not positive; skipped recommendation_id=rec-zero-price"
    ]
    for message in failed + omitted + skipped:
        assert _STOCK_CODE not in message
        assert "secret body" not in message
        assert "円" not in message


# --- 合格基準 5: handler の例外の位置 -------------------------------------------------------


def _outcome(unexpected_failure_count: int) -> EvaluationRunOutcome:
    return EvaluationRunOutcome(
        summary=EvaluationRunSummary(due_count=3, pending_count=3, evaluated_count=2),
        unexpected_failure_count=unexpected_failure_count,
    )


@pytest.fixture
def handler_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """外部I/Oを差し替え、監査の記録が呼ばれたことと、返す件数を制御する。"""
    state: dict[str, Any] = {"failures": 0, "audit_calls": 0}

    class _StubService:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run_due_evaluations_single_pass(self, *_a: Any, **_k: Any) -> EvaluationRunOutcome:
            return _outcome(state["failures"])

    def _record_run_summary(*_a: Any, **_k: Any) -> bool:
        state["audit_calls"] += 1
        return True

    monkeypatch.setattr(
        evaluation_handler,
        "build_real_provider_bundle",
        lambda *_a, **_k: SimpleNamespace(market_data=object()),
    )
    monkeypatch.setattr(evaluation_handler, "RecommendationEvaluationService", _StubService)
    monkeypatch.setattr(evaluation_handler, "record_run_summary", _record_run_summary)
    return state


def test_handler_raises_after_audit_when_a_recommendation_failed(
    handler_calls: dict[str, Any],
) -> None:
    handler_calls["failures"] = 2

    with pytest.raises(evaluation_handler.EvaluationRunPartialFailureError) as raised:
        evaluation_handler.handler({}, None)

    assert handler_calls["audit_calls"] == 1, "監査の記録の前に例外を出している"
    assert raised.value.failure_count == 2
    assert "2 unexpected" in str(raised.value)


def test_handler_does_not_raise_without_failures(handler_calls: dict[str, Any]) -> None:
    handler_calls["failures"] = 0

    result = evaluation_handler.handler({}, None)

    assert handler_calls["audit_calls"] == 1
    assert result["audit_persisted"] is True


@pytest.mark.parametrize("price", [Decimal("0"), Decimal("-1")])
def test_handler_succeeds_when_only_invalid_base_price_recommendations_are_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    price: Decimal,
) -> None:
    """推奨時点の株価が 0 以下の推奨だけの run では、handler は例外を出さず成功する。

    独立レビューの O1 (a)(c)。USER 決定(この飛ばしは LINE で知らせない)の担保:
    例外を出すと Errors alarm → 異常通知になるため、成功で終わり、HANDLED_FAILURE も
    出さないことを固定する。0 と負の値の両方で確かめる。
    """
    recommendations = RecommendationRepository(store_dir=tmp_path)
    recommendations.save(_rec("rec-invalid-a", _OLDER, price_at_recommendation=price))
    recommendations.save(_rec("rec-invalid-b", _NEWER, price_at_recommendation=price))
    built: list[RecommendationEvaluationService] = []
    notified: list[tuple[Any, ...]] = []

    def _real_service(**kwargs: Any) -> RecommendationEvaluationService:
        service = RecommendationEvaluationService(
            market_data_provider=MockMarketDataProvider(now=_NOW),
            config=kwargs["config"],
            business_calendar=kwargs["business_calendar"],
            recommendation_repository=recommendations,
            evaluation_repository=EvaluationResultRepository(store_dir=tmp_path),
        )
        built.append(service)
        return service

    monkeypatch.setattr(
        evaluation_handler,
        "build_real_provider_bundle",
        lambda *_a, **_k: SimpleNamespace(market_data=object()),
    )
    monkeypatch.setattr(evaluation_handler, "RecommendationEvaluationService", _real_service)
    monkeypatch.setattr(evaluation_handler, "record_run_summary", lambda *_a, **_k: True)
    monkeypatch.setattr(
        evaluation_handler,
        "_notify_handled_failure_safely",
        lambda *args, **_k: notified.append(args),
    )

    result = evaluation_handler.handler({}, None)

    assert built, "実際の service を通っていない"
    assert result["skipped_due_to_data_error"] >= 2
    assert result["evaluated"] == 0
    assert notified == [], "飛ばしで HANDLED_FAILURE を出している"


def test_benchmark_failure_still_propagates_from_the_run(
    tmp_path: Path, config: AppConfig, calendar: BusinessCalendar
) -> None:
    """ベンチマーク(TOPIX)の取得の失敗も、元の例外のまま run の外へ出る(#59 の契約)。

    独立レビューの O1 (b)。推奨1件の失敗として受け止めると、障害中に推奨ごとに
    取得を繰り返し、失敗が「評価できなかった推奨」に紛れる。
    """

    class _BenchmarkDown(_CountingMarketData):
        def get_benchmark_price_history(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
            raise RuntimeError("benchmark is down")

    service, recommendations, evaluations = _service(
        tmp_path, config, calendar, _BenchmarkDown(_NOW)
    )
    recommendations.save(_rec("rec-a", _OLDER))
    recommendations.save(_rec("rec-b", _NEWER))

    with pytest.raises(RuntimeError, match="benchmark is down"):
        _run(service)
    assert evaluations.list_all() == []


def test_failure_counts_are_not_summary_fields() -> None:
    """件数は outcome に置き、summary(全項目を監査の記録へ残す契約。#113)には足さない。

    監査の記録は変えない(MANAGER の判断)。summary に足すと、監査の記録の全項目の
    検査(tests/unit/test_evaluation_run_audit.py)と両立しないため。
    """
    names = set(vars(EvaluationRunSummary()))
    assert "unexpected_failure_count" not in names
    assert "invalid_base_price_count" not in names


def test_market_data_failure_still_propagates_from_the_run(
    tmp_path: Path, config: AppConfig, calendar: BusinessCalendar
) -> None:
    """株価の取得の失敗は推奨1件の失敗として受け止めず、元の例外のまま外へ出る(#59)。"""

    class _DownMarketData(_CountingMarketData):
        def get_price_history(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
            self.price_history_calls += 1
            raise RuntimeError("provider is down")

    market_data = _DownMarketData(_NOW)
    service, recommendations, _ = _service(tmp_path, config, calendar, market_data)
    recommendations.save(_rec("rec-a", _OLDER))
    recommendations.save(_rec("rec-b", _NEWER))

    with pytest.raises(RuntimeError, match="provider is down"):
        _run(service)
    assert market_data.price_history_calls == 1, "障害中に推奨ごとに provider を呼び続けている"


# --- 合格基準 6: 再実行で保存が増えない --------------------------------------------------------


def test_rerun_after_partial_failure_does_not_save_twice(
    tmp_path: Path, config: AppConfig, calendar: BusinessCalendar
) -> None:
    """非同期の再試行に相当する 2 回目の run で、保存も評価の件数も増えない。"""
    service, recommendations, evaluations = _service(tmp_path, config, calendar)
    recommendations.save(_rec("rec-broken", _OLDER))
    recommendations.save(_rec("rec-normal", _NEWER))
    _fail_for(service, "rec-broken")

    first = _run(service)
    saved_after_first = len(evaluations.list_all())
    second = _run(service)

    assert first.summary.evaluated_count > 0
    assert len(evaluations.list_all()) == saved_after_first
    assert second.summary.evaluated_count == 0
    assert second.unexpected_failure_count == 1


# --- 合格基準 7: CLI の終了コード -----------------------------------------------------------


def _patch_cli_service(monkeypatch: pytest.MonkeyPatch, failures: int) -> None:
    class _StubService:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run_due_evaluations_single_pass(self, *_a: Any, **_k: Any) -> EvaluationRunOutcome:
            return _outcome(failures)

    monkeypatch.setattr(evaluation_cli, "RecommendationEvaluationService", _StubService)
    monkeypatch.setattr(
        evaluation_cli,
        "_build_providers",
        lambda *_a, **_k: SimpleNamespace(market_data=object()),
    )


def test_cli_exits_1_and_shows_count_when_a_recommendation_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_cli_service(monkeypatch, failures=1)

    result = CliRunner().invoke(evaluation_cli.app, ["run"])

    assert result.exit_code == 1
    assert "予期しない失敗: 1件" in result.output


def test_cli_exits_0_without_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_cli_service(monkeypatch, failures=0)

    result = CliRunner().invoke(evaluation_cli.app, ["run"])

    assert result.exit_code == 0
    assert "予期しない失敗" not in result.output
