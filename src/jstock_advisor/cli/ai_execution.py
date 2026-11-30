"""CLI を実行しているのが、装置の対象の AI かどうかの判定(Issue #8)。

人間の実行と、`DEVELOPER_WITH_DEPLOY` の AI の実行には制約を加えず、ほかの AI の実行だけを対象にする
(USER 決定。Issue #8)。判定は OS の環境変数だけで行う。

* AI の目印: `AI_MARKERS` のどれかが、空白だけでない値を持つ。値の意味は推測しない
  (`0` や `false` も AI とみなす)。
* 許可の目印: `PERMIT_VARIABLE` の値が `PERMIT_VALUE` と完全に一致する。前後の空白・大文字小文字の
  違い・別の値は許可にならない。設定は USER が行う(手順は docs/operations_manual.md 44 節)。

★ 判定は、この module を import したときに 1 度だけ行い、以後 `os.environ` を見ない ★。`main.py` は
`load_dotenv` より前にこの module を import する。`.env` に許可の目印を書いても許可にならず、
`.env` に AI の目印を書いても人間の実行は止まらない。

★ 本装置はうっかりを防ぐ安全帯で、IAM の代わりではない ★。目印を意図的に消す・偽ること、目印の
付かない AI の実行は見分けられない。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from enum import StrEnum
from typing import Final

#: AI の実行環境が自動で付ける環境変数。増減は契約テストが固定する。
AI_MARKERS: Final = ("CLAUDECODE", "AI_AGENT")
PERMIT_VARIABLE: Final = "JSTOCK_AI_PRODUCTION_ROLE"
PERMIT_VALUE: Final = "DEVELOPER_WITH_DEPLOY"


class ExecutionKind(StrEnum):
    HUMAN = "HUMAN"
    PERMITTED_AI = "PERMITTED_AI"
    RESTRICTED_AI = "RESTRICTED_AI"


def classify(environ: Mapping[str, str]) -> ExecutionKind:
    """環境変数の写しから、実行の種類を決める(副作用なし)。"""
    if not any(environ.get(name, "").strip() for name in AI_MARKERS):
        return ExecutionKind.HUMAN
    if environ.get(PERMIT_VARIABLE) == PERMIT_VALUE:
        return ExecutionKind.PERMITTED_AI
    return ExecutionKind.RESTRICTED_AI


#: import 時に確定した判定(`.env` の読込より前)。
#: 環境変数は、名前を明示して 1 つずつ読む(src の環境変数の検査で名前を追えるように)。
EXECUTION_KIND: ExecutionKind = classify(
    {
        "CLAUDECODE": os.environ.get("CLAUDECODE", ""),
        "AI_AGENT": os.environ.get("AI_AGENT", ""),
        "JSTOCK_AI_PRODUCTION_ROLE": os.environ.get("JSTOCK_AI_PRODUCTION_ROLE", ""),
    }
)


def is_restricted() -> bool:
    return EXECUTION_KIND is ExecutionKind.RESTRICTED_AI
