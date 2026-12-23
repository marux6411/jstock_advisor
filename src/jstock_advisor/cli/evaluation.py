"""推奨の定点評価CLIコマンド(要求仕様29〜36節)。"""

from __future__ import annotations

import datetime as dt
import enum
from collections.abc import Iterable

import boto3
import typer

from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.business_calendar import BusinessCalendar
from jstock_advisor.domain.entities.evaluation import EvaluationResult
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.infrastructure.aws.dynamodb_store import DynamoDbCollectionStore
from jstock_advisor.infrastructure.aws.evaluation_schedule_dynamodb import (
    DynamoEvaluationScheduleStore,
)
from jstock_advisor.infrastructure.collection_store import running_on_lambda
from jstock_advisor.infrastructure.evaluation_schedule_store import (
    build_evaluation_schedule_store,
)
from jstock_advisor.infrastructure.local_repository.evaluation_repository import (
    CompletedHorizonIndex,
    EvaluationResultRepository,
)
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    RecommendationRepository,
)
from jstock_advisor.services.evaluation_schedule_service import (
    EvaluationScheduleBackfillService,
)
from jstock_advisor.services.provider_bundle import ProviderBundle
from jstock_advisor.services.provider_factory import (
    build_mock_provider_bundle,
    build_real_provider_bundle,
)
from jstock_advisor.services.recommendation_evaluation_service import (
    RecommendationEvaluationService,
)

app = typer.Typer(help="推奨の定点評価(推奨後N営業日/N暦日時点の実績計測とラベル付与)")

_SOURCE_HELP = "株価データ提供元: mock(既定)/ real(yfinance)"


def _format_horizon(result: EvaluationResult) -> str:
    if result.horizon_business_days is not None:
        return f"{result.horizon_business_days}営業日"
    return f"{result.horizon_calendar_days}暦日"


def _build_providers(source: str, now: dt.datetime, config: AppConfig) -> ProviderBundle:
    if source == "real":
        return build_real_provider_bundle(now, config)
    return build_mock_provider_bundle(now)


@app.command("run")
def run_due_evaluations(
    source: str = typer.Option("mock", "--source", help=_SOURCE_HELP),
) -> None:
    """評価期限を迎えた推奨について、定点評価を実行する。"""
    if source not in ("mock", "real"):
        raise typer.BadParameter("--source は mock または real を指定してください")

    now = dt.datetime.now(dt.UTC)
    config = load_config()
    calendar = BusinessCalendar.from_config(config.holiday_calendar)
    providers = _build_providers(source, now, config)
    service = RecommendationEvaluationService(
        market_data_provider=providers.market_data, config=config, business_calendar=calendar
    )

    # Issue #113: 営業日ホライズンと暦日ホライズンを1回の走査でまとめて処理する
    # (以前は推奨コレクションを2回走査していた)。
    outcome = service.run_due_evaluations_single_pass(
        now, calendar_horizon_days=config.review_improvement.evaluation_horizon_days
    )
    all_evaluated = outcome.evaluated
    all_skipped = outcome.skipped_due_to_data_error
    # Issue #26: 推奨1件の予期しない例外は service が受け止め、残りの評価を続ける。
    # その件数を最後に表示し、1件以上なら終了コード1にする(失敗が外から分かる)。
    unexpected_failures = outcome.unexpected_failure_count
    if not all_evaluated and not all_skipped and unexpected_failures == 0:
        typer.echo("評価期限を迎えた推奨はありませんでした。")
        return

    for result in all_evaluated:
        typer.echo(
            f"[{result.evaluation_label.value}] recommendation_id={result.recommendation_id} "
            f"horizon={_format_horizon(result)} "
            f"株価リターン={result.price_return_pct:.1f}%"
        )
        typer.echo(f"  根拠: {result.label_evidence}")

    for stock_code, horizon, reason in all_skipped:
        typer.echo(f"[DATA_ERROR] {stock_code} horizon={horizon}: {reason}")

    if unexpected_failures > 0:
        typer.echo(f"予期しない失敗: {unexpected_failures}件(推奨の識別子はログの WARNING を参照)")
        raise typer.Exit(code=1)


@app.command("list")
def list_evaluations(
    recommendation_id: str = typer.Option(None, "--recommendation-id", help="推奨IDで絞り込む"),
) -> None:
    """記録済みの評価結果を一覧表示する。"""
    repo = EvaluationResultRepository()
    results = (
        repo.list_by_recommendation(recommendation_id) if recommendation_id else repo.list_all()
    )
    if not results:
        typer.echo("評価結果はありません。")
        return
    for result in results:
        typer.echo(
            f"[{result.evaluation_label.value}] recommendation_id={result.recommendation_id} "
            f"horizon={_format_horizon(result)} "
            f"評価日={result.evaluation_date} 株価リターン={result.price_return_pct:.1f}%"
        )


# --- Issue #52: 評価の予定の行の移し替え ----------------------------------------------

#: `--table-prefix` を省略したときの表名の prefix(テンプレートの TablePrefix の既定と同じ)。
_DEFAULT_TABLE_PREFIX = "jstock"
_SCHEDULE_TABLE_SUFFIX = "evaluation_schedule"


class ScheduleBackend(enum.StrEnum):
    """`--backend` の許容値。未知の値を local へ暗黙にフォールバックさせない。"""

    LOCAL = "local"
    DYNAMODB = "dynamodb"


def _schedule_backfill_service(
    backend: ScheduleBackend,
    region: str | None,
    confirm_table: str | None,
    table_prefix: str | None,
    profile: str | None,
) -> EvaluationScheduleBackfillService:
    """backend を検証してから組み立てる(`cli/weekly_aggregate.py` の select_backend と同じ型)。

    **環境変数からは何も選ばない。** `AWS_LAMBDA_FUNCTION_NAME` は『設定されていたら local を
    拒否する』方向にだけ使う。dynamodb は `--aws-region` と `--confirm-table`(予定の表の名前の
    完全一致)が揃わなければ、1 件も読まない・書かない。
    """
    config = load_config()
    calendar = BusinessCalendar.from_config(config.holiday_calendar)
    if backend is ScheduleBackend.LOCAL:
        if running_on_lambda():
            raise typer.BadParameter(
                "環境変数 AWS_LAMBDA_FUNCTION_NAME が設定されているため、--backend local は"
                "拒否します。Production を対象にするなら --backend dynamodb を明示してください",
                param_hint="--backend",
            )
        if region or confirm_table or profile or table_prefix:
            raise typer.BadParameter(
                "--aws-region / --confirm-table / --aws-profile / --table-prefix は"
                " --backend dynamodb のときだけ指定できます",
                param_hint="--backend",
            )
        recommendations = RecommendationRepository(on_inserted=None)
        evaluations = EvaluationResultRepository()
        return EvaluationScheduleBackfillService(
            store=build_evaluation_schedule_store(),
            recommendations=recommendations.iter_all,
            completed_index=evaluations.load_completed_horizon_index,
            config=config,
            calendar=calendar,
        )
    if not region:
        raise typer.BadParameter(
            "--backend dynamodb では --aws-region の明示が必要です(既定はありません)",
            param_hint="--aws-region",
        )
    prefix = table_prefix or _DEFAULT_TABLE_PREFIX
    schedule_table = f"{prefix}-{_SCHEDULE_TABLE_SUFFIX}"
    if confirm_table != schedule_table:
        raise typer.BadParameter(
            "--confirm-table が、対象の予定の表の名前と一致しません"
            "(読まない・書かないまま中止します)",
            param_hint="--confirm-table",
        )
    boto3.setup_default_session(profile_name=profile or None, region_name=region)
    recommendation_store = DynamoDbCollectionStore(
        Recommendation, f"{prefix}-recommendations", "recommendation_id"
    )
    evaluation_store = DynamoDbCollectionStore(
        EvaluationResult, f"{prefix}-evaluation_results", "evaluation_id"
    )
    return EvaluationScheduleBackfillService(
        store=DynamoEvaluationScheduleStore(schedule_table, boto3.client("dynamodb")),
        recommendations=recommendation_store.iter_all,
        completed_index=lambda: _completed_index_from(evaluation_store.iter_all()),
        config=config,
        calendar=calendar,
    )


def _completed_index_from(evaluations: Iterable[EvaluationResult]) -> CompletedHorizonIndex:
    """`EvaluationResultRepository.load_completed_horizon_index()` と同じ数え方。

    Production の表を、環境変数ではなく名前を明示して読むために、ここで組み立てる。
    """
    index = CompletedHorizonIndex()
    for evaluation in evaluations:
        if evaluation.horizon_business_days is not None:
            index.record_business_horizon(
                evaluation.recommendation_id, evaluation.horizon_business_days
            )
        if evaluation.horizon_calendar_days is not None:
            index.record_calendar_horizon(
                evaluation.recommendation_id, evaluation.horizon_calendar_days
            )
    return index


@app.command("schedule-backfill")
def schedule_backfill(
    execute: bool = typer.Option(False, "--execute", help="指定しない限り write しない(dry-run)"),
    backend: ScheduleBackend = typer.Option(
        ScheduleBackend.LOCAL,
        "--backend",
        help="local(既定)| dynamodb(Production の DynamoDB。明示指定)",
    ),
    aws_region: str | None = typer.Option(
        None, "--aws-region", help="--backend dynamodb のとき必須(既定なし)"
    ),
    confirm_table: str | None = typer.Option(
        None,
        "--confirm-table",
        help="--backend dynamodb のとき必須。予定の表の名前(完全一致)を入力して確認する",
    ),
    table_prefix: str | None = typer.Option(
        None, "--table-prefix", help=f"表名の prefix(既定 {_DEFAULT_TABLE_PREFIX})"
    ),
    aws_profile: str | None = typer.Option(None, "--aws-profile", help="使う AWS profile(任意)"),
) -> None:
    """評価の予定の行を、既存の推奨から作り、数の行を数え直す(Issue #52。冪等)。

    評価のバッチの実行中には実行しないこと(手順は docs/operations_manual.md)。
    出力は件数だけ(推奨の識別子は出さない)。
    """
    service = _schedule_backfill_service(
        backend, aws_region, confirm_table, table_prefix, aws_profile
    )
    typer.echo(f"backend={backend.value}")
    typer.echo(f"writes={'YES' if execute else 'NO(read-only)'}")
    plan = service.execute(dt.datetime.now(dt.UTC)) if execute else service.plan()
    typer.echo(f"mode={'EXECUTE' if execute else 'DRY_RUN'}")
    typer.echo(f"recommendations_scanned={plan.recommendations_scanned}")
    typer.echo(f"schedule_pairs={plan.schedule_pairs}")
    typer.echo(f"evaluated_pairs={plan.evaluated_pairs}")
    typer.echo(f"unevaluated_pairs={plan.unevaluated_pairs}")
    typer.echo(f"{'rows_written' if execute else 'rows_to_write'}={plan.rows_written}")
    typer.echo(f"stale_pending_rows={plan.stale_pending_rows}")
    typer.echo(f"stale_pending_completed={plan.stale_pending_completed}")
    typer.echo(f"completed_count_before={plan.completed_count_before}")
    typer.echo(f"completed_count_after={plan.completed_count_after}")
