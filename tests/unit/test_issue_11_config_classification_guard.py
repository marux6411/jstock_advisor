"""設定の分類の一覧と実物の完全一致を検査する(Issue #11)。

一覧は `tests/support/config_classification_registry.py`、未分類の baseline は
`tests/support/config_classification_baseline.py` にある。

| | 確かめること |
|---|---|
| T1 | AppConfig から列挙した末端の項目 == 一覧(完全一致) |
| T2 | AppConfig の直下の field == 一覧の表 |
| T3 | `config/` の全 file == 一覧。`load_config` が読む file(AST)== 一覧の「読む」 |
| T4 | `load_config` が読まない file の YAML の末端 == 一覧(MANAGER の判断 (a)) |
| T5 | `extra="allow"` の model の余分な key が 0(MANAGER の判断 (c)) |
| T6 | 一覧の未分類の集合 == baseline(項目・file とも) |
| T7 | 決定済みが 0(項目 0 / 733、file 0 / 40 を等号で) |
| T8 | 登録の形(語は `UNDETERMINED` だけ・理由・説明) |
| T9 | 列挙器(合成の model)。列挙できない型は例外で落とし、1 件に数えない |
| T10 | 比較の関数へ食い違う入力を渡すと落ちる |
| T11 | dict ごとの key の集合 == 実際の設定の key(MANAGER の判断 (b)) |
| T12 | `config/` の場所はテストの位置から求め、`JSTOCK_CONFIG_DIR` に従わない |

設定の値は読むだけで、出力にも一覧にも書かない(一覧にあるのは key と path だけ)。
"""

from __future__ import annotations

import ast
import dataclasses
import types
import typing
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, Field

from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import AppConfig
from tests.support import config_classification_baseline as baseline
from tests.support import config_classification_registry as registry

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOADER_SOURCE = _REPO_ROOT / "src" / "jstock_advisor" / "config" / "loader.py"


def repo_config_dir() -> Path:
    """`config/` の場所。テストの位置から求める。

    `DEFAULT_CONFIG_DIR` は `JSTOCK_CONFIG_DIR` を読むため使わない(環境で別の
    フォルダを見てしまう)。
    """
    return _REPO_ROOT / "config"


# ---------------------------------------------------------------------------
# 列挙器
# ---------------------------------------------------------------------------


class UnenumerableTypeError(TypeError):
    """列挙できない型。黙って 1 項目に数えない。"""


def _strip_optional(annotation: Any) -> Any:
    """`X | None` を X にする。None 以外が 2 つ以上なら Union のまま返す。"""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        args = tuple(a for a in typing.get_args(annotation) if a is not type(None))
        if len(args) == 1:
            return args[0]
        return typing.Union[args]  # noqa: UP007
    return annotation


def _is_model(tp: Any) -> bool:
    return isinstance(tp, type) and issubclass(tp, BaseModel)


def _contains_model(tp: Any) -> bool:
    return _is_model(tp) or any(_contains_model(a) for a in typing.get_args(tp))


def _check_scalar(tp: Any, where: str) -> None:
    """model を含まない型が、1 項目として数えてよい形かを確かめる。"""
    if tp is Any or tp is object or isinstance(tp, typing.TypeVar):
        raise UnenumerableTypeError(f"{where}: Any / object / TypeVar")
    if isinstance(tp, (str, typing.ForwardRef)):
        raise UnenumerableTypeError(f"{where}: 解決できない前方参照")
    if tp in (list, dict, tuple, set, frozenset):
        raise UnenumerableTypeError(f"{where}: 引数の無い container")
    if isinstance(tp, type) and (
        dataclasses.is_dataclass(tp)
        or typing.is_typeddict(tp)
        or (issubclass(tp, tuple) and hasattr(tp, "_fields"))
    ):
        raise UnenumerableTypeError(f"{where}: dataclass / TypedDict / NamedTuple")
    origin = typing.get_origin(tp)
    if origin in (typing.Union, types.UnionType):
        raise UnenumerableTypeError(f"{where}: Union")
    if origin is Literal:
        return
    for arg in typing.get_args(tp):
        _check_scalar(arg, where)


def _field_key(name: str, field: Any) -> str:
    return str(field.alias or name)


def iter_leaves(
    model: type[BaseModel], prefix: str = "", _stack: tuple[type, ...] = ()
) -> Iterator[str]:
    """model の末端の項目の path を返す。

    入れ子の model は `.` でつなぎ、`list` の要素の model は `[]`、`dict` の値の
    model は `{}` を付けて展開する。要素が model でない `list` / `dict` は 1 項目。
    """
    if model in _stack:
        raise UnenumerableTypeError(f"{prefix or model.__name__}: 再帰")
    stack = (*_stack, model)
    for name, field in model.model_fields.items():
        path = f"{prefix}.{_field_key(name, field)}" if prefix else _field_key(name, field)
        if field.annotation is None:
            raise UnenumerableTypeError(f"{path}: 型が無い")
        tp = _strip_optional(field.annotation)
        origin = typing.get_origin(tp)
        if _is_model(tp):
            yield from iter_leaves(tp, path, stack)
        elif origin in (typing.Union, types.UnionType):
            raise UnenumerableTypeError(f"{path}: 複数の型の Union")
        elif origin is list:
            (elem,) = typing.get_args(tp)
            elem = _strip_optional(elem)
            if _is_model(elem):
                yield from iter_leaves(elem, f"{path}[]", stack)
            elif _contains_model(elem):
                raise UnenumerableTypeError(f"{path}: model を含む想定外の container")
            else:
                _check_scalar(elem, path)
                yield path
        elif origin is dict:
            key_type, value_type = typing.get_args(tp)
            value_type = _strip_optional(value_type)
            if _contains_model(key_type):
                raise UnenumerableTypeError(f"{path}: model の key")
            _check_scalar(key_type, path)
            if _is_model(value_type):
                yield from iter_leaves(value_type, f"{path}{{}}", stack)
            elif _contains_model(value_type):
                raise UnenumerableTypeError(f"{path}: model を含む想定外の container")
            else:
                _check_scalar(value_type, path)
                yield path
        elif _contains_model(tp):
            raise UnenumerableTypeError(f"{path}: model を含む想定外の container")
        else:
            _check_scalar(tp, path)
            yield path


def iter_dict_paths(model: type[BaseModel], prefix: str = "") -> Iterator[str]:
    """key を持つ dict の path。model の dict は `{}` を付ける前の path。"""
    for name, field in model.model_fields.items():
        path = f"{prefix}.{_field_key(name, field)}" if prefix else _field_key(name, field)
        tp = _strip_optional(field.annotation)
        origin = typing.get_origin(tp)
        if _is_model(tp):
            yield from iter_dict_paths(tp, path)
        elif origin is list:
            elem = _strip_optional(typing.get_args(tp)[0])
            if _is_model(elem):
                yield from iter_dict_paths(elem, f"{path}[]")
        elif origin is dict:
            yield path
            value_type = _strip_optional(typing.get_args(tp)[1])
            if _is_model(value_type):
                yield from iter_dict_paths(value_type, f"{path}{{}}")


def _values_at(root: BaseModel, path: str) -> list[Any]:
    """path の値を、`[]` / `{}` を展開して全て返す。"""
    current: list[Any] = [root]
    for part in path.split("."):
        key = part.removesuffix("[]").removesuffix("{}")
        suffix = part[len(key) :]
        found: list[Any] = []
        for obj in current:
            if obj is None:
                continue
            fields = type(obj).model_fields
            attr = next((n for n, f in fields.items() if _field_key(n, f) == key), None)
            if attr is None:
                raise KeyError(path)
            value = getattr(obj, attr)
            if suffix == "[]":
                found.extend(value or [])
            elif suffix == "{}":
                found.extend((value or {}).values())
            else:
                found.append(value)
        current = found
    return current


def actual_dict_keys(root: BaseModel, dict_path: str) -> frozenset[str]:
    keys: set[str] = set()
    for value in _values_at(root, dict_path):
        for key in value or {}:
            if not isinstance(key, str):
                raise UnenumerableTypeError(f"{dict_path}: 文字列でない key")
            keys.add(key)
    return frozenset(keys)


def yaml_leaf_paths(data: Any, prefix: str = "") -> Iterator[str]:
    """YAML の末端の key の path。`_` で始まる key(comment 用)は数えない。"""
    if not isinstance(data, dict):
        raise UnenumerableTypeError(f"{prefix or '(root)'}: dict ではない")
    for key, value in data.items():
        if not isinstance(key, str):
            raise UnenumerableTypeError(f"{prefix}: 文字列でない key")
        if key.startswith("_"):
            continue
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value:
            yield from yaml_leaf_paths(value, path)
        elif isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value):
            raise UnenumerableTypeError(f"{path}: container を含む list")
        else:
            yield path


def loader_file_names(source: str) -> list[str]:
    """`load_config` が読む file 名を AST で求める。導けない書き方は例外。"""
    tree = ast.parse(source)
    functions = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "load_config"
    ]
    if len(functions) != 1:
        raise UnenumerableTypeError("load_config が 1 つではない")
    names: list[str] = []
    for node in ast.walk(functions[0]):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("_load_yaml", "_load_json")
        ):
            continue
        if len(node.args) != 1 or node.keywords:
            raise UnenumerableTypeError(f"読込の引数: {ast.unparse(node)}")
        arg = node.args[0]
        if not (
            isinstance(arg, ast.BinOp)
            and isinstance(arg.op, ast.Div)
            and isinstance(arg.left, ast.Name)
            and arg.left.id == "directory"
            and isinstance(arg.right, ast.Constant)
            and isinstance(arg.right.value, str)
        ):
            raise UnenumerableTypeError(f"導けない読込: {ast.unparse(arg)}")
        names.append(arg.right.value)
    return names


def extra_keys(value: Any, path: str = "") -> Iterator[str]:
    """model の余分な key(`extra="allow"` で受け取ったもの)の path。"""
    if isinstance(value, BaseModel):
        for key in value.model_extra or {}:
            yield f"{path}.{key}" if path else key
        for name in type(value).model_fields:
            yield from extra_keys(getattr(value, name), f"{path}.{name}" if path else name)
    elif isinstance(value, list):
        for item in value:
            yield from extra_keys(item, f"{path}[]")
    elif isinstance(value, dict):
        for item in value.values():
            yield from extra_keys(item, f"{path}{{}}")


def config_files(config_dir: Path) -> list[str]:
    """`config/` の全 file(下位フォルダを含む。`/` 区切りの相対 path)。"""
    return sorted(
        p.relative_to(config_dir).as_posix() for p in config_dir.rglob("*") if p.is_file()
    )


# ---------------------------------------------------------------------------
# 比較
# ---------------------------------------------------------------------------


def assert_same_set(label: str, expected: Iterable[str], actual: Iterable[str]) -> None:
    """集合として完全に一致すること(部分集合では足りない)。重複も許さない。"""
    expected_list = list(expected)
    actual_list = list(actual)
    duplicated = sorted({x for x in actual_list if actual_list.count(x) > 1})
    assert not duplicated, f"{label}: 重複 {duplicated}"
    missing = sorted(set(expected_list) - set(actual_list))
    extra = sorted(set(actual_list) - set(expected_list))
    assert not missing and not extra, f"{label}: 一覧に無い {extra} / 実物に無い {missing}"


def _registered_app_paths() -> list[str]:
    return [p for group in registry.APP_CONFIG_LEAVES.values() for p in group]


@pytest.fixture(scope="module")
def app_config() -> AppConfig:
    return load_config(repo_config_dir())


# ---------------------------------------------------------------------------
# T1〜T8・T11: 一覧と実物
# ---------------------------------------------------------------------------


def test_t1_app_config_leaves_match_registry() -> None:
    assert_same_set("AppConfig の末端", _registered_app_paths(), list(iter_leaves(AppConfig)))
    assert len(_registered_app_paths()) == 686


def test_t2_direct_fields_match_registry_groups() -> None:
    direct = [_field_key(n, f) for n, f in AppConfig.model_fields.items()]
    assert_same_set("AppConfig の直下", registry.APP_CONFIG_LEAVES.keys(), direct)
    assert len(direct) == 33
    for top, group in registry.APP_CONFIG_LEAVES.items():
        assert group, f"{top}: 末端が 0"
        for path in group:
            head = path.split(".", 1)[0].removesuffix("[]").removesuffix("{}")
            assert head == top, f"{path} は {top} の表にある"


def test_t3_config_files_and_loader_reads_match_registry() -> None:
    files = config_files(repo_config_dir())
    assert_same_set("config/ の file", registry.CONFIG_FILES.keys(), files)
    assert len(files) == 40

    read = loader_file_names(_LOADER_SOURCE.read_text(encoding="utf-8"))
    registered_read = [f for f, r in registry.CONFIG_FILES.items() if r.read_by_load_config]
    assert_same_set("load_config が読む file", registered_read, read)
    assert len(read) == 33

    not_read = [f for f, r in registry.CONFIG_FILES.items() if not r.read_by_load_config]
    assert_same_set("load_config が読まない file", registry.OUTSIDE_FILE_LEAVES.keys(), not_read)
    assert len(not_read) == 7


def test_t4_outside_file_leaves_match_registry() -> None:
    config_dir = repo_config_dir()
    total = 0
    for file_name, group in registry.OUTSIDE_FILE_LEAVES.items():
        data = yaml.safe_load((config_dir / file_name).read_text(encoding="utf-8"))
        actual = list(yaml_leaf_paths(data))
        assert_same_set(f"{file_name} の末端", group.keys(), actual)
        total += len(actual)
    assert total == 47


def test_t5_extra_allow_models_have_no_extra_keys(app_config: AppConfig) -> None:
    allow = sorted(
        m.__name__ for m in _reachable_models(AppConfig) if m.model_config.get("extra") != "forbid"
    )
    assert allow == ["AdditionalClosures", "HolidayCalendarConfig", "RecurringMarketClosures"]
    assert list(extra_keys(app_config)) == []


def _reachable_models(model: type[BaseModel]) -> set[type[BaseModel]]:
    seen: set[type[BaseModel]] = set()

    def visit(tp: Any) -> None:
        if _is_model(tp):
            if tp in seen:
                return
            seen.add(tp)
            for field in tp.model_fields.values():
                visit(field.annotation)
        for arg in typing.get_args(tp):
            visit(arg)

    visit(model)
    return seen


def test_t6_undetermined_sets_equal_baseline() -> None:
    assert_same_set(
        "未分類の項目", baseline.UNDETERMINED_ITEMS_BASELINE, registry.undetermined_items()
    )
    assert_same_set(
        "未分類の file", baseline.UNDETERMINED_FILES_BASELINE, registry.undetermined_files()
    )


def test_t7_nothing_is_decided_yet() -> None:
    items = registry.all_item_registrations()
    assert len(items) == 733  # 686 + 47
    assert len(registry.CONFIG_FILES) == 40
    assert registry.decided_item_count() == 0
    assert registry.decided_file_count() == 0
    assert len(registry.undetermined_items()) == 733
    assert len(registry.undetermined_files()) == 40
    assert registry.progress_text(registry.decided_item_count(), len(items)) == (
        "決定済み 0 / 733(0%)。未分類 733"
    )
    assert registry.progress_text(registry.decided_file_count(), len(registry.CONFIG_FILES)) == (
        "決定済み 0 / 40(0%)。未分類 40"
    )


def test_t8_registration_shape() -> None:
    assert frozenset({"UNDETERMINED"}) == registry.ALLOWED_CLASSIFICATIONS
    registrations = list(registry.all_item_registrations().values()) + [
        f.registration for f in registry.CONFIG_FILES.values()
    ]
    for registration in registrations:
        assert registration.classification in registry.ALLOWED_CLASSIFICATIONS
        assert registration.reason in registry.ALLOWED_REASONS
        assert registry.ALLOWED_REASONS[registration.reason].strip()
        assert registration.note.strip()


def test_t11_dict_keys_match_registry(app_config: AppConfig) -> None:
    assert_same_set("key を持つ dict", registry.DICT_KEYS.keys(), list(iter_dict_paths(AppConfig)))
    total = 0
    for dict_path, keys in registry.DICT_KEYS.items():
        actual = actual_dict_keys(app_config, dict_path)
        assert_same_set(f"{dict_path} の key", keys, actual)
        total += len(actual)
    assert len(registry.DICT_KEYS) == 9
    assert total == 176


def test_t12_config_dir_does_not_follow_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JSTOCK_CONFIG_DIR", str(tmp_path))
    assert repo_config_dir() == _REPO_ROOT / "config"
    assert len(config_files(repo_config_dir())) == 40


# ---------------------------------------------------------------------------
# T9: 列挙器(合成の model)
# ---------------------------------------------------------------------------


class _Leaf(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a: int
    b: str | None = None


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid")
    top: float
    nested: _Leaf
    optional_nested: _Leaf | None = None
    items: list[_Leaf]
    table: dict[str, _Leaf]
    numbers: list[int]
    weights: dict[str, float]
    mode: Literal["x", "y"]
    yield_: float = Field(default=0.0, alias="yield")


def test_t9_enumerator_expands_models_and_containers() -> None:
    assert sorted(iter_leaves(_Shape)) == sorted(
        [
            "top",
            "nested.a",
            "nested.b",
            "optional_nested.a",
            "optional_nested.b",
            "items[].a",
            "items[].b",
            "table{}.a",
            "table{}.b",
            "numbers",
            "weights",
            "mode",
            "yield",
        ]
    )
    assert sorted(iter_dict_paths(_Shape)) == ["table", "weights"]


class _OtherLeaf(BaseModel):
    c: int


@dataclasses.dataclass
class _DataClass:
    x: int


class _Typed(TypedDict):
    x: int


class _Named(NamedTuple):
    x: int


_T = typing.TypeVar("_T")


class _Recursive(BaseModel):
    child: _Recursive | None = None


_Recursive.model_rebuild()


def _model_with(annotation: Any) -> type[BaseModel]:
    namespace = {"__annotations__": {"f": annotation}}
    return types.new_class("_Synthetic", (BaseModel,), {}, lambda ns: ns.update(namespace))


@pytest.mark.parametrize(
    ("annotation", "label"),
    [
        (_Leaf | _OtherLeaf, "複数 model の Union"),
        (_Leaf | int, "model と scalar の Union"),
        (int | str, "scalar の Union"),
        (Any, "Any"),
        (object, "object"),
        (list, "引数の無い list"),
        (dict, "引数の無い dict"),
        (list[Any], "Any の list"),
        (dict[str, Any], "Any の dict"),
        (_DataClass, "dataclass"),
        (_Typed, "TypedDict"),
        (_Named, "NamedTuple"),
        (list[list[_Leaf]], "model を含む想定外の container"),
        (tuple[_Leaf, int], "model を含む tuple"),
        (dict[str, list[_Leaf]], "dict の値の model の list"),
    ],
)
def test_t9_unenumerable_types_raise(annotation: Any, label: str) -> None:
    model = _model_with(annotation)
    with pytest.raises(UnenumerableTypeError):
        list(iter_leaves(model))


def test_t9_recursion_and_forward_ref_raise() -> None:
    with pytest.raises(UnenumerableTypeError):
        list(iter_leaves(_Recursive))

    class _Unresolved(BaseModel):
        model_config = ConfigDict(defer_build=True)
        f: int

    _Unresolved.model_fields["f"].annotation = typing.ForwardRef("Missing")  # type: ignore[assignment]
    with pytest.raises(UnenumerableTypeError):
        list(iter_leaves(_Unresolved))

    _Unresolved.model_fields["f"].annotation = _T  # type: ignore[assignment]
    with pytest.raises(UnenumerableTypeError):
        list(iter_leaves(_Unresolved))


@pytest.mark.parametrize(
    "source",
    [
        "def load_config(directory):\n    _load_yaml(directory / name)\n",
        "def load_config(directory):\n    _load_yaml(other / 'a.yaml')\n",
        "def load_config(directory):\n    _load_yaml(directory / 'a.yaml', strict=True)\n",
        "def load_config(directory):\n    _load_yaml(directory.joinpath('a.yaml'))\n",
        "def other(directory):\n    _load_yaml(directory / 'a.yaml')\n",
    ],
)
def test_t9_loader_reads_that_cannot_be_derived_raise(source: str) -> None:
    with pytest.raises(UnenumerableTypeError):
        loader_file_names(source)


def test_t9_loader_names_keep_duplicates() -> None:
    source = (
        "def load_config(directory):\n"
        "    _load_yaml(directory / 'a.yaml')\n"
        "    _load_json(directory / 'a.yaml')\n"
    )
    assert loader_file_names(source) == ["a.yaml", "a.yaml"]
    with pytest.raises(AssertionError):
        assert_same_set("読む", ["a.yaml"], loader_file_names(source))


@pytest.mark.parametrize(
    "data",
    [
        ["not", "a", "dict"],
        {1: "non-string key"},
        {"rows": [{"a": 1}]},
        {"rows": [[1, 2]]},
    ],
)
def test_t9_yaml_shapes_that_cannot_be_enumerated_raise(data: Any) -> None:
    with pytest.raises(UnenumerableTypeError):
        list(yaml_leaf_paths(data))


def test_t9_yaml_leaves_skip_comment_keys() -> None:
    data = {"_comment": "x", "a": {"b": 1, "_c": 2, "d": {}}, "e": [1, 2]}
    assert list(yaml_leaf_paths(data)) == ["a.b", "a.d", "e"]


# ---------------------------------------------------------------------------
# T10: 比較の関数へ食い違う入力を渡すと落ちる
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        (["a", "b"], ["a"]),  # 実物から消えた
        (["a"], ["a", "b"]),  # 実物に足された
        (["a", "b"], ["a", "c"]),  # 名前が変わった(件数は同じ)
        (["a"], ["a", "a"]),  # 同じものが 2 回
        ([], ["a"]),
        (["a"], []),
    ],
)
def test_t10_assert_same_set_rejects_mismatch(expected: list[str], actual: list[str]) -> None:
    with pytest.raises(AssertionError):
        assert_same_set("合成", expected, actual)


def test_t10_decided_registration_is_counted() -> None:
    decided = registry.Registration(classification="INCLUDE", reason="E1_NOT_DONE", note="x")
    assert registry.is_decided(decided)
    assert not registry.is_decided(registry._PENDING)
    assert registry.progress_text(1, 4) == "決定済み 1 / 4(25%)。未分類 3"


def test_t10_extra_keys_are_found() -> None:
    class _Allow(BaseModel):
        model_config = ConfigDict(extra="allow")
        a: int

    class _Holder(BaseModel):
        inner: _Allow
        rows: list[_Allow]

    holder = _Holder.model_validate({"inner": {"a": 1, "x": 2}, "rows": [{"a": 1, "y": 3}]})
    assert sorted(extra_keys(holder)) == ["inner.x", "rows[].y"]


def test_t10_dict_keys_follow_containers() -> None:
    shape = _Shape.model_validate(
        {
            "top": 1.0,
            "nested": {"a": 1},
            "items": [],
            "table": {"k1": {"a": 1}, "k2": {"a": 2}},
            "numbers": [],
            "weights": {"w": 1.0},
            "mode": "x",
        }
    )
    assert actual_dict_keys(shape, "table") == frozenset({"k1", "k2"})
    assert actual_dict_keys(shape, "weights") == frozenset({"w"})


def test_t10_config_files_include_subfolders(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text("a: 1\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.yaml").write_text("b: 1\n", encoding="utf-8")
    assert config_files(tmp_path) == ["a.yaml", "sub/b.yaml"]
