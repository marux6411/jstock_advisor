"""旧#418(旧#275 層 3 の (a))G1: `Recommendation(...)` の本番の生成箇所の registry の完全一致。

背景:
    旧#366 の PR-0(tests/unit/test_issue_366_recommendation_factory_parity.py)は、src の構築箇所が
    渡す keyword 引数の積集合(ALWAYS)を factory が追随しているかを固定するが、構築箇所の『増減』は
    検出しない。渡す field の少ない構築箇所が 1 つ増えると ALWAYS が静かに縮み、縮んだ field は
    parity の保護から外れる。G1 は、生成箇所を (file, 外側の関数名) と関数内の件数で明示した
    registry
    (tests/support/recommendation_producers_registry.py)と、src の AST
    から導いた集合の完全一致を固定する。

固定するもの(設計 rev2 = 旧#418 の旧コメント …6315598977 +
設計レビュー PASS の旧コメント …6316996583 の SHOULD-1):
    R1  src から導いた (file, 関数名) → 件数 が registry と完全一致(増 → 『登録せよ』/ 減・改名 →
    『古い登録』/
        ★ 同じ関数内に 2 つ目が入れば件数が合わず落ちる ★)
    R2  registry の各 key の file が存在し、その関数内に実際に生成の呼び出しがある(古い登録)
    R3  各 key に 1 以上の件数と、非空の注記がある(登録に理由を要求する forcing function)
    R4  検出器自身の検査: 純関数にして合成 source で (a) 生成箇所を足す (b) 消す (c) 関数名を変える
        (d) 注記を空にする (e) 同じ関数内に 2 つ目を足す
        が検出されることを固定する(受入条件の観測方法)
    付記 旧#806 の走査器と件数が一致する(2 つの検出器の乖離を検出する)

★ 本テストは tests のみ。src は変更しない。値の『意味』・別名の import・getattr
経由の生成は対象外(registry の docstring)。
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

from tests.support.recommendation_producers_registry import PRODUCERS
from tests.unit.test_issue_366_recommendation_factory_parity import _src_sites

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "jstock_advisor"
_MODULE_LEVEL = "<module>"

Key = tuple[str, str]
Registry = dict[Key, tuple[int, str]]


def _is_recommendation_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "Recommendation"
    if isinstance(func, ast.Attribute):
        return func.attr == "Recommendation"
    return False


def producer_counts(source: str, label: str) -> Counter[Key]:
    """source 内の `Recommendation(...)` の呼び出しを、(label, 直近の外側の関数名)ごとに数える。

    関数の外(module 直下・class 本体)の呼び出しは `<module>` として数える。入れ子の関数は
    最も内側の関数名。行番号は使わない(行の移動で変わらない)。
    """
    counts: Counter[Key] = Counter()

    def visit(node: ast.AST, outer: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = outer
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = child.name
            if isinstance(child, ast.Call) and _is_recommendation_call(child):
                counts[(label, inner)] += 1
            visit(child, inner)

    visit(ast.parse(source), _MODULE_LEVEL)
    return counts


def derive_producers(root: Path) -> Counter[Key]:
    counts: Counter[Key] = Counter()
    for path in sorted(root.rglob("*.py")):
        label = path.relative_to(root).as_posix()
        counts.update(producer_counts(path.read_text(encoding="utf-8"), label))
    return counts


def compare(derived: Counter[Key], registry: Registry) -> dict[str, list[str]]:
    """derived と registry の差分。空なら一致。"""
    added = sorted(
        f"{f}::{fn}(件数 {n})" for (f, fn), n in derived.items() if (f, fn) not in registry
    )
    removed = sorted(f"{f}::{fn}" for (f, fn) in registry if (f, fn) not in derived)
    mismatch = sorted(
        f"{f}::{fn}(src {derived[(f, fn)]} 件 / registry {count} 件)"
        for (f, fn), (count, _note) in registry.items()
        if (f, fn) in derived and derived[(f, fn)] != count
    )
    return {"added": added, "removed": removed, "count_mismatch": mismatch}


def invalid_entries(registry: Registry) -> list[str]:
    """件数が 1 以上の整数でない・注記が空の key。"""
    return sorted(
        f"{f}::{fn}"
        for (f, fn), (count, note) in registry.items()
        if not isinstance(count, int) or isinstance(count, bool) or count < 1 or not note.strip()
    )


def _differences(diff: dict[str, list[str]]) -> int:
    return sum(len(v) for v in diff.values())


# --- R1〜R3: 実 src に適用 ------------------------------------------------------------------------


def test_r1_src_producers_equal_the_registry_exactly_including_counts() -> None:
    derived = derive_producers(_SRC_ROOT)
    assert derived, "src に Recommendation(...) の生成箇所が見つからない(AST の検出が壊れている)"
    diff = compare(derived, PRODUCERS)
    assert _differences(diff) == 0, (
        "Recommendation の生成箇所が registry と一致しない。"
        f"増えた(新しい生成箇所。registry へ登録し、factory の parity を確認): {diff['added']} / "
        f"減った・改名(古い登録): {diff['removed']} / "
        f"件数の不一致(同じ関数内の生成の増減): {diff['count_mismatch']}"
    )


def test_r2_every_registered_producer_exists_in_src() -> None:
    for (file, function), (count, _note) in PRODUCERS.items():
        path = _SRC_ROOT / file
        assert path.is_file(), f"registry の file が無い: {file}"
        found = producer_counts(path.read_text(encoding="utf-8"), file)[(file, function)]
        assert found >= 1, f"{file}::{function} に Recommendation(...) の呼び出しが無い(古い登録)"
        assert found == count, f"{file}::{function} の件数が違う: src {found} / registry {count}"


def test_r3_every_registry_entry_has_a_count_and_a_reason() -> None:
    assert invalid_entries(PRODUCERS) == []
    assert len(PRODUCERS) == 5  # 現在の生成箇所(AST の全数。設計 rev2 の測定と同じ)
    assert sum(count for count, _ in PRODUCERS.values()) == 5


def test_both_detectors_agree_on_the_number_of_construction_sites() -> None:
    """旧#806 の走査器(行つき)と G1 の走査器(関数名つき)が、同じ件数の生成箇所を見ている。"""
    assert len(_src_sites()) == sum(derive_producers(_SRC_ROOT).values())


# --- R4: 検出器自身の検査(合成 source。実 file を触らない) ---------------------------------------

_BASE_SOURCE = """\
def build_a():
    return Recommendation(recommendation_id="x", stock_code="0000")


def build_b():
    return Recommendation(recommendation_id="y", stock_code="0001")
"""
_BASE_REGISTRY: Registry = {
    ("mod.py", "build_a"): (1, "a の理由"),
    ("mod.py", "build_b"): (1, "b の理由"),
}


def _diff_for(source: str, registry: Registry = _BASE_REGISTRY) -> dict[str, list[str]]:
    return compare(producer_counts(source, "mod.py"), registry)


def test_r4_the_base_source_matches_the_base_registry() -> None:
    assert _differences(_diff_for(_BASE_SOURCE)) == 0


def test_r4a_a_new_producer_function_is_reported_as_added() -> None:
    source = _BASE_SOURCE + "\n\ndef build_c():\n    return Recommendation(stock_code='0002')\n"
    diff = _diff_for(source)
    assert len(diff["added"]) == 1 and "build_c" in diff["added"][0]
    assert diff["removed"] == [] and diff["count_mismatch"] == []


def test_r4b_a_removed_producer_is_reported_as_removed() -> None:
    source = "def build_a():\n    return Recommendation(stock_code='0000')\n"
    diff = _diff_for(source)
    assert diff["removed"] == ["mod.py::build_b"]
    assert diff["added"] == [] and diff["count_mismatch"] == []


def test_r4c_a_renamed_function_is_reported_as_both_added_and_removed() -> None:
    source = _BASE_SOURCE.replace("def build_b", "def build_b_renamed")
    diff = _diff_for(source)
    assert diff["removed"] == ["mod.py::build_b"]
    assert len(diff["added"]) == 1 and "build_b_renamed" in diff["added"][0]


def test_r4d_an_empty_note_or_a_non_positive_count_is_invalid() -> None:
    assert invalid_entries({("mod.py", "f"): (1, "   ")}) == ["mod.py::f"]
    assert invalid_entries({("mod.py", "f"): (0, "理由")}) == ["mod.py::f"]
    # bool は件数ではない
    assert invalid_entries({("mod.py", "f"): (True, "理由")}) == ["mod.py::f"]
    assert invalid_entries({("mod.py", "f"): (1, "理由")}) == []


def test_r4e_a_second_construction_inside_the_same_function_is_a_count_mismatch() -> None:
    """★ サブちゃんの SHOULD-1 ★: key の集合は変わらないが、件数が合わなくなる(静かに通らない)。"""
    source = _BASE_SOURCE.replace(
        "    return Recommendation(recommendation_id=\"x\", stock_code=\"0000\")\n",
        '    first = Recommendation(recommendation_id="x", stock_code="0000")\n'
        '    second = Recommendation(stock_code="0003")\n'
        "    return first, second\n",
    )
    derived = producer_counts(source, "mod.py")
    assert set(derived) == set(_BASE_REGISTRY)  # key の集合は同じ(key だけの検査なら通ってしまう)
    diff = compare(derived, _BASE_REGISTRY)
    assert diff["added"] == [] and diff["removed"] == []
    assert diff["count_mismatch"] == ["mod.py::build_a(src 2 件 / registry 1 件)"]


def test_r4f_attribute_calls_nested_functions_and_module_level_calls_are_counted() -> None:
    source = (
        "import models\n"
        "x = models.Recommendation(stock_code='0000')\n"
        "def outer():\n"
        "    def inner():\n"
        "        return Recommendation(stock_code='0001')\n"
        "    return inner\n"
        "class K:\n"
        "    def method(self):\n"
        "        return Recommendation(stock_code='0002')\n"
    )
    assert producer_counts(source, "m.py") == Counter(
        {("m.py", _MODULE_LEVEL): 1, ("m.py", "inner"): 1, ("m.py", "method"): 1}
    )


def test_r4g_references_that_are_not_calls_are_ignored() -> None:
    source = (
        "from typing import TYPE_CHECKING\n"
        "def f(x: Recommendation) -> Recommendation:\n"
        "    return isinstance(x, Recommendation)\n"
        "y = [Recommendation]\n"
        "z = Recommendation.model_validate_json('{}')\n"
    )
    # model_validate_json は生成箇所として数えない(旧#806・設計 rev2 の方針。reader の生成は別)
    assert producer_counts(source, "m.py") == Counter()


def test_r4h_the_detector_is_not_vacuous_on_the_real_source() -> None:
    """検出器が空振りしていない: 実 src で 5 箇所を導け、registry の key と同じ file を指す。"""
    derived = derive_producers(_SRC_ROOT)
    assert len(derived) == 5
    assert {file for file, _ in derived} == {file for file, _ in PRODUCERS}
