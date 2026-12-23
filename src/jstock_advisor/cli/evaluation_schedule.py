"""評価の予定の行の移し替えの CLI(Issue #52。手順は docs/operations_manual.md 45 節)。

* **既定はローカル**(`--backend local`)・**既定は dry-run**(`--execute` を明示したときだけ書く)。
* Production の DynamoDB は `--backend dynamodb` + `--aws-region` + `--confirm-table`(予定の表の
  名前の完全一致)が揃ったときだけ読む・書く。環境変数 `AWS_LAMBDA_FUNCTION_NAME` では何も選ばず、
  設定されていたら `--backend local` を拒否する(`cli/weekly_aggregate.py` と同じ型)。
* 出力は件数だけ(推奨の識別子は出さない)。
"""

from __future__ import annotations

import datetime as dt
import enum
from collections.abc import Iterable

import boto3
import typer

from jstock_advisor.config.loader import load_config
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

app = typer.Typer(help="評価の予定の行の移し替え(既定はローカル・dry-run。Issue #52)")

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


@app.command("backfill")
def backfill(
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
    # #53 の見積もりの材料(数だけ。銘柄コードは出さない)。
    for label, distribution in (
        ("unevaluated_pairs_by_stock", plan.unevaluated_pairs_by_stock),
        ("due_unevaluated_pairs_by_stock", plan.due_unevaluated_pairs_by_stock),
    ):
        typer.echo(
            f"{label}: stocks={distribution.stocks} total={distribution.total} "
            f"max={distribution.max} p50={distribution.p50} p90={distribution.p90} "
            f"p99={distribution.p99}"
        )
        typer.echo(f"{label}_top{len(distribution.top)}={','.join(map(str, distribution.top))}")
        typer.echo(
            f"{label}_histogram="
            + ",".join(f"{bucket}:{count}" for bucket, count in distribution.histogram)
        )
