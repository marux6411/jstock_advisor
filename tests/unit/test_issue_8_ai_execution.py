"""CLI の AI 判定の契約テスト(Issue #8)。

固定するもの
  ・AI の目印・許可の目印・AWS_LAMBDA_FUNCTION_NAME の全組合せの判定
  ・判定が import 時に確定し、`.env` から許可にも解除にもならず、人間を止めないこと(子プロセス)
  ・テストの実行環境(AI の端末 / CI)によって、テストの結果が変わらないこと(conftest の fixture)

時間意味論: 時計・営業日・timezone を扱わない(TIME_SEMANTICS_IMPACT = NO)。
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from jstock_advisor.cli import ai_execution
from jstock_advisor.cli.ai_execution import ExecutionKind, classify

_REPO = Path(__file__).resolve().parents[2]
_MARKER_VALUES = (None, "", "  ", "1", "0")
_PERMIT_VALUES = (
    None,
    "",
    "  ",
    "DEVELOPER_WITH_DEPLOY",
    " DEVELOPER_WITH_DEPLOY ",
    "developer_with_deploy",
    "DEVELOPER",
)
_LAMBDA_VALUES = (None, "", "some-function")
_COMBINATIONS = list(
    itertools.product(_MARKER_VALUES, _MARKER_VALUES, _PERMIT_VALUES, _LAMBDA_VALUES)
)


def test_markers_and_permit_are_fixed() -> None:
    assert ai_execution.AI_MARKERS == ("CLAUDECODE", "AI_AGENT")
    assert ai_execution.PERMIT_VARIABLE == "JSTOCK_AI_PRODUCTION_ROLE"
    assert ai_execution.PERMIT_VALUE == "DEVELOPER_WITH_DEPLOY"


def test_every_combination_of_the_markers() -> None:
    assert len(_COMBINATIONS) == 525
    for claudecode, ai_agent, permit, function_name in _COMBINATIONS:
        values = {
            "CLAUDECODE": claudecode,
            "AI_AGENT": ai_agent,
            "JSTOCK_AI_PRODUCTION_ROLE": permit,
            "AWS_LAMBDA_FUNCTION_NAME": function_name,
        }
        environ = {name: value for name, value in values.items() if value is not None}
        if claudecode not in ("1", "0") and ai_agent not in ("1", "0"):
            expected = ExecutionKind.HUMAN
        elif permit == "DEVELOPER_WITH_DEPLOY":
            expected = ExecutionKind.PERMITTED_AI
        else:
            expected = ExecutionKind.RESTRICTED_AI
        assert classify(environ) is expected, environ


@pytest.mark.parametrize(
    "permit",
    ["1", "true", "DEVELOPER_WITH_DEPLOY_X", "XDEVELOPER_WITH_DEPLOY", "DEVELOPER_WITH_DEPLOY\n"],
)
def test_only_the_exact_value_permits(permit: str) -> None:
    environ = {"CLAUDECODE": "1", "JSTOCK_AI_PRODUCTION_ROLE": permit}
    assert classify(environ) is ExecutionKind.RESTRICTED_AI


# --- import 時に確定すること・.env(子プロセス。実物の .env は使わない) ---------------------


def _clean_env(**extra: str) -> dict[str, str]:
    removed = {*ai_execution.AI_MARKERS, ai_execution.PERMIT_VARIABLE}
    env = {name: value for name, value in os.environ.items() if name not in removed}
    return {**env, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", **extra}


@pytest.fixture(scope="module")
def copied_project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("issue8")
    shutil.copytree(
        _REPO / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info")
    )
    shutil.copytree(_REPO / "config", root / "config")
    return root


_PROBE = (
    "import os;"
    "import jstock_advisor.cli.main as m;"
    "from jstock_advisor.cli import ai_execution as a;"
    "assert os.path.realpath(m.__file__).startswith(os.path.realpath(os.environ['ISSUE8_ROOT']));"
    "print(a.EXECUTION_KIND.value, a.is_restricted(), os.environ.get('ISSUE8_SEEN'))"
)


def _probe(root: Path, dotenv: str, **extra: str) -> list[str]:
    (root / ".env").write_text("ISSUE8_SEEN=yes\n" + dotenv, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        env=_clean_env(PYTHONPATH=str(root / "src"), ISSUE8_ROOT=str(root), **extra),
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


@pytest.mark.parametrize(
    ("dotenv", "extra", "expected"),
    [
        pytest.param("", {}, "HUMAN", id="human"),
        pytest.param("CLAUDECODE=1\nAI_AGENT=x\n", {}, "HUMAN", id="marker-in-dotenv"),
        pytest.param("", {"CLAUDECODE": "1"}, "RESTRICTED_AI", id="ai"),
        pytest.param(
            "JSTOCK_AI_PRODUCTION_ROLE=DEVELOPER_WITH_DEPLOY\n",
            {"CLAUDECODE": "1"},
            "RESTRICTED_AI",
            id="permit-in-dotenv",
        ),
        pytest.param(
            "CLAUDECODE=\nAI_AGENT=\n", {"AI_AGENT": "x"}, "RESTRICTED_AI", id="clear-in-dotenv"
        ),
        pytest.param(
            "JSTOCK_AI_PRODUCTION_ROLE=\n",
            {"CLAUDECODE": "1", "JSTOCK_AI_PRODUCTION_ROLE": "DEVELOPER_WITH_DEPLOY"},
            "PERMITTED_AI",
            id="permitted",
        ),
    ],
)
def test_dotenv_neither_permits_nor_stops(
    copied_project: Path, dotenv: str, extra: dict[str, str], expected: str
) -> None:
    kind, restricted, seen = _probe(copied_project, dotenv, **extra)
    # `.env` が実際に読み込まれた上で、判定が変わらないこと。
    assert (kind, restricted, seen) == (expected, str(expected == "RESTRICTED_AI"), "yes")


# --- conftest の fixture(AI の端末でも CI でも同じ結果) -----------------------------------


def test_every_test_runs_as_human(request: pytest.FixtureRequest) -> None:
    assert "_human_execution_by_default" in request.fixturenames
    assert ai_execution.EXECUTION_KIND is ExecutionKind.HUMAN
    for name in (*ai_execution.AI_MARKERS, ai_execution.PERMIT_VARIABLE):
        assert name not in os.environ


_TARGET = "tests/unit/test_issue_8_ai_execution.py::test_every_test_runs_as_human"


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="no-marker"),
        pytest.param({"CLAUDECODE": "1", "AI_AGENT": "x"}, id="ai"),
        pytest.param(
            {"CLAUDECODE": "1", "JSTOCK_AI_PRODUCTION_ROLE": "DEVELOPER_WITH_DEPLOY"},
            id="permitted-ai",
        ),
    ],
)
def test_the_result_does_not_depend_on_the_terminal(extra: dict[str, str]) -> None:
    """CI には目印が無いため、目印のある端末を子プロセスで再現して、fixture の効果を確かめる。"""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", _TARGET],
        env=_clean_env(**extra),
        cwd=_REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
