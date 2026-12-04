"""EDINET取得結果の型(Issue #53 Phase B1)。

「取得できて0件だった」と「取得に失敗した」を型で区別するために導入する。
従来は EdinetClient が例外・APIキー未設定・HTTPエラーをすべて `[]`/`None` へ
潰しており、呼び出し側が両者を区別できなかった(リスク開示ゼロと取得失敗が
同義になっていた)。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class EdinetFetchStatus(StrEnum):
    """EDINET取得の結果区分。

    書類一覧(list_documents)は3値すべてを使う。書類ダウンロード
    (download_document_zip)は SUCCESS_WITH_DOCUMENTS / FETCH_FAILED のみを使う
    (0バイト応答は実質的に利用不能なため FETCH_FAILED として扱う)。
    """

    SUCCESS_WITH_DOCUMENTS = "SUCCESS_WITH_DOCUMENTS"
    SUCCESS_EMPTY = "SUCCESS_EMPTY"
    FETCH_FAILED = "FETCH_FAILED"


class EdinetFailureReason(StrEnum):
    """FETCH_FAILED の内訳(運用上の切り分け用)。

    NOT_CONFIGURED(APIキー未設定=恒久的な設定不備)と TIMEOUT/HTTP_ERROR
    (一過性)は運用対応が異なるため区別する。判定側の扱い(取得不能)は同じ。
    """

    NOT_CONFIGURED = "NOT_CONFIGURED"
    TIMEOUT = "TIMEOUT"
    HTTP_ERROR = "HTTP_ERROR"
    PARSE_ERROR = "PARSE_ERROR"
    DOWNLOAD_ERROR = "DOWNLOAD_ERROR"
    OTHER = "OTHER"


# 日付単位キャッシュへ保存する書類種別(有報120/訂正有報130/半期160/訂正半期170/
# 臨時190・180)。EDINETの1日分の書類一覧には大量保有報告書等が多数含まれるが、
# 本システムの2つのfinder(document_finder/disclosure_finder)はこの6種しか
# 参照しないため、保存前に射影してitemサイズを抑える。**新しい書類種別を使う
# 実装を追加する場合は必ずこの定数へ追加すること**(ここに無い種別はキャッシュ
# 経由では一切見えない)。
CACHED_DOC_TYPE_CODES: frozenset[str] = frozenset({"120", "130", "160", "170", "180", "190"})


class EdinetDocumentEntry(BaseModel):
    """書類一覧APIの1件を、2つのfinderが必要とする項目だけへ射影したもの。

    disclosure_finder: sec_code / doc_type_code / doc_id / submit_date_time
    document_finder:   sec_code / doc_type_code / doc_id / period_end / filer_name
    """

    model_config = ConfigDict(extra="forbid")

    sec_code: str
    doc_id: str
    doc_type_code: str
    submit_date_time: str | None = None
    period_end: str | None = None
    filer_name: str | None = None


@dataclass(frozen=True)
class EdinetListResult:
    """書類一覧の取得結果。FETCH_FAILED時のentriesは必ず空。"""

    status: EdinetFetchStatus
    entries: list[EdinetDocumentEntry]
    failure_reason: EdinetFailureReason | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is not EdinetFetchStatus.FETCH_FAILED


class EdinetDocumentErrorClass(StrEnum):
    """書類取得(type=5)の失敗の分類(Issue #19)。

    EDINET API は書類取得のエラーでも HTTP 200 を返し、Content-Type で見分ける
    (ZIP = 成功、PDF = 不開示、JSON = エラー。仕様書 3-1-7・3-3)。以前は JSON・PDF を
    成功の ZIP として扱い、CSV が無いため「対象なし」として黙って捨てていた。

    TRANSIENT          一時的な失敗。その日を未完了にする(回数を数えない)
    DOCUMENT_SPECIFIC  書類に固有の失敗(保留)。上限(24 時間かつ 2 回以上)の後に確定する
    UNRETRIEVABLE      取得できない(確定)。理由とともに記録し、その日を完了にする
    """

    TRANSIENT = "TRANSIENT"
    DOCUMENT_SPECIFIC = "DOCUMENT_SPECIFIC"
    UNRETRIEVABLE = "UNRETRIEVABLE"


@dataclass(frozen=True)
class EdinetDownloadResult:
    """書類ZIPのダウンロード結果。FETCH_FAILED時のpayloadは必ずNone。

    Issue #19: `error_class` と `reason_code` は FETCH_FAILED の内訳(永続化しない)。
    既定値は TRANSIENT 扱い(None)で、項目を持たない既存の呼び出し・偽物はそのまま動く。
    `failure_reason` の値と provider の対応表は変えていない。
    """

    status: EdinetFetchStatus
    payload: bytes | None = None
    failure_reason: EdinetFailureReason | None = None
    error_class: EdinetDocumentErrorClass | None = None
    reason_code: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is not EdinetFetchStatus.FETCH_FAILED
