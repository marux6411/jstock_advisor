"""AI の CLI 実行から、本番への書込・通知の送信・別の処理の起動を拒否する装置(Issue #8)。

対象は `ai_execution.is_restricted()` の実行だけである。人間・許可の目印がある AI・Lambda では、
botocore の import も差し替えもしない。Lambda は `cli/` を import しない。

* AWS: botocore の `BaseClient._make_api_call` で、`ALLOWED_OPERATIONS` に無い操作を、
  送る前に拒否する(既定が拒否)。環境変数 `AWS_LAMBDA_FUNCTION_NAME` や `--target` の指定は
  見ない。
* LINE: `infrastructure/line/client.py` の送信の共通関数を、CLI のプロセスの中だけで差し替える。
* 例外のコマンドは無い(USER 決定。Issue #8)。

拒否は `BaseException` の派生で、`except Exception` に捕まらない。加えて、拒否した事実を記録し、
下位のコードが例外を捕まえても、root の group が終了コード `EXIT_REJECTED` で失敗にする。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Final, NoReturn

import typer
from typer.core import TyperGroup

from jstock_advisor.cli import ai_execution

#: 0〜4 は既存のコマンドが別の意味で使う。
EXIT_REJECTED: Final = 5

REJECTION_MESSAGE: Final = (
    "AI の実行では、本番への書込・通知の送信・処理の起動はできません(安全装置)。"
    "読取は可能です。必要な場合は USER へ報告してください。"
    "人間が実行していてこの表示が出た場合は、AI の目印が付かない端末で実行してください。"
)

#: 許可する (service, 操作)。CLI が使う読取 6 件と、資格情報の取得に botocore 自身が使う 4 件。
ALLOWED_OPERATIONS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("dynamodb", "GetItem"),
        ("dynamodb", "BatchGetItem"),
        ("dynamodb", "Query"),
        ("dynamodb", "Scan"),
        ("dynamodb", "DescribeTable"),
        ("s3", "GetObject"),
        ("sts", "AssumeRole"),
        ("sts", "AssumeRoleWithWebIdentity"),
        ("sso", "GetRoleCredentials"),
        ("sso-oidc", "CreateToken"),
    }
)


class AiProductionWriteRejected(BaseException):  # noqa: N818 - Exception の派生にしない
    """許可していない操作を拒否した。値・資源の名前・操作の名前を持たない。"""

    def __init__(self) -> None:
        super().__init__(REJECTION_MESSAGE)


class _State:
    installed: bool = False
    rejected: bool = False


def is_installed() -> bool:
    return _State.installed


def is_allowed(service: str, operation: str) -> bool:
    return (service, operation) in ALLOWED_OPERATIONS


def _reject() -> NoReturn:
    _State.rejected = True
    raise AiProductionWriteRejected() from None


@contextmanager
def _installed() -> Iterator[None]:
    from botocore.client import BaseClient  # noqa: PLC0415 - 働くときだけ読み込む

    from jstock_advisor.infrastructure.line import client as line_client  # noqa: PLC0415

    client_class: Any = BaseClient
    line_module: Any = line_client
    original_call = client_class._make_api_call
    original_post = line_module._post_messages

    def guarded_call(client: Any, operation_name: str, api_params: Any) -> Any:
        if not is_allowed(client.meta.service_model.service_name, operation_name):
            _reject()
        return original_call(client, operation_name, api_params)

    def guarded_post(*_args: object, **_kwargs: object) -> NoReturn:
        _reject()

    _State.rejected = False
    _State.installed = True
    client_class._make_api_call = guarded_call
    line_module._post_messages = guarded_post
    try:
        yield
    finally:
        client_class._make_api_call = original_call
        line_module._post_messages = original_post
        _State.installed = False


class GuardedRootGroup(TyperGroup):
    """`jstock` の root。装置が働くとき、全コマンドの実行を包む。"""

    def invoke(self, ctx: Any) -> Any:
        if not ai_execution.is_restricted():
            return super().invoke(ctx)
        result: Any = None
        with _installed():
            try:
                result = super().invoke(ctx)
            except AiProductionWriteRejected:
                _State.rejected = True
            except BaseException:
                # 拒否の後に別の例外・Exit へ変えられていても、拒否として終える。
                if not _State.rejected:
                    raise
        if _State.rejected:
            typer.echo(REJECTION_MESSAGE, err=True)
            raise typer.Exit(code=EXIT_REJECTED)
        return result
