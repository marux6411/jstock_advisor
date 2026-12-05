"""EDINET API v2 の薄いHTTPクライアント(要求仕様13節・21節)。

書類一覧取得・書類ダウンロードのみを担当する。APIキーは環境変数(EDINET_API_KEY)
から取得し、コード・ログには一切記録しない。

Issue #53 Phase B1: 認証情報が無い場合・API呼び出しに失敗した場合も例外を投げず、
`EdinetFetchStatus.FETCH_FAILED` と失敗理由を持つ結果オブジェクトを返す
(従来は `[]`/`None` へ潰しており、「取得できて0件」と区別できなかった)。
例外を伝播させない方針自体は従来どおり(1銘柄の障害で銘柄ループ全体を
止めないため)。

書類一覧は本システムが参照する6種別(types.CACHED_DOC_TYPE_CODES)かつ
secCodeを持つ書類だけへ射影して返す。日付単位キャッシュ(document_list_cache)
のitemサイズを抑えるためであり、射影対象はfinder2つの必要項目の和集合。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from jstock_advisor.infrastructure.edinet.types import (
    CACHED_DOC_TYPE_CODES,
    EdinetDocumentEntry,
    EdinetDocumentErrorClass,
    EdinetDownloadResult,
    EdinetFailureReason,
    EdinetFetchStatus,
    EdinetListResult,
)

_BASE_URL = "https://api.edinet-fsa.go.jp/api/v2"

_NOT_CONFIGURED_LIST_RESULT = EdinetListResult(
    status=EdinetFetchStatus.FETCH_FAILED,
    entries=[],
    failure_reason=EdinetFailureReason.NOT_CONFIGURED,
)
_NOT_CONFIGURED_DOWNLOAD_RESULT = EdinetDownloadResult(
    status=EdinetFetchStatus.FETCH_FAILED,
    payload=None,
    failure_reason=EdinetFailureReason.NOT_CONFIGURED,
)


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _to_entry(raw: object) -> EdinetDocumentEntry | None:
    """書類一覧の1件を射影する。対象外・必須項目欠損はNone(=保存しない)。"""
    if not isinstance(raw, dict):
        return None
    sec_code = _optional_str(raw.get("secCode"))
    doc_id = _optional_str(raw.get("docID"))
    doc_type_code = _optional_str(raw.get("docTypeCode"))
    if sec_code is None or doc_id is None or doc_type_code is None:
        return None
    if doc_type_code not in CACHED_DOC_TYPE_CODES:
        return None
    return EdinetDocumentEntry(
        sec_code=sec_code,
        doc_id=doc_id,
        doc_type_code=doc_type_code,
        submit_date_time=_optional_str(raw.get("submitDateTime")),
        period_end=_optional_str(raw.get("periodEnd")),
        filer_name=_optional_str(raw.get("filerName")),
    )


class EdinetClient:
    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key or os.environ.get("EDINET_API_KEY")

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    def list_documents(self, date: dt.date) -> EdinetListResult:
        """指定日(JST暦日)に提出された書類の一覧を取得する。"""
        if not self._api_key:
            return _NOT_CONFIGURED_LIST_RESULT
        params = urllib.parse.urlencode(
            {"date": date.isoformat(), "type": "2", "Subscription-Key": self._api_key}
        )
        url = f"{_BASE_URL}/documents.json?{params}"
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:  # noqa: S310
                body = json.loads(resp.read().decode("utf-8"))
        except TimeoutError:
            return EdinetListResult(
                EdinetFetchStatus.FETCH_FAILED, [], EdinetFailureReason.TIMEOUT
            )
        except urllib.error.URLError:
            return EdinetListResult(
                EdinetFetchStatus.FETCH_FAILED, [], EdinetFailureReason.HTTP_ERROR
            )
        except ValueError:
            return EdinetListResult(
                EdinetFetchStatus.FETCH_FAILED, [], EdinetFailureReason.PARSE_ERROR
            )
        except OSError:
            return EdinetListResult(EdinetFetchStatus.FETCH_FAILED, [], EdinetFailureReason.OTHER)

        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            # resultsが無い/型が異なる応答は「0件」ではなく応答形式の異常として扱う。
            return EdinetListResult(
                EdinetFetchStatus.FETCH_FAILED, [], EdinetFailureReason.PARSE_ERROR
            )
        entries = [entry for entry in (_to_entry(raw) for raw in results) if entry is not None]
        status = (
            EdinetFetchStatus.SUCCESS_WITH_DOCUMENTS
            if entries
            else EdinetFetchStatus.SUCCESS_EMPTY
        )
        return EdinetListResult(status, entries)

    def download_document_zip(self, doc_id: str) -> EdinetDownloadResult:
        """書類のCSV同梱ZIP(type=5)をダウンロードする。"""
        if not self._api_key:
            return _NOT_CONFIGURED_DOWNLOAD_RESULT
        params = urllib.parse.urlencode({"type": "5", "Subscription-Key": self._api_key})
        url = f"{_BASE_URL}/documents/{doc_id}?{params}"
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310
                data: bytes = resp.read()
                content_type = _content_type(resp)
        except TimeoutError:
            return _download_failed(EdinetDocumentErrorClass.TRANSIENT, "TIMEOUT", timeout=True)
        except urllib.error.HTTPError as exc:
            # Issue #32: HTTP の状態コードの 404 は、JSON の 404 と同じく書類に固有の失敗
            # (保留)とする。一律の 404 の障害で書類を失わないよう、finder は確定の直前に
            # 同じ提出日の別の書類を取り、API が動いていることを確かめる(確かめられなければ
            # 確定しない)。以前(#19)は一時的としていたため、1 件の書類だけが HTTP の 404 を
            # 返し続けると、その日が未完了のまま、その銘柄の開示がずっと取得不能になった。
            # ほかの状態コード(5xx・429 など)は、これまでどおり一時的。
            if exc.code in _HTTP_STATUS_DOCUMENT_SPECIFIC:
                return _download_failed(
                    EdinetDocumentErrorClass.DOCUMENT_SPECIFIC, f"HTTP_{exc.code}"
                )
            return _download_failed(EdinetDocumentErrorClass.TRANSIENT, f"HTTP_{exc.code}")
        except (urllib.error.URLError, OSError):
            return _download_failed(EdinetDocumentErrorClass.TRANSIENT, "NETWORK")
        if not data:
            return _download_failed(EdinetDocumentErrorClass.TRANSIENT, "EMPTY_BODY")
        return _classify_download_body(data, content_type)


# --- Issue #19: 書類取得の応答の分類 ------------------------------------------------------
#
# EDINET API は書類取得のエラーでも HTTP 200 を返す。成功(ZIP)・不開示(PDF)・エラー
# (JSON)は Content-Type で見分ける(仕様書 3-1-7・3-3)。Content-Type が無い場合だけ、
# 本文の先頭で見分ける。URL(API key を含む)・JSON の message は、どこにも残さない。

_JSON_STATUS_DOCUMENT_SPECIFIC = frozenset({"404"})
_HTTP_STATUS_DOCUMENT_SPECIFIC = frozenset({404})


def _content_type(resp: object) -> str | None:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    value = headers.get("Content-Type")
    return value.split(";", 1)[0].strip().lower() if isinstance(value, str) and value else None


def _download_failed(
    error_class: EdinetDocumentErrorClass, reason_code: str, *, timeout: bool = False
) -> EdinetDownloadResult:
    """失敗の結果。`failure_reason` は今までと同じ値(TIMEOUT / DOWNLOAD_ERROR)にする。"""
    return EdinetDownloadResult(
        EdinetFetchStatus.FETCH_FAILED,
        None,
        EdinetFailureReason.TIMEOUT if timeout else EdinetFailureReason.DOWNLOAD_ERROR,
        error_class=error_class,
        reason_code=reason_code,
    )


def _body_kind(data: bytes, content_type: str | None) -> str:
    """応答の種類(zip / pdf / json / other)を決める。"""
    if content_type is not None:
        if content_type in ("application/octet-stream", "application/zip"):
            return "zip"
        if content_type == "application/pdf":
            return "pdf"
        if content_type == "application/json" or content_type.endswith("+json"):
            return "json"
        return "other"
    if data.startswith(b"PK"):
        return "zip"
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.lstrip().startswith(b"{"):
        return "json"
    return "other"


def _json_status(data: bytes) -> str | None:
    """JSON のエラー応答から status を取り出す(metadata.status・status・StatusCode の順)。"""
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    metadata = body.get("metadata")
    candidates = [
        metadata.get("status") if isinstance(metadata, dict) else None,
        body.get("status"),
        body.get("StatusCode"),
    ]
    for candidate in candidates:
        if isinstance(candidate, bool):
            continue
        if isinstance(candidate, int):
            return str(candidate)
        if isinstance(candidate, str) and candidate.strip().isdigit():
            return candidate.strip()
    return None


def _classify_download_body(data: bytes, content_type: str | None) -> EdinetDownloadResult:
    kind = _body_kind(data, content_type)
    if kind == "zip":
        return EdinetDownloadResult(EdinetFetchStatus.SUCCESS_WITH_DOCUMENTS, data)
    if kind == "pdf":
        # 不開示の書類は PDF だけを返す(仕様書 3-1-7)。取り直しても変わらない。
        return _download_failed(EdinetDocumentErrorClass.UNRETRIEVABLE, "NOT_DISCLOSED_PDF")
    if kind == "json":
        status = _json_status(data)
        if status is None:
            return _download_failed(EdinetDocumentErrorClass.TRANSIENT, "API_UNKNOWN")
        if status in _JSON_STATUS_DOCUMENT_SPECIFIC:
            return _download_failed(EdinetDocumentErrorClass.DOCUMENT_SPECIFIC, f"API_{status}")
        # 400・401 は全ての書類に同時に起きる要求・設定の誤りのため、保留として数えず
        # 一時的にする(保留にすると、上限の後に全書類を黙って確定させてしまう)。
        return _download_failed(EdinetDocumentErrorClass.TRANSIENT, f"API_{status}")
    return _download_failed(EdinetDocumentErrorClass.TRANSIENT, "UNEXPECTED_CONTENT")
