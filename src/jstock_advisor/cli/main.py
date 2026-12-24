"""jstock CLIエントリポイント。"""

from __future__ import annotations

from pathlib import Path

import typer
from dotenv import load_dotenv

from jstock_advisor.cli import (
    ai_execution,  # noqa: F401 - .env の読込より前に、AI の実行かどうかを確定させる(Issue #8)
    allocation,
    allocation_detail,
    allocation_summary,
    analyze,
    audit,
    available_cash,
    baseline_repair,
    calibration,
    candidate_universe,
    decision_performance,
    evaluation,
    evaluation_schedule,
    feedback,
    holding_decision,
    holdings,
    judgment_safety_shadow,
    migrate,
    performance,
    production_write_guard,
    replay,
    review,
    rules,
    shareholder_benefit,
    trading_pause,
    transactions,
    valuation_shadow,
    watchlist,
    watchlist_screening,
    weekly_aggregate,
)

# プロジェクトルートの .env を読み込む(LINE_CHANNEL_ACCESS_TOKEN等)。
# 既にOS環境変数として設定済みの値は上書きしない。ファイルが無くても無視される。
load_dotenv(Path(__file__).resolve().parents[3] / ".env")

app = typer.Typer(
    cls=production_write_guard.GuardedRootGroup,  # Issue #8: AI の実行の安全装置
    help="日本株 長期・高配当・株主優待重視の売買支援システム CLI",
)
app.add_typer(holdings.app, name="holdings")
app.add_typer(available_cash.app, name="available-cash")
app.add_typer(watchlist.app, name="watchlist")
app.add_typer(analyze.app, name="analyze")
app.add_typer(audit.app, name="audit")
app.add_typer(transactions.app, name="transactions")
app.add_typer(evaluation.app, name="evaluation")
app.add_typer(evaluation_schedule.app, name="evaluation-schedule")
app.add_typer(performance.app, name="performance")
app.add_typer(decision_performance.app, name="decision-performance")
app.add_typer(feedback.app, name="feedback")
app.add_typer(rules.app, name="rules")
app.add_typer(review.app, name="review")
app.add_typer(shareholder_benefit.app, name="shareholder-benefit")
app.add_typer(watchlist_screening.app, name="watchlist-screening")
app.add_typer(candidate_universe.app, name="candidate-universe")
app.add_typer(calibration.app, name="calibration")
app.add_typer(valuation_shadow.app, name="valuation-shadow")
app.add_typer(holding_decision.app, name="holding-decision")
app.add_typer(baseline_repair.app, name="baseline-repair")
app.add_typer(trading_pause.app, name="trading-pause")
app.add_typer(judgment_safety_shadow.app, name="judgment-safety-shadow")
app.add_typer(migrate.app, name="migrate")
app.add_typer(weekly_aggregate.app, name="weekly-aggregate")
app.add_typer(allocation.app, name="allocation")
app.add_typer(replay.app, name="replay")  # jstock replay(#880 R1b。手元のファイルだけを読む集計)
allocation_summary.register(allocation.app)  # jstock allocation summary(#934 BT-A PR-2)
allocation_detail.register(allocation.app)  # jstock allocation detail(#605 追加 CLI)


@app.callback()
def _root_callback() -> None:
    """本ツールは投資判断を支援するためのものです。最終的な売買判断は利用者が行ってください。"""


if __name__ == "__main__":
    app()
