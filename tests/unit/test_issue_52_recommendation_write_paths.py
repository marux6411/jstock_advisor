"""Issue #52 F1: 推奨の保存の経路の集合を固定する。

MANAGER の diff レビュー issuecomment-7996704436 による。

INDEXED は予定の行だけを読むので、推奨を保存したのに予定の行を書かない本番の経路があると、
その推奨は二度と評価されない。次の 3 つが同じ集合であることを固定する。

1. src の中で、推奨の repository の `save()` / `insert_if_absent()` を呼ぶ箇所(型で探す)
2. その箇所の module を import する Lambda(template の Handler から import をたどる)
3. 推奨の表への書込の権限を持つ Lambda(template の IAM)

さらに、その Lambda の全てが、予定の行の書込の設定・権限と、書込の失敗の検知
(metric filter → Alarm → 通知)を持つことを固定する。テンプレートと src の静的検査のみ。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import yaml

from jstock_advisor.infrastructure.evaluation_schedule_store import WRITE_ENABLED_ENV
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    INSERTED_HOOK_FAILED_LOG,
)
from jstock_advisor.services.evaluation_schedule_service import SCHEDULE_WRITE_FAILED_LOG

_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "src"
_PACKAGE = _SRC / "jstock_advisor"
_TEMPLATE = _REPO / "infra" / "template.yaml"

#: 本番の推奨の保存の箇所(module, 関数, 呼出)。cli/ はローカルの JSON だけに書くので含めない
#: (Lambda の Handler からは import されないことも下で確かめる)。
_EXPECTED_SAVE_SITES = {
    (
        "lambda_handlers/buy_candidates_handler.py",
        "_process_single_candidate",
        "recommendation_repo.insert_if_absent",
    ),
    (
        "lambda_handlers/holdings_watchlist_handler.py",
        "_analyze_one_holding",
        "recommendation_repo.insert_if_absent",
    ),
    (
        "lambda_handlers/holdings_watchlist_handler.py",
        "_notify_holding_decision_and_build_result",
        "recommendation_repo.insert_if_absent",
    ),
    (
        "lambda_handlers/holdings_watchlist_handler.py",
        "_notify_legacy_sell_and_build_result",
        "recommendation_repo.insert_if_absent",
    ),
    (
        "lambda_handlers/holdings_watchlist_handler.py",
        "evaluate_household_concentration_and_notify",
        "recommendation_repo.save",
    ),
}
_LOCAL_ONLY_SAVE_SITES = {
    ("cli/analyze.py", "analyze_buy_candidates", "repo.save"),
    ("cli/analyze.py", "analyze_holdings", "repo.save"),
    ("cli/analyze.py", "analyze_watchlist", "repo.save"),
}
_EXPECTED_WRITER_FUNCTIONS = {
    "BuyCandidatesFunction",
    "BuyCandidateWorkerFunction",
    "HoldingsWatchlistFunction",
    "HoldingsWatchlistWorkerFunction",
}
_WRITE_ACTIONS = {
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:DeleteItem",
    "dynamodb:*",
}


# --- 1. src の保存の箇所(型で探す) ---------------------------------------------


def _is_repo(node: ast.AST) -> bool:
    text = ast.unparse(node)
    return "RecommendationRepository" in text and "Skipped" not in text


def _mentions(node: ast.AST, names: set[str]) -> bool:
    return any(isinstance(x, ast.Name) and x.id in names for x in ast.walk(node))


def _save_sites() -> set[tuple[str, str, str]]:
    """`RecommendationRepository` と注釈された引数・代入された名前・属性への save / insert。"""
    sites: set[tuple[str, str, str]] = set()
    for path in _PACKAGE.rglob("*.py"):
        if path.name == "recommendation_repository.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(_PACKAGE).as_posix()
        scopes: list[ast.AST] = [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef))]
        for scope in scopes:
            attrs: set[str] = set()
            for node in ast.walk(scope):
                if isinstance(node, ast.Assign) and _is_repo(node.value):
                    attrs |= {t.attr for t in node.targets if isinstance(t, ast.Attribute)}
            for fn in ast.walk(scope):
                if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                names = {
                    a.arg
                    for a in [*fn.args.args, *fn.args.kwonlyargs]
                    if a.annotation is not None and _is_repo(a.annotation)
                }
                for node in ast.walk(fn):
                    if isinstance(node, ast.Assign) and (
                        _is_repo(node.value)
                        or any(
                            isinstance(x, ast.Name) and x.id in names for x in ast.walk(node.value)
                        )
                    ):
                        for target in node.targets:
                            if isinstance(target, ast.Name):
                                names.add(target.id)
                            elif isinstance(target, ast.Attribute):
                                attrs.add(target.attr)
                for node in ast.walk(fn):
                    if not (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("save", "insert_if_absent")
                    ):
                        continue
                    receiver = node.func.value
                    if (
                        (isinstance(receiver, ast.Name) and receiver.id in names)
                        or (isinstance(receiver, ast.Attribute) and receiver.attr in attrs)
                        or (isinstance(receiver, ast.Call) and _is_repo(receiver))
                    ):
                        sites.add((rel, fn.name, ast.unparse(node.func)))
    return sites


def test_the_production_save_sites_are_exactly_the_known_ones() -> None:
    assert _save_sites() == _EXPECTED_SAVE_SITES | _LOCAL_ONLY_SAVE_SITES


def test_the_scan_finds_a_save_hidden_behind_a_different_name() -> None:
    """検査が名前に頼らないこと(`repo` という名前の受け手でも見つける)。"""
    assert ("cli/analyze.py", "analyze_holdings", "repo.save") in _save_sites()


# --- 2. 保存の箇所へ届く Lambda ---------------------------------------------------


class _Loader(yaml.SafeLoader):
    pass


def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node)}
    return {suffix: loader.construct_mapping(node)}  # type: ignore[arg-type]


_Loader.add_multi_constructor("!", _tag)


def _resources() -> dict[str, Any]:
    return yaml.load(_TEMPLATE.read_text(encoding="utf-8"), Loader=_Loader)["Resources"]  # noqa: S506


def _functions() -> dict[str, Any]:
    return {
        name: resource["Properties"]
        for name, resource in _resources().items()
        if resource.get("Type") == "AWS::Serverless::Function"
    }


def _module_path(module: str) -> Path | None:
    candidate = _SRC / (module.replace(".", "/") + ".py")
    if candidate.exists():
        return candidate
    package = _SRC / module.replace(".", "/") / "__init__.py"
    return package if package.exists() else None


def _import_closure(start: str) -> set[str]:
    seen: set[str] = set()
    stack = [start]
    while stack:
        module = stack.pop()
        if module in seen:
            continue
        seen.add(module)
        path = _module_path(module)
        if path is None:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            found: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                found = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.Import):
                found = [a.name for a in node.names]
            stack.extend(m for m in found if m.startswith("jstock_advisor") and _module_path(m))
    return seen


def _reaching_functions(modules: set[str]) -> set[str]:
    reaching = set()
    for name, props in _functions().items():
        handler_module = props["Handler"].rsplit(".", 1)[0]
        if _import_closure(handler_module) & modules:
            reaching.add(name)
    return reaching


def _site_modules(sites: set[tuple[str, str, str]]) -> set[str]:
    return {"jstock_advisor." + rel.removesuffix(".py").replace("/", ".") for rel, _f, _c in sites}


def test_the_lambdas_that_reach_a_save_site_are_the_known_writers() -> None:
    assert _reaching_functions(_site_modules(_EXPECTED_SAVE_SITES)) == _EXPECTED_WRITER_FUNCTIONS


def test_no_lambda_reaches_the_local_only_save_sites() -> None:
    assert _reaching_functions(_site_modules(_LOCAL_ONLY_SAVE_SITES)) == set()


# --- 3. 推奨の表への書込の権限 ----------------------------------------------------


def _strip_other_tables(value: Any) -> str:
    text = str(value)
    for other in ("ValidationRecommendationsTable", "SkippedRecommendationsTable"):
        text = text.replace(other, "OtherTable")
    return text


def _writes_recommendations(props: dict[str, Any]) -> bool:
    for policy in props.get("Policies", []) or []:
        if not isinstance(policy, dict):
            continue
        for key in ("DynamoDBCrudPolicy", "DynamoDBWritePolicy"):
            if key in policy and "RecommendationsTable" in _strip_other_tables(policy[key]):
                return True
        for statement in policy.get("Statement", []) or []:
            actions = statement.get("Action")
            actions = [actions] if isinstance(actions, str) else list(actions or [])
            resource = _strip_other_tables(statement.get("Resource"))
            if "RecommendationsTable" in resource and _WRITE_ACTIONS & set(actions):
                return True
    return False


def test_no_dynamodb_write_statement_uses_a_wildcard_resource() -> None:
    """`*` や表名の prefix の wildcard で書けると、上の検査をすり抜けるため。"""
    for name, props in _functions().items():
        for policy in props.get("Policies", []) or []:
            for statement in policy.get("Statement", []) if isinstance(policy, dict) else []:
                actions = statement.get("Action")
                actions = [actions] if isinstance(actions, str) else list(actions or [])
                if not _WRITE_ACTIONS & set(actions):
                    continue
                resource = str(statement.get("Resource")).replace("index/*", "index")
                assert "*" not in resource, (name, statement.get("Sid"))


def test_the_lambdas_that_can_write_recommendations_are_the_known_writers() -> None:
    writers = {name for name, props in _functions().items() if _writes_recommendations(props)}
    assert writers == _EXPECTED_WRITER_FUNCTIONS


def test_no_function_uses_an_explicit_role_or_a_managed_policy_name() -> None:
    """権限を template の外(別の Role・管理ポリシーの名前)で足すと、上の検査をすり抜けるため。"""
    for name, props in _functions().items():
        assert "Role" not in props, name
        assert all(isinstance(p, dict) for p in props.get("Policies", []) or []), name


# --- 4. 書く Lambda の全てが、予定の行の書込と、失敗の検知を持つ ----------------------


def test_every_writer_has_the_schedule_flag_and_put_permission() -> None:
    functions = _functions()
    for name in _EXPECTED_WRITER_FUNCTIONS:
        props = functions[name]
        variables = (props.get("Environment") or {}).get("Variables") or {}
        assert variables.get(WRITE_ENABLED_ENV) == {"Ref": "EvaluationScheduleWriteEnabled"}, name
        sids = [
            statement.get("Sid")
            for policy in props.get("Policies", []) or []
            if isinstance(policy, dict)
            for statement in policy.get("Statement", []) or []
        ]
        assert "PutEvaluationScheduleRows" in sids, name


#: Worker の Lambda と、それを動かす fan-out の Parameter。
#: fan-out が無効の間は Worker の log group が存在せず、MetricFilter を付けると
#: ChangeSet が失敗する(手順書 39.4 節。2026-10-14 に実測)。
_WORKER_DISPATCH_PARAMETER = {
    "BuyCandidateWorkerFunction": "BuyCandidateSqsDispatchEnabled",
    "HoldingsWatchlistWorkerFunction": "HoldingsWatchlistSqsDispatchEnabled",
}


def _template() -> dict[str, Any]:
    return yaml.load(_TEMPLATE.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506


def _write_failure_filters() -> dict[str, dict[str, Any]]:
    return {
        name: resource["Properties"]
        for name, resource in _resources().items()
        if resource.get("Type") == "AWS::Logs::MetricFilter"
        and resource["Properties"]["MetricTransformations"][0]["MetricName"] == "WriteFailure"
    }


def _filtered_functions() -> set[str]:
    covered: set[str] = set()
    for props in _write_failure_filters().values():
        log_group = props["LogGroupName"]
        covered |= {
            name
            for name in _EXPECTED_WRITER_FUNCTIONS
            if log_group == {"Sub": "/aws/lambda/${" + name + "}"}
        }
    return covered


def test_the_filters_count_the_two_fixed_warnings_into_one_metric() -> None:
    filters = _write_failure_filters()
    assert filters
    for props in filters.values():
        pattern = props["FilterPattern"]
        assert pattern == f'?"{SCHEDULE_WRITE_FAILED_LOG}" ?"{INSERTED_HOOK_FAILED_LOG}"'
        (transformation,) = props["MetricTransformations"]
        assert transformation["MetricNamespace"] == {"Sub": "${AWS::StackName}/EvaluationSchedule"}
        assert transformation["MetricValue"] == "1"


def test_every_writer_that_can_run_has_the_write_failure_filter() -> None:
    """dispatcher の 2 つは常に付ける。

    Worker は、fan-out の既定が true のときに必ず付け、false のときは付けない。
    """
    parameters = _template()["Parameters"]
    required = _EXPECTED_WRITER_FUNCTIONS - set(_WORKER_DISPATCH_PARAMETER)
    for worker, parameter in _WORKER_DISPATCH_PARAMETER.items():
        if parameters[parameter]["Default"] == "true":
            required = required | {worker}
    assert _filtered_functions() == required
    assert len(_write_failure_filters()) == len(required)


def test_the_write_failure_alarm_notifies_on_the_first_failure() -> None:
    props = _resources()["EvaluationScheduleWriteFailureAlarm"]["Properties"]
    assert props["Namespace"] == {"Sub": "${AWS::StackName}/EvaluationSchedule"}
    assert props["MetricName"] == "WriteFailure"
    assert props["Statistic"] == "Sum"
    assert props["Threshold"] == 1
    assert props["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert props["TreatMissingData"] == "notBreaching"
    assert props["AlarmActions"] == [{"Ref": "IncidentNotificationTopic"}]


# --- 5. 本番の既定と、予定の表への権限の集合(REVIEWER の C2・O1) ---------------------


def test_template_defaults_keep_todays_behaviour() -> None:
    """C2: 既定のままの deploy では、予定の行を書かず、全件の読取のまま(今と同じ動き)。"""
    parameters = _template()["Parameters"]
    assert parameters["EvaluationScheduleWriteEnabled"]["Default"] == "false"
    assert parameters["EvaluationSelectionMode"]["Default"] == "FULL_SCAN"


#: 予定の表への Action の集合(関数ごと。完全一致)。書く側は行を作るだけ、評価の側は
#: 未評価の行の Query・数の行の GetItem・済みの印の UpdateItem だけ(Scan・PutItem・
#: DeleteItem は持たない)。最小権限(CLAUDE.md 3 節)を後から崩す変更を検知する。
_EXPECTED_SCHEDULE_ACTIONS = {
    **{name: {"dynamodb:PutItem"} for name in _EXPECTED_WRITER_FUNCTIONS},
    # #53: 数の行を分けたので、数の行は BatchGetItem で読む(意図して追加)
    "EvaluationFunction": {
        "dynamodb:Query",
        "dynamodb:GetItem",
        "dynamodb:BatchGetItem",
        "dynamodb:UpdateItem",
    },
    # #53: 定点評価の worker は済みの印(UpdateItem の TransactWriteItems)だけ
    "EvaluationWorkerFunction": {"dynamodb:UpdateItem"},
}


def _schedule_actions(props: dict[str, Any]) -> set[str]:
    actions: set[str] = set()
    for policy in props.get("Policies", []) or []:
        if not isinstance(policy, dict):
            continue
        for key, value in policy.items():
            if key != "Statement":
                # SAM の policy template(DynamoDBCrudPolicy 等)で予定の表を渡す経路も塞ぐ。
                assert "EvaluationScheduleTable" not in str(value), key
        for statement in policy.get("Statement", []) or []:
            if "EvaluationScheduleTable" not in str(statement.get("Resource")):
                continue
            listed = statement.get("Action")
            actions |= {listed} if isinstance(listed, str) else set(listed or [])
    return actions


def test_schedule_table_actions_are_exactly_the_minimum_per_function() -> None:
    """O1: 予定の表への Action の集合を、関数ごとに完全一致で固定する。"""
    granted = {
        name: actions
        for name, props in _functions().items()
        if (actions := _schedule_actions(props))
    }
    assert granted == _EXPECTED_SCHEDULE_ACTIONS
