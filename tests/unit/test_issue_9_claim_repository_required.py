"""Issue #9(旧#644 F-M10 前半): 通知の二重送信防止(claim)の渡し忘れを検出する。

`LineNotificationService` の `notification_claim_repository` は、既定値の無いキーワード
専用の必須引数である。以前は既定値が None で、渡し忘れると、同時実行・再実行の二重送信の
防止が、例外もログもなく無効になった。

このテストは次を固定する。
- T1 引数が KEYWORD_ONLY で、既定値が無い。
- T2 省略すると TypeError になり、メッセージに引数名が出る。
- T3 None の明示は受け付けて claim は無効。実際の repository なら有効。VALIDATION では無効。
- T4 src と scripts の構築箇所の一覧(file・関数・件数)が、下の 11 件と完全に一致する。
- T5 11 件の値が、keyword で渡す `NotificationClaimRepository()` の直接の呼出で、その名前が
  正しい module から import されている。None・変数・条件式・`**` 展開・位置引数は落とす。
- T6 src と scripts に、class の別名の import・継承・代入・引数での受け渡し・`__new__` など、
  型注釈と直接の呼出以外の参照が無い。
- T7 上の判定は純粋関数で、合成の source で 1 つずつ検出できる。

None を明示するのはテストだけである(T5・T6 が src と scripts を検査する)。
"""

from __future__ import annotations

import ast
import inspect
from dataclasses import dataclass
from pathlib import Path

import pytest

from jstock_advisor.config.loader import load_config
from jstock_advisor.domain.entities.enums import ExecutionMode
from jstock_advisor.domain.entities.execution_context import ExecutionContext
from jstock_advisor.infrastructure.local_repository.daily_notification_priority_repository import (
    DailyNotificationPriorityRepository,
)
from jstock_advisor.infrastructure.local_repository.holdings_snapshot_repository import (
    HoldingsSnapshotRepository,
)
from jstock_advisor.infrastructure.local_repository.notification_claim_repository import (
    NotificationClaimRepository,
)
from jstock_advisor.infrastructure.local_repository.notification_log_repository import (
    NotificationLogRepository,
)
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    RecommendationRepository,
)
from jstock_advisor.services.line_notification_service import LineNotificationService

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCANNED_DIRS = ("src", "scripts")
_CLASS_NAME = "LineNotificationService"
_ARG_NAME = "notification_claim_repository"
_REPO_CLASS = "NotificationClaimRepository"
_REPO_MODULE = "jstock_advisor.infrastructure.local_repository.notification_claim_repository"
_DEFINING_FILE = "src/jstock_advisor/services/line_notification_service.py"

# 本番の構築箇所(file, 関数, 件数)。増減・入れ替わりがあれば、この一覧を直し、
# 新しい箇所が実際の repository を渡していることを確かめてから更新する。
_EXPECTED_BUILD_SITES: dict[tuple[str, str], int] = {
    ("src/jstock_advisor/cli/analyze.py", "_build_notification_service"): 1,
    ("src/jstock_advisor/cli/watchlist_screening.py", "_build_notification_service"): 1,
    ("src/jstock_advisor/lambda_handlers/buy_candidate_worker_handler.py", "_process_one"): 1,
    ("src/jstock_advisor/lambda_handlers/buy_candidates_handler.py", "handler"): 1,
    ("src/jstock_advisor/lambda_handlers/disclosure_check_handler.py", "handler"): 1,
    ("src/jstock_advisor/lambda_handlers/holdings_watchlist_handler.py", "handler"): 1,
    ("src/jstock_advisor/lambda_handlers/holdings_watchlist_worker_handler.py", "_process_one"): 1,
    (
        "src/jstock_advisor/lambda_handlers/watchlist_batch_reconciler_handler.py",
        "_build_notification_service",
    ): 1,
    (
        "src/jstock_advisor/lambda_handlers/watchlist_dispatcher_handler.py",
        "_build_notification_service",
    ): 1,
    (
        "src/jstock_advisor/lambda_handlers/watchlist_terminal_failure_handler.py",
        "_build_notification_service",
    ): 1,
    (
        "src/jstock_advisor/lambda_handlers/watchlist_worker_handler.py",
        "_build_notification_service",
    ): 1,
}


# --- 判定(純粋関数) -----------------------------------------------------------------


@dataclass(frozen=True)
class BuildSite:
    path: str
    function: str
    lineno: int
    call: ast.Call


def _is_class_ref(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == _CLASS_NAME
    if isinstance(node, ast.Attribute):
        return node.attr == _CLASS_NAME
    return False


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef):
            return current.name
        current = parents.get(current)
    return "<module>"


def find_build_sites(source: str, path: str) -> list[BuildSite]:
    """`LineNotificationService(...)` / `x.LineNotificationService(...)` の呼出を列挙する。"""
    tree = ast.parse(source)
    parents = _parents(tree)
    return [
        BuildSite(path, _enclosing_function(node, parents), node.lineno, node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_class_ref(node.func)
    ]


def _imports_repo_class(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == _REPO_MODULE
        and any(alias.name == _REPO_CLASS and alias.asname is None for alias in node.names)
        for node in ast.walk(tree)
    )


def build_site_violations(source: str, path: str) -> list[str]:
    """構築箇所の値の検査(T5)。違反の説明の一覧を返す(空なら合格)。"""
    tree = ast.parse(source)
    violations: list[str] = []
    sites = find_build_sites(source, path)
    if sites and not _imports_repo_class(tree):
        violations.append(f"{path}: {_REPO_CLASS} is not imported from {_REPO_MODULE}")
    for site in sites:
        where = f"{path}:{site.lineno}"
        call = site.call
        if call.args:
            violations.append(f"{where}: positional arguments")
        if any(keyword.arg is None for keyword in call.keywords):
            violations.append(f"{where}: ** expansion")
        values = [keyword.value for keyword in call.keywords if keyword.arg == _ARG_NAME]
        if len(values) != 1:
            violations.append(f"{where}: {_ARG_NAME} is not passed by keyword")
            continue
        value = values[0]
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == _REPO_CLASS
            and not value.args
            and not value.keywords
        ):
            violations.append(f"{where}: {_ARG_NAME} is not a direct {_REPO_CLASS}() call")
    return violations


def _annotation_nodes(tree: ast.AST) -> set[ast.AST]:
    roots: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and node.annotation is not None:
            roots.append(node.annotation)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns:
            roots.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
    return {inner for root in roots for inner in ast.walk(root)}


def other_reference_violations(source: str, path: str) -> list[str]:
    """型注釈と直接の呼出以外の、class への参照の検査(T6)。"""
    tree = ast.parse(source)
    parents = _parents(tree)
    annotations = _annotation_nodes(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom | ast.Import):
            for alias in node.names:
                if alias.name.rsplit(".", 1)[-1] == _CLASS_NAME and alias.asname is not None:
                    violations.append(f"{path}:{node.lineno}: import alias {alias.asname}")
            continue
        if not _is_class_ref(node):
            continue
        parent = parents.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            continue
        if node in annotations:
            continue
        violations.append(f"{path}:{getattr(node, 'lineno', 0)}: reference other than a call")
    return violations


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for directory in _SCANNED_DIRS:
        files.extend(sorted((_REPO_ROOT / directory).rglob("*.py")))
    return files


def _relative(path: Path) -> str:
    return path.relative_to(_REPO_ROOT).as_posix()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --- T1〜T3: シグネチャと実行時の動作 ---------------------------------------------------


def _build(tmp_path: Path, **kwargs: object) -> LineNotificationService:
    store_dir = tmp_path / "local_store"
    return LineNotificationService(
        line_client=object(),  # type: ignore[arg-type]
        notification_log_repository=NotificationLogRepository(store_dir=store_dir),
        recommendation_repository=RecommendationRepository(store_dir=store_dir),
        config=load_config(),
        holdings_snapshot_repository=HoldingsSnapshotRepository(store_dir=store_dir),
        daily_notification_priority_repository=DailyNotificationPriorityRepository(
            store_dir=store_dir
        ),
        **kwargs,  # type: ignore[arg-type]
    )


def test_t1_claim_repository_is_keyword_only_without_default() -> None:
    parameter = inspect.signature(LineNotificationService.__init__).parameters[_ARG_NAME]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_t2_omitting_the_claim_repository_raises_type_error(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match=_ARG_NAME):
        _build(tmp_path)


def test_t3_explicit_none_disables_claims_and_a_repository_enables_them(
    tmp_path: Path,
) -> None:
    disabled = _build(tmp_path, notification_claim_repository=None)
    enabled = _build(
        tmp_path, notification_claim_repository=NotificationClaimRepository(store_dir=tmp_path)
    )
    validation = _build(
        tmp_path,
        notification_claim_repository=NotificationClaimRepository(store_dir=tmp_path),
        execution_context=ExecutionContext(mode=ExecutionMode.VALIDATION),
    )

    assert disabled._claims_enabled() is False
    assert enabled._claims_enabled() is True
    assert validation._claims_enabled() is False


# --- T4〜T6: src と scripts の検査 ----------------------------------------------------


def test_t4_production_build_sites_match_the_expected_list_exactly() -> None:
    found: dict[tuple[str, str], int] = {}
    for path in _scanned_files():
        for site in find_build_sites(_read(path), _relative(path)):
            key = (site.path, site.function)
            found[key] = found.get(key, 0) + 1

    assert found == _EXPECTED_BUILD_SITES
    assert sum(found.values()) == 11


def test_t5_every_production_build_site_passes_a_real_repository() -> None:
    violations: list[str] = []
    checked = 0
    for path in _scanned_files():
        source = _read(path)
        checked += len(find_build_sites(source, _relative(path)))
        violations.extend(build_site_violations(source, _relative(path)))

    assert checked == 11
    assert violations == []


def test_t6_no_other_references_to_the_class_in_production_code() -> None:
    violations: list[str] = []
    for path in _scanned_files():
        if _relative(path) == _DEFINING_FILE:
            continue
        violations.extend(other_reference_violations(_read(path), _relative(path)))

    assert violations == []


# --- T7: 判定の自己検査(合成の source) -------------------------------------------------

_IMPORTS = (
    "from jstock_advisor.infrastructure.local_repository.notification_claim_repository "
    "import NotificationClaimRepository\n"
    "from jstock_advisor.services.line_notification_service import LineNotificationService\n"
)


def _wrap(body: str) -> str:
    return _IMPORTS + "def build(flag, repo, kwargs):\n" + body


_GOOD = (
    "    return LineNotificationService("
    "a=1, notification_claim_repository=NotificationClaimRepository())\n"
)


def test_t7_good_source_has_no_violations() -> None:
    source = _wrap(_GOOD)

    assert [site.function for site in find_build_sites(source, "x.py")] == ["build"]
    assert build_site_violations(source, "x.py") == []
    assert other_reference_violations(source, "x.py") == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("    return LineNotificationService(a=1)\n", "is not passed by keyword"),
        (
            "    return LineNotificationService(a=1, notification_claim_repository=None)\n",
            "is not a direct",
        ),
        (
            "    return LineNotificationService(a=1, notification_claim_repository=repo)\n",
            "is not a direct",
        ),
        (
            "    return LineNotificationService(\n"
            "        a=1,\n"
            "        notification_claim_repository="
            "NotificationClaimRepository() if flag else None,\n"
            "    )\n",
            "is not a direct",
        ),
        (
            "    return LineNotificationService(\n"
            "        a=1, notification_claim_repository=NotificationClaimRepository(store_dir=1)\n"
            "    )\n",
            "is not a direct",
        ),
        (
            "    return LineNotificationService(\n"
            "        a=1, **kwargs, notification_claim_repository=NotificationClaimRepository()\n"
            "    )\n",
            "** expansion",
        ),
        (
            "    return LineNotificationService(\n"
            "        1, notification_claim_repository=NotificationClaimRepository()\n"
            "    )\n",
            "positional arguments",
        ),
        (
            "    return mod.LineNotificationService(a=1)\n",
            "is not passed by keyword",
        ),
    ],
    ids=[
        "omitted",
        "none",
        "variable",
        "conditional",
        "repository_with_arguments",
        "star_expansion",
        "positional",
        "module_attribute",
    ],
)
def test_t7_build_site_violations_are_detected(body: str, expected: str) -> None:
    violations = build_site_violations(_wrap(body), "x.py")

    assert any(expected in violation for violation in violations), violations


def test_t7_repository_class_imported_from_elsewhere_is_detected() -> None:
    source = (
        "from somewhere_else import NotificationClaimRepository\n"
        "from jstock_advisor.services.line_notification_service import LineNotificationService\n"
        "def build():\n" + _GOOD
    )

    assert any("is not imported from" in v for v in build_site_violations(source, "x.py"))


@pytest.mark.parametrize(
    "source",
    [
        "from jstock_advisor.services.line_notification_service import "
        "LineNotificationService as Svc\n",
        "import jstock_advisor.services.line_notification_service.LineNotificationService as Svc\n",
        _IMPORTS + "class Child(LineNotificationService):\n    pass\n",
        _IMPORTS + "factory = LineNotificationService\n",
        _IMPORTS + "def build(make):\n    return make(LineNotificationService)\n",
        _IMPORTS
        + "def build():\n    return LineNotificationService.__new__(LineNotificationService)\n",
    ],
    ids=["import_alias", "module_import_alias", "subclass", "assignment", "argument", "dunder_new"],
)
def test_t7_other_references_are_detected(source: str) -> None:
    assert other_reference_violations(source, "x.py") != []


def test_t7_annotations_and_plain_imports_are_allowed() -> None:
    source = _IMPORTS + (
        "def build(service: LineNotificationService) -> LineNotificationService:\n"
        "    other: list[LineNotificationService] = [service]\n"
        "    return other[0]\n"
    )

    assert other_reference_violations(source, "x.py") == []
