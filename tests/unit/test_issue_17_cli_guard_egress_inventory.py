"""AI の CLI 実行の安全装置(Issue #8)を、迂回する経路の追加から見張る検査(Issue #17)。

1. 外へ出る手段の一覧(O1)
   src の全 file を AST で読み、外へ出る手段(下の `_CAPABILITY_MODULES` などで定義)を
   file・囲む関数・呼ぶもの・キーワード引数の名前ごとに数え、`_EXPECTED_INVENTORY` と完全一致で
   固定する。import は解決してから見る(`import a as b`・`from a import b as c`・
   `import os, subprocess` は全て元の名前で数える)。

   手段を足す正当な変更(新しい HTTP の取得など)でも落ちる。そのときは一覧へ足し、理由を PR に
   書く(docs/operations_manual.md 44.6)。

   **この検査で拾えない書き方**(`test_limits_are_not_detected` が、拾えないことを固定する):
     - 一覧に無い手段: 検査は一覧(`_CAPABILITY_MODULES`・`_ATTRIBUTES`・`_BUILTINS`)にある
       手段だけを数える。一覧に無い module(標準の module・第三者のライブラリの新しい import)
       からの送信や、文字列のコードの実行は拾わない。新しい依存を足すときは、一覧を見直す
     - 動的な名前: `getattr` / `setattr` の第 2 引数が計算された文字列、`vars()`・`__dict__` 経由、
       `sys.modules[...]` の参照
     - 組み込み・実行環境への別の入口: `globals()`・関数の `__globals__` の
       `'__builtins__'` の key、frame の `f_builtins`(`sys._getframe()`・
       `inspect.currentframe()`)、module の loader(`__loader__`・`__spec__.loader`)、
       `object.__subclasses__()` から import 済みの class へたどる書き方
     - ライブラリの内部: 依存するライブラリが中で開く接続・thread・子プロセス(src の外は数えない)
     - 固定した呼出箇所の中身: URL・header・本文・`method` の値の変更
     - src の外: `scripts/`・`tests/`・`infra/` のコード、entry point による plugin
     - 実行時に作るコード: pickle の読込、`types.FunctionType` などでの関数の組立
     - 既に一覧にある手段の使い方の変化(例: 一覧の thread が CLI から届くようになる変更)

2. 装置を差し込んだ状態での実行(O2)
   (1) botocore の全 service の全操作を、差し込んだ `BaseClient._make_api_call` から呼ぶ。
       元の関数へ届くのは、装置の許可の一覧(`ALLOWED_OPERATIONS`)だけ。許可の一覧は装置の
       定数から読み、ここに literal を重ねない(10 件の固定は #8 のテストが持つ。MANAGER の
       判断 1 = 案 A)。
   (2) main thread 以外(`threading.Thread`・`ThreadPoolExecutor`・`asyncio.to_thread`)からの
       呼出も拒否する。CLI の root からも、終了コード 5 で終わる。
   (3) 許可の目印を、子プロセスの OS の環境変数として渡し、読込の箇所を通して判定を見る。

3. botocore が裏で呼ぶ操作(O5。MANAGER の判断 2 = 案 A)
   S3 の region の確認(HeadBucket)と、endpoint の発見(DescribeEndpoints)は、botocore が
   client の操作として `_make_api_call` から呼ぶため、装置の判定を受けて拒否される。偽の資格情報・
   偽の region で、AWS・moto を使わない。★ botocore の更新でこのテストが落ちたら、手順書 44.5 の
   記述を見直す合図である ★(botocore の内部の呼び方が変わった)。

4. 読むつもりのコマンドの途中の拒否(O6)
   `analyze buy-candidates` は、判定の結果を保存する(`RecommendationRepository.save`)。
   `AWS_LAMBDA_FUNCTION_NAME` がある状態では DynamoDB へ書くため、その時点で拒否され、終了コード 5
   で終わる(手順書 44.3)。

時間意味論: 時計・営業日・timezone を扱わない(TIME_SEMANTICS_IMPACT = NO。#8 のテストと同じ)。
AWS・moto・ネットワークは使わない。値は全て架空。
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
import typer
from botocore.client import BaseClient
from botocore.discovery import EndpointDiscoveryManager
from botocore.session import Session
from botocore.utils import S3RegionRedirectorv2
from typer.testing import CliRunner

from jstock_advisor.cli import ai_execution, analyze, holding_decision, production_write_guard
from jstock_advisor.cli.ai_execution import ExecutionKind
from jstock_advisor.cli.main import app
from tests.factories import build_recommendation

_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "src" / "jstock_advisor"
_REGION = "ap-northeast-1"
_RUNNER = CliRunner()

# --- 1. 外へ出る手段の一覧(O1) -------------------------------------------------------------

#: import の解決後の完全名が、これら(またはその下)なら手段。
_CAPABILITY_MODULES = frozenset(
    {
        "socket",
        "ssl",
        "http.client",
        "urllib.request",
        "urllib3",
        "requests",
        "httpx",
        "aiohttp",
        "curl_cffi",
        "pycurl",
        "ftplib",
        "smtplib",
        "telnetlib",
        "xmlrpc.client",
        "websocket",
        "websockets",
        "subprocess",
        "multiprocessing",
        "pty",
        "threading",
        "_thread",
        "concurrent.futures",
        "asyncio",
        "atexit",
        "signal",
        "ctypes",
        "importlib",
        # 外へ送る標準の module と、文字列のコードを実行する標準の module(Issue #17 C2)。
        "logging.handlers",
        "imaplib",
        "poplib",
        "nntplib",
        "webbrowser",
        "urllib.robotparser",
        "code",
        "timeit",
        "pdb",
        "cProfile",
        "profile",
        # `builtins.__import__`・`builtins.exec`・`from builtins import __import__ as f` は、
        # 名前としての呼出(`_BUILTINS`)では拾えない。module として数える(Issue #17 C1)。
        "builtins",
        "botocore.endpoint",
        "botocore.httpsession",
        "botocore.awsrequest",
    }
)
#: `os` の属性のうち、子プロセス・別の実行を起こすもの(前方一致)。
_OS_PREFIXES = ("system", "popen", "fork", "forkpty", "posix_spawn", "startfile", "exec", "spawn")
#: botocore・装置の内部へ届く属性名。同じ文字列の定数も数える(`getattr(x, "_make_api_call")`)。
_ATTRIBUTES = frozenset(
    {
        "_make_api_call",
        "_make_request",
        "_endpoint",
        "make_request",
        "_send",
        "generate_presigned_url",
        "generate_presigned_post",
        "URLLib3Session",
        "AWSRequest",
        "_post_messages",
    }
)
_BUILTINS = frozenset({"__import__", "eval", "exec", "compile"})
#: 組み込みの名前空間そのもの。`__builtins__['__import__']`・`__builtins__.__import__` は、名前と
#: しての呼出(`_BUILTINS`)でも module(`builtins`)でも拾えないので、名前の参照を数える(Issue #17)。
_BUILTINS_NAMESPACE = "__builtins__"

#: 1 件 = (種類, 囲む関数, 手段, キーワード引数の名前〔呼出でなければ "-"〕)。
_Use = tuple[str, ...]


def _is_capability(dotted: str) -> bool:
    if any(dotted == m or dotted.startswith(m + ".") for m in _CAPABILITY_MODULES):
        return True
    if dotted.startswith("os."):
        return dotted[3:].split(".")[0].startswith(_OS_PREFIXES)
    return False


def _keywords(call: ast.Call | None) -> str:
    if call is None:
        return "-"
    return ",".join(sorted(k.arg or "**" for k in call.keywords))


class _Scanner(ast.NodeVisitor):
    """1 file の手段を数える。名前は import を解決してから見る。"""

    def __init__(self, module: str, is_package: bool) -> None:
        self._package = module.split(".") if is_package else module.split(".")[:-1]
        self._aliases: dict[str, str] = {}
        self._scope: list[str] = []
        self._calls: dict[int, ast.Call] = {}
        self._inner: set[int] = set()
        self.found: Counter[_Use] = Counter()

    def _where(self) -> str:
        return ".".join(self._scope) or "<module>"

    def _add(self, *use: str) -> None:
        self.found[(use[0], self._where(), *use[1:])] += 1

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname:
                self._aliases[alias.asname] = alias.name
            else:
                head = alias.name.split(".")[0]
                self._aliases[head] = head
            if _is_capability(alias.name):
                self._add("import", alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = node.module or ""
        if node.level:
            package = self._package[: len(self._package) - (node.level - 1)]
            base = ".".join([*package, base] if base else package)
        for alias in node.names:
            full = f"{base}.{alias.name}"
            self._aliases[alias.asname or alias.name] = full
            if _is_capability(full) or alias.name in _ATTRIBUTES:
                self._add("import", full)

    def _visit_scope(self, node: ast.AST, name: str) -> None:
        self._scope.append(name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node, node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        self._calls[id(node.func)] = node
        func = node.func
        if isinstance(func, ast.Name) and func.id in _BUILTINS and func.id not in self._aliases:
            self._add("call", func.id, _keywords(node))
        self.generic_visit(node)

    def _resolve(self, node: ast.AST) -> str | None:
        names: list[str] = []
        while isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name) or node.id not in self._aliases:
            return None
        return ".".join([self._aliases[node.id], *reversed(names)])

    def _use(self, node: ast.AST) -> None:
        if id(node) in self._inner:
            return  # 属性の連鎖の途中。連鎖の外側で 1 回だけ数える
        dotted = self._resolve(node)
        if dotted is not None and _is_capability(dotted):
            self._add("use", dotted, _keywords(self._calls.get(id(node))))

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _ATTRIBUTES:
            self._add("attribute", node.attr)
        self._use(node)
        self._inner.add(id(node.value))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        # 組み込みの関数を、呼ばずに値として使う書き方(`e = eval`・`map(exec, …)`)も数える。
        # 名前として直接呼ぶ形は `visit_Call` が数えるので、ここでは重ねない(Issue #17 H1)。
        if node.id in _BUILTINS and node.id not in self._aliases and id(node) not in self._calls:
            self._add("name", node.id)
        if node.id == _BUILTINS_NAMESPACE and node.id not in self._aliases:
            self._add("name", node.id)
        if node.id in self._aliases:
            self._use(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and node.value in _ATTRIBUTES:
            self._add("string", node.value)


def _scan_source(source: str, module: str = "jstock_advisor.sample") -> Counter[_Use]:
    scanner = _Scanner(module, is_package=False)
    scanner.visit(ast.parse(source))
    return scanner.found


def _inventory(root: Path) -> dict[str, dict[_Use, int]]:
    out: dict[str, dict[_Use, int]] = {}
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        is_package = path.name == "__init__.py"
        parts = relative.with_suffix("").parts
        module = ".".join(["jstock_advisor", *(parts[:-1] if is_package else parts)])
        scanner = _Scanner(module, is_package)
        scanner.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if scanner.found:
            out[relative.as_posix()] = dict(scanner.found)
    return out


_URLLIB = "urllib.request"
#: 今の main の実測(設計 issuecomment-7339315159 の 3.2、宣言の時の数え直しと同じ 7 file)。
_EXPECTED_INVENTORY: dict[str, dict[_Use, int]] = {
    "cli/production_write_guard.py": {
        ("attribute", "_installed", "_make_api_call"): 3,
        ("attribute", "_installed", "_post_messages"): 3,
    },
    "infrastructure/edinet/client.py": {
        ("import", "<module>", _URLLIB): 1,
        ("use", "EdinetClient.list_documents", f"{_URLLIB}.urlopen", "timeout"): 1,
        ("use", "EdinetClient.download_document_zip", f"{_URLLIB}.urlopen", "timeout"): 1,
    },
    "infrastructure/github/client.py": {
        ("import", "<module>", _URLLIB): 1,
        ("use", "GithubIssueClient._request", f"{_URLLIB}.Request", "data,headers,method"): 1,
        ("use", "GithubIssueClient._request", f"{_URLLIB}.urlopen", "timeout"): 1,
    },
    "infrastructure/line/client.py": {
        ("import", "<module>", _URLLIB): 1,
        ("use", "_post_messages", f"{_URLLIB}.Request", "data,headers,method"): 1,
        ("use", "_post_messages", f"{_URLLIB}.urlopen", "timeout"): 1,
    },
    # Issue #52: ローカル実装の Lock だけ(weekly_evaluation_aggregate_store と同じ型)
    "infrastructure/evaluation_schedule_store.py": {
        ("import", "<module>", "threading"): 1,
        ("use", "LocalEvaluationScheduleStore.__init__", "threading.Lock", ""): 1,
    },
    "infrastructure/weekly_evaluation_aggregate_store.py": {
        ("import", "<module>", "threading"): 1,
        ("use", "LocalWeeklyEvaluationAggregateStore.__init__", "threading.Lock", ""): 1,
    },
    "services/allocation_shadow_service.py": {
        ("import", "<module>", "threading"): 1,
        ("use", "call_with_timeout", "threading.Thread", "daemon,name,target"): 1,
    },
    "services/candidate_universe_downloader.py": {
        ("import", "<module>", _URLLIB): 1,
        ("use", "_fetch", f"{_URLLIB}.Request", "headers"): 1,
        ("use", "_fetch", f"{_URLLIB}.urlopen", "timeout"): 1,
    },
}


def test_egress_inventory_is_fixed() -> None:
    """src の外へ出る手段は、一覧の file・呼出箇所だけにある(足すときは一覧と PR の理由を更新)。"""
    assert _inventory(_SRC) == _EXPECTED_INVENTORY


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("from requests import get\n", id="from-requests"),
        pytest.param("import curl_cffi\n", id="curl-cffi"),
        pytest.param("import urllib.request\nurllib.request.build_opener()\n", id="build-opener"),
        pytest.param("import socket\n", id="socket"),
        pytest.param(
            "from urllib.request import urlopen as fetch\ndef f():\n    fetch('x')\n", id="alias"
        ),
        pytest.param("from subprocess import run\n", id="from-subprocess"),
        pytest.param("import os, subprocess\n", id="two-on-one-line"),
        pytest.param("import os\nos.popen('x')\n", id="os-popen"),
        pytest.param("from os import system\n", id="from-os-system"),
        pytest.param("def f(client):\n    client._endpoint.make_request(1)\n", id="endpoint"),
        pytest.param(
            "from botocore.client import BaseClient\ncall = BaseClient._make_api_call\n",
            id="prebound",
        ),
        pytest.param(
            "from botocore.client import BaseClient\ngetattr(BaseClient, '_make_api_call')\n",
            id="getattr-literal",
        ),
        pytest.param("import threading\nthreading.Thread(target=print)\n", id="thread"),
        pytest.param("import atexit\natexit.register(print)\n", id="atexit"),
        pytest.param(
            "from concurrent.futures import ThreadPoolExecutor\nThreadPoolExecutor()\n", id="pool"
        ),
        pytest.param("import importlib\nimportlib.import_module('x')\n", id="importlib"),
        pytest.param("__import__('x')\n", id="dunder-import"),
        pytest.param("import builtins\nbuiltins.__import__('x')\n", id="builtins-import"),
        pytest.param("import builtins\nbuiltins.exec('x')\n", id="builtins-exec"),
        pytest.param(
            "from builtins import __import__ as imp\nimp('x')\n", id="from-builtins-import"
        ),
        pytest.param("__builtins__['__import__']('x')\n", id="builtins-namespace-item"),
        pytest.param("__builtins__.__import__('x')\n", id="builtins-namespace-attribute"),
        pytest.param("e = eval\ne('x')\n", id="builtin-as-value"),
        pytest.param("list(map(exec, ['x']))\n", id="builtin-as-argument"),
        pytest.param("import operator\noperator.call(eval, 'x')\n", id="builtin-via-operator"),
        pytest.param(
            "from logging.handlers import HTTPHandler\nHTTPHandler('h', '/')\n",
            id="logging-http-handler",
        ),
        pytest.param(
            "import logging.handlers\nlogging.handlers.SocketHandler\n", id="logging-socket"
        ),
        pytest.param("import imaplib\nimaplib.IMAP4_SSL('h')\n", id="imaplib"),
        pytest.param("import poplib\npoplib.POP3('h')\n", id="poplib"),
        pytest.param("import nntplib\n", id="nntplib"),
        pytest.param("import webbrowser\nwebbrowser.open('u')\n", id="webbrowser"),
        pytest.param(
            "from urllib import robotparser\nrobotparser.RobotFileParser\n", id="robotparser"
        ),
        pytest.param("import code\ncode.InteractiveInterpreter().runsource('x')\n", id="code"),
        pytest.param("import timeit\ntimeit.timeit('x')\n", id="timeit"),
        pytest.param("import pdb\npdb.run('x')\n", id="pdb"),
        pytest.param("import cProfile\ncProfile.run('x')\n", id="cprofile"),
        pytest.param("import profile\nprofile.run('x')\n", id="profile"),
        pytest.param("import ctypes\n", id="ctypes"),
        pytest.param("import multiprocessing as mp\nmp.Process()\n", id="multiprocessing"),
    ],
)
def test_each_way_of_writing_is_detected(source: str) -> None:
    """O1 の書き方(別名・from・1 行に複数・事前の束縛・文字列の属性名など)を拾う。"""
    assert _scan_source(source), source


def test_a_relative_import_is_resolved() -> None:
    scanner = _Scanner("jstock_advisor.infrastructure.sample", is_package=False)
    scanner.visit(ast.parse("from .line.client import _post_messages\nfrom .. import cli\n"))
    assert scanner.found == Counter(
        {("import", "<module>", "jstock_advisor.infrastructure.line.client._post_messages"): 1}
    )


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "from botocore.client import BaseClient\n"
            "name = '_make' + '_api_call'\ngetattr(BaseClient, name)\n",
            id="computed-getattr",
        ),
        pytest.param("x = vars(object)\nx['anything']\n", id="vars"),
        pytest.param("import pickle\npickle.loads(b'')\n", id="pickle"),
        pytest.param("import types\ntypes.FunctionType\n", id="function-type"),
        pytest.param("import sys\nsys.modules['socket']\n", id="sys-modules"),
        pytest.param("globals()['__builtins__']\n", id="globals-key"),
        pytest.param("def f():\n    pass\nf.__globals__['__builtins__']\n", id="function-globals"),
        pytest.param("import sys\nsys._getframe().f_builtins\n", id="frame-builtins"),
        pytest.param("import inspect\ninspect.currentframe().f_builtins\n", id="inspect-frame"),
        pytest.param("__loader__.load_module('socket')\n", id="module-loader"),
        pytest.param("__spec__.loader\n", id="spec-loader"),
        pytest.param("object.__subclasses__()\n", id="subclasses"),
        pytest.param("import paramiko\nparamiko.SSHClient().connect('h')\n", id="unlisted-library"),
    ],
)
def test_limits_are_not_detected(source: str) -> None:
    """docstring と手順書 44.6 に「拾えない」と書いた書き方は、実際に拾わない(記述と一致)。"""
    assert not _scan_source(source), source


def test_a_new_call_in_a_listed_function_changes_the_count() -> None:
    """一覧にある関数の中でも、呼出を 1 つ足す・キーワード引数を足すと数が変わる。"""
    base = "import urllib.request\ndef f():\n    urllib.request.urlopen('x', timeout=1)\n"
    twice = base + "    urllib.request.urlopen('y', timeout=1)\n"
    with_data = base.replace("timeout=1", "data=b'', timeout=1")
    assert _scan_source(base) != _scan_source(twice)
    assert _scan_source(base) != _scan_source(with_data)


def test_a_new_call_through_an_existing_alias_changes_the_count() -> None:
    """既にある別名(`from ... import ... as`)経由の呼出を足しても数が変わる(解決が要る)。"""
    base = "from urllib.request import urlopen as fetch\ndef f():\n    fetch('x')\n"
    twice = base + "    fetch('y')\n"
    assert _scan_source(base) != _scan_source(twice)
    assert ("use", "f", "urllib.request.urlopen", "") in _scan_source(base)


# --- 2. 装置を差し込んだ状態での実行(O2) ---------------------------------------------------


def _client(service: str) -> Any:
    """`guarded_call` が読むのは service の名前だけ。"""
    return SimpleNamespace(
        meta=SimpleNamespace(service_model=SimpleNamespace(service_name=service))
    )


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str]]]:
    """装置を通り抜けて、元の `_make_api_call`(記録だけの代役)へ届いた操作。"""
    calls: list[tuple[str, str]] = []

    def record(client: Any, operation_name: str, api_params: Any) -> Any:
        calls.append((client.meta.service_model.service_name, operation_name))
        return {}

    monkeypatch.setattr(BaseClient, "_make_api_call", record)
    monkeypatch.setattr(production_write_guard._State, "rejected", False)
    yield calls


def _call(service: str, operation: str) -> bool:
    """差し込まれた関数から呼ぶ。拒否なら False。"""
    try:
        BaseClient._make_api_call(_client(service), operation, {})  # type: ignore[attr-defined]
    except production_write_guard.AiProductionWriteRejected:
        return False
    return True


def test_only_the_allowed_operations_pass_the_installed_guard(
    reached: list[tuple[str, str]],
) -> None:
    """O2 (1): 全 service の全操作のうち、元の関数へ届くのは許可の一覧だけ。"""
    session = Session()
    services = session.get_available_services()
    assert len(services) > 300
    with production_write_guard._installed():
        for service in services:
            for operation in session.get_service_model(service).operation_names:
                _call(service, operation)
        _call("new-service", "GetItem")
        _call("dynamodb", "SomeNewOperation")
    assert sorted(reached) == sorted(production_write_guard.ALLOWED_OPERATIONS)
    assert production_write_guard._State.rejected


def _in_thread(target: Callable[[], bool]) -> list[bool]:
    results: list[bool] = []
    thread = threading.Thread(target=lambda: results.append(target()))
    thread.start()
    thread.join()
    return results


def _in_pool(target: Callable[[], bool]) -> list[bool]:
    with ThreadPoolExecutor(max_workers=1) as pool:
        return [pool.submit(target).result()]


def _in_to_thread(target: Callable[[], bool]) -> list[bool]:
    return [asyncio.run(asyncio.to_thread(target))]


@pytest.mark.parametrize("runner", [_in_thread, _in_pool, _in_to_thread])
def test_a_call_from_another_thread_is_rejected(
    reached: list[tuple[str, str]], runner: Callable[[Callable[[], bool]], list[bool]]
) -> None:
    """O2 (2): main thread 以外からの書込も拒否し、拒否の印を立てる。"""
    with production_write_guard._installed():
        assert runner(lambda: _call("dynamodb", "PutItem")) == [False]
        assert production_write_guard._State.rejected
    assert reached == []


def test_a_command_that_writes_from_a_thread_ends_with_code_5(
    reached: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """O2 (2): コマンドが thread を起こして書き、拒否を握りつぶしても、終了コード 5 で終わる。"""

    def write_from_a_thread(*_a: Any) -> Any:
        def write() -> None:
            # 拒否を握りつぶす下位のコードの代役。
            with contextlib.suppress(BaseException):
                _call("dynamodb", "PutItem")

        thread = threading.Thread(target=write)
        thread.start()
        thread.join()
        raise typer.Exit(code=0)

    monkeypatch.setattr(holding_decision, "InvestmentThesisService", write_from_a_thread)
    monkeypatch.setattr(ai_execution, "EXECUTION_KIND", ExecutionKind.RESTRICTED_AI)
    result = _RUNNER.invoke(app, ["holding-decision", "show-thesis", "1234"])
    assert result.exit_code == production_write_guard.EXIT_REJECTED, result.output
    assert reached == []

    monkeypatch.setattr(ai_execution, "EXECUTION_KIND", ExecutionKind.HUMAN)  # 対照: 人間は書く
    assert _RUNNER.invoke(app, ["holding-decision", "show-thesis", "1234"]).exit_code == 0
    assert reached == [("dynamodb", "PutItem")]


_PROBE = (
    "import os;"
    "from jstock_advisor.cli import ai_execution as a;"
    "print(a.EXECUTION_KIND.value);"
    "print(repr(os.environ.get(a.PERMIT_VARIABLE)))"
)


def _kind_in_a_child(permit: str) -> str:
    removed = {*ai_execution.AI_MARKERS, ai_execution.PERMIT_VARIABLE}
    env = {name: value for name, value in os.environ.items() if name not in removed}
    env.update(
        PYTHONPATH=str(_REPO / "src"),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        CLAUDECODE="1",
        **{ai_execution.PERMIT_VARIABLE: permit},
    )
    result = subprocess.run(  # noqa: S603 - 自分の interpreter で固定の短いコードを動かす
        [sys.executable, "-c", _PROBE],
        env=env,
        cwd=_REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    kind, seen = result.stdout.splitlines()
    if seen != repr(permit):
        pytest.skip(f"この OS では値をそのまま渡せない: {seen}")
    return kind


@pytest.mark.parametrize(
    ("permit", "expected"),
    [
        pytest.param("DEVELOPER_WITH_DEPLOY", "PERMITTED_AI", id="exact"),
        pytest.param(" DEVELOPER_WITH_DEPLOY", "RESTRICTED_AI", id="leading-space"),
        pytest.param("DEVELOPER_WITH_DEPLOY ", "RESTRICTED_AI", id="trailing-space"),
        pytest.param("developer_with_deploy", "RESTRICTED_AI", id="lower-case"),
        pytest.param("DEVELOPER_WITH_DEPLOY_X", "RESTRICTED_AI", id="longer"),
        pytest.param("DEVELOPER", "RESTRICTED_AI", id="prefix"),
        pytest.param("", "RESTRICTED_AI", id="empty"),
    ],
)
def test_the_permit_read_from_the_os_environment_must_match_exactly(
    permit: str, expected: str
) -> None:
    """O2 (3): 読込の箇所を通して、許可は完全一致だけ(加工・前方一致・大文字小文字を許さない)。"""
    assert _kind_in_a_child(permit) == expected


# --- 3. botocore が裏で呼ぶ操作(O5) ---------------------------------------------------------


@pytest.fixture
def decided(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """装置の判定に渡った (service, 操作)。"""
    seen: list[tuple[str, str]] = []
    original = production_write_guard.is_allowed

    def spy(service: str, operation: str) -> bool:
        seen.append((service, operation))
        return original(service, operation)

    monkeypatch.setattr(production_write_guard, "is_allowed", spy)
    return seen


@pytest.fixture
def fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_PROFILE", "AWS_LAMBDA_FUNCTION_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)


def test_the_s3_region_check_is_rejected(
    fake_credentials: None, reached: list[tuple[str, str]], decided: list[tuple[str, str]]
) -> None:
    """S3 の region の確認は HeadBucket を呼び、許可に無いので拒否される(手順書 44.5)。"""
    client = boto3.client("s3", region_name=_REGION)
    redirector = S3RegionRedirectorv2(None, client)
    failed_response: Any = (None, {"ResponseMetadata": {"HTTPHeaders": {}}})
    with (
        production_write_guard._installed(),
        pytest.raises(production_write_guard.AiProductionWriteRejected),
    ):
        redirector.get_bucket_region("issue17-fake-bucket", failed_response)
    assert decided == [("s3", "HeadBucket")]
    assert reached == []


def test_endpoint_discovery_is_rejected(
    fake_credentials: None, reached: list[tuple[str, str]], decided: list[tuple[str, str]]
) -> None:
    """endpoint の発見は DescribeEndpoints を呼び、許可に無いので拒否される(手順書 44.5)。"""
    client = boto3.client("dynamodb", region_name=_REGION)
    manager = EndpointDiscoveryManager(client)
    with (
        production_write_guard._installed(),
        pytest.raises(production_write_guard.AiProductionWriteRejected),
    ):
        manager.describe_endpoint(Operation="GetItem", Identifiers={})
    assert decided == [("dynamodb", "DescribeEndpoints")]
    assert reached == []


# --- 4. 読むつもりのコマンドの途中の拒否(O6) -------------------------------------------------


class _OneRecommendation:
    """判定の結果を 1 件だけ返す代役(日付・市場のデータに依らない)。"""

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def analyze(self, code: str, _now: Any) -> Any:
        return SimpleNamespace(
            data_error=None,
            recommendation=build_recommendation(stock_code=code, stock_name="架空銘柄"),
        )


def test_buy_candidates_is_rejected_when_it_saves_the_result(
    fake_credentials: None,
    reached: list[tuple[str, str]],
    decided: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`analyze buy-candidates` は結果の保存(DynamoDB への書込)で拒否され、終了コード 5(44.3)。"""
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "issue17-fake")
    monkeypatch.setenv("AWS_DEFAULT_REGION", _REGION)
    monkeypatch.setattr(analyze, "BuySignalService", _OneRecommendation)
    monkeypatch.setattr(ai_execution, "EXECUTION_KIND", ExecutionKind.RESTRICTED_AI)

    result = _RUNNER.invoke(app, ["analyze", "buy-candidates", "0000"])

    assert result.exit_code == production_write_guard.EXIT_REJECTED, result.output
    denied = [d for d in decided if d not in production_write_guard.ALLOWED_OPERATIONS]
    assert denied[:1] == [("dynamodb", "PutItem")]
    assert set(reached) <= production_write_guard.ALLOWED_OPERATIONS
    assert "[BUY" not in result.stdout  # 結果の表示は保存の後のため、出ていない

    # 対照: 人間の実行では、同じ保存が書込として届く。
    reached.clear()
    monkeypatch.setattr(ai_execution, "EXECUTION_KIND", ExecutionKind.HUMAN)
    assert _RUNNER.invoke(app, ["analyze", "buy-candidates", "0000"]).exit_code == 0
    assert ("dynamodb", "PutItem") in reached
