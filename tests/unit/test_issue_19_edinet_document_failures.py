"""Issue #19: EDINET の書類取得のエラーと CSV の無い書類を、黙って捨てない。

背景: EDINET API の書類取得(type=5)は、エラーでも HTTP 200 を返し、成功(ZIP)・不開示
(PDF)・エラー(JSON)を Content-Type で見分ける(仕様書 3-1-7・3-3)。以前は応答を全て
「成功した ZIP」として扱い、CSV が無いため「対象なし」として、記録もログも無く捨てていた。

固定する契約(設計 = #19 issuecomment-7351186804。USER 決定 = 7400828742):

1. 応答を 3 種類に分ける: 一時的(その日を未完了)/ 書類に固有(保留)/ 取得できない(確定)。
2. 一時的な失敗は、何日続いても確定しない(400・401 を含む)。
3. 保留は、最初の失敗から 24 時間以上たち、かつ 2 回以上失敗したときに確定する。確定すると
   その日は完了になり、同じ銘柄の別の書類が使えるようになる。
4. 確定した書類は理由とともに記録し、WARNING を 1 回出し、以後 ZIP を取り直さない。
5. WARNING に、概要・本文・API の応答の文・URL・API key を出さない。
6. 失敗の無い銘柄の保存結果は、以前と同じ形(`document_failures` のキーを出さない)。

client と finder を実物でつなぎ、`urllib.request.urlopen` だけを代役にする。
値は全て架空(書類番号・API key・概要・message)。銘柄コードはテストの既定値。
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import urllib.error
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any

import pytest

from jstock_advisor.infrastructure.edinet import client as client_module
from jstock_advisor.infrastructure.edinet.client import EdinetClient
from jstock_advisor.infrastructure.edinet.disclosure_finder import (
    EdinetDisclosureCache,
    EdinetDisclosureCacheRepository,
    ExtraordinaryReportScanResult,
    find_extraordinary_reports,
)
from jstock_advisor.infrastructure.edinet.document_list_cache import (
    EdinetDailyDocumentListCacheRepository,
    EdinetDocumentSource,
)
from jstock_advisor.providers.dividend_data import edinet_impl as dividend_module
from jstock_advisor.providers.dividend_data.edinet_impl import EdinetDividendDataProvider

_API_KEY = "fake-api-key-for-test"
_STOCK_CODE = "2914"
_SEC_CODE = "29140"
_DOC = "S100FAKE"
_OTHER_DOC = "S100FAKF"
_SUBMIT_DAY = dt.date(2026, 12, 1)
# JST 2026-12-02(水)10:00。初回の遡り 3 日で 11/30〜12/2 の平日を走査する。
_NOW = dt.datetime(2026, 12, 2, 1, 0, tzinfo=dt.UTC)
_FINDER_LOGGER = "jstock_advisor.infrastructure.edinet.disclosure_finder"
_SECRET_MESSAGE = "secret api message"
_SECRET_SUMMARY = "架空の提出理由の本文"

_REASON_ROWS = [
    ("jpcrp-esr_cor:ReasonForFilingTextBlock", "提出理由 [テキストブロック]", _SECRET_SUMMARY),
]


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _csv(rows: list[tuple[str, str, str]]) -> bytes:
    header = (
        "要素ID\t項目名\tコンテキストID\t相対年度\t連結・個別\t期間・時点\tユニットID\t単位\t値\n"
    )
    lines = [header] + [
        f'"{e}"\t"{n}"\t"c"\t"当期"\t"連結"\t"時点"\t"-"\t"-"\t"{v}"\n' for e, n, v in rows
    ]
    return "".join(lines).encode("utf-16")


_MAIN_CSV = "XBRL_TO_CSV/jpcrp050300-esr-001_E00000-000.csv"
_GOOD_ZIP = _zip({_MAIN_CSV: _csv(_REASON_ROWS)})
_NO_MAIN_CSV_ZIP = _zip({"XBRL_TO_CSV/jpaud-other.csv": _csv(_REASON_ROWS)})
_HEADER_ONLY_CSV_ZIP = _zip({_MAIN_CSV: _csv([])})
_NO_TARGET_TEXT_ZIP = _zip(
    {_MAIN_CSV: _csv([("jpdei_cor:SecurityCodeDEI", "証券コード、DEI", _SEC_CODE)])}
)


def _json(body: dict[str, Any]) -> bytes:
    return json.dumps(body).encode("utf-8")


class _Response(io.BytesIO):
    def __init__(self, data: bytes, content_type: str | None) -> None:
        super().__init__(data)
        self.headers = {"Content-Type": content_type} if content_type else {}

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class _Edinet:
    """EDINET API の代役。書類一覧は日付ごと、書類取得は書類番号ごとに応答を返す。"""

    def __init__(self) -> None:
        self.lists: dict[str, list[dict[str, Any]]] = {}
        self.documents: dict[str, Any] = {}
        self.download_calls: list[str] = []

    def add_document(self, doc_id: str, submit: str = "2026-12-01 15:00") -> None:
        self.lists.setdefault(_SUBMIT_DAY.isoformat(), []).append(
            {"secCode": _SEC_CODE, "docID": doc_id, "docTypeCode": "180", "submitDateTime": submit}
        )

    def urlopen(self, url: str, timeout: int = 0) -> Any:
        del timeout
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("/documents.json"):
            day = query["date"][0]
            return _Response(_json({"results": self.lists.get(day, [])}), "application/json")
        doc_id = parsed.path.rsplit("/", 1)[-1]
        self.download_calls.append(doc_id)
        behaviour = self.documents[doc_id]
        if isinstance(behaviour, BaseException):
            raise behaviour
        data, content_type = behaviour
        return _Response(data, content_type)


@pytest.fixture
def edinet(monkeypatch: pytest.MonkeyPatch) -> _Edinet:
    fake = _Edinet()
    monkeypatch.setattr(client_module.urllib.request, "urlopen", fake.urlopen)
    return fake


def _scan(tmp_path: Path, now: dt.datetime = _NOW) -> ExtraordinaryReportScanResult:
    source = EdinetDocumentSource(
        client=EdinetClient(api_key=_API_KEY),
        repository=EdinetDailyDocumentListCacheRepository(store_dir=tmp_path / "daily"),
        refresh_window_days=7,
        refresh_ttl_minutes=0,
        negative_ttl_minutes=0,
    )
    return find_extraordinary_reports(
        source,
        EdinetDisclosureCacheRepository(store_dir=tmp_path / "cache"),
        _STOCK_CODE,
        now,
        initial_lookback_days=3,
    )


def _saved(tmp_path: Path) -> EdinetDisclosureCache | None:
    return EdinetDisclosureCacheRepository(store_dir=tmp_path / "cache").get(_STOCK_CODE)


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid/", code, "x", {}, None)  # type: ignore[arg-type]


# --- 合格基準 1: 応答の分類(設計 1 節の表の全ての行) ---------------------------------------

_ROWS: list[tuple[str, Any, str | None, str | None, bool]] = [
    # (名前, 応答, 失敗の状態, 理由, その日が完了か)
    ("zip_ok", (_GOOD_ZIP, "application/octet-stream"), None, None, True),
    (
        "zip_no_main_csv",
        (_NO_MAIN_CSV_ZIP, "application/octet-stream"),
        "UNRETRIEVABLE",
        "NO_MAIN_CSV",
        True,
    ),
    (
        "zip_csv_unreadable",
        (_HEADER_ONLY_CSV_ZIP, "application/octet-stream"),
        "UNRETRIEVABLE",
        "CSV_UNREADABLE",
        True,
    ),
    (
        "zip_no_target_text",
        (_NO_TARGET_TEXT_ZIP, "application/octet-stream"),
        "UNRETRIEVABLE",
        "NO_TARGET_TEXT",
        True,
    ),
    (
        "zip_broken",
        (b"PK\x03\x04broken", "application/octet-stream"),
        "PENDING",
        "BROKEN_ZIP",
        False,
    ),
    ("pdf", (b"%PDF-1.7 fake", "application/pdf"), "UNRETRIEVABLE", "NOT_DISCLOSED_PDF", True),
    (
        "json_404",
        (
            _json({"metadata": {"status": "404", "message": _SECRET_MESSAGE}}),
            "application/json; charset=utf-8",
        ),
        "PENDING",
        "API_404",
        False,
    ),
    (
        "json_400",
        (_json({"metadata": {"status": "400", "message": _SECRET_MESSAGE}}), "application/json"),
        None,
        None,
        False,
    ),
    (
        "json_401_form_b",
        (_json({"StatusCode": 401, "message": _SECRET_MESSAGE}), "application/json"),
        None,
        None,
        False,
    ),
    ("json_429", (_json({"metadata": {"status": "429"}}), "application/json"), None, None, False),
    ("json_500", (_json({"status": 500}), "application/json"), None, None, False),
    ("json_503", (_json({"metadata": {"status": "503"}}), "application/json"), None, None, False),
    (
        "json_no_status",
        (_json({"message": _SECRET_MESSAGE}), "application/json"),
        None,
        None,
        False,
    ),
    ("html_maintenance", (b"<html>maintenance</html>", "text/html"), None, None, False),
    ("no_content_type_pdf", (b"%PDF-1.7 fake", None), "UNRETRIEVABLE", "NOT_DISCLOSED_PDF", True),
    (
        "no_content_type_json",
        (_json({"metadata": {"status": "404"}}), None),
        "PENDING",
        "API_404",
        False,
    ),
    # Issue #32: HTTP の状態コードの 404 は、JSON の 404 と同じく保留(書類に固有)。一律の
    # 障害で確定しないことは、確定の直前の確かめで守る(test_issue_32_edinet_uniform_outage)。
    ("http_404", _http_error(404), "PENDING", "HTTP_404", False),
    ("http_500", _http_error(500), None, None, False),
    ("network", urllib.error.URLError("down"), None, None, False),
    ("timeout", TimeoutError(), None, None, False),
    ("empty_body", (b"", "application/octet-stream"), None, None, False),
]


@pytest.mark.parametrize(
    ("response", "state", "reason", "complete"),
    [row[1:] for row in _ROWS],
    ids=[row[0] for row in _ROWS],
)
def test_each_response_is_classified_as_designed(
    tmp_path: Path,
    edinet: _Edinet,
    response: Any,
    state: str | None,
    reason: str | None,
    complete: bool,
) -> None:
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = response

    result = _scan(tmp_path)

    assert result.complete is complete
    saved = _saved(tmp_path)
    failures = {f.doc_id: f for f in saved.document_failures} if saved else {}
    if state is None:
        assert _DOC not in failures
    else:
        assert failures[_DOC].state.value == state
        assert failures[_DOC].reason == reason
    recorded = [r.doc_id for r in saved.records] if saved else []
    succeeded = isinstance(response, tuple) and response[0] == _GOOD_ZIP
    assert recorded == ([_DOC] if succeeded else [])


# --- 合格基準 2: 一時的な失敗は確定しない ----------------------------------------------------


@pytest.mark.parametrize("status", ["500", "429", "400"])
def test_transient_failure_never_becomes_unretrievable(
    tmp_path: Path, edinet: _Edinet, status: str
) -> None:
    """2 日続けても(24 時間以上・2 回以上)、一時的な失敗は確定せず、未完了のまま。"""
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = (_json({"metadata": {"status": status}}), "application/json")

    first = _scan(tmp_path)
    second = _scan(tmp_path, _NOW + dt.timedelta(hours=25))
    third = _scan(tmp_path, _NOW + dt.timedelta(hours=49))

    assert (first.complete, second.complete, third.complete) == (False, False, False)
    saved = _saved(tmp_path)
    assert saved is None or saved.document_failures == []


def test_http_404_without_health_evidence_is_retried_without_confirming(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """HTTP の状態コードの 404 は保留になる。API が動いていることを確かめられない間は、
    24 時間を過ぎても確定せず、実行ごとに取り直す(Issue #32)。

    同じ日にほかの書類が無いため、確定の直前の確かめができない。一律の HTTP の 404 の障害で
    書類を失わないこと(独立レビュー #19 issuecomment-7409441302 の (ii))を、ここでも守る。
    """
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = _http_error(404)

    first = _scan(tmp_path)
    second = _scan(tmp_path, _NOW + dt.timedelta(hours=25))
    third = _scan(tmp_path, _NOW + dt.timedelta(hours=49))

    assert (first.complete, second.complete, third.complete) == (False, False, False)
    assert edinet.download_calls.count(_DOC) == 3, "HTTP の 404 の書類を取り直していない"
    saved = _saved(tmp_path)
    assert saved is not None
    assert [(f.doc_id, f.state.value) for f in saved.document_failures] == [(_DOC, "PENDING")]

    # 障害が直れば、その書類を取り込める。
    edinet.documents[_DOC] = (_GOOD_ZIP, "application/octet-stream")
    fourth = _scan(tmp_path, _NOW + dt.timedelta(hours=50))
    assert fourth.complete is True
    recovered = _saved(tmp_path)
    assert recovered is not None
    assert [r.doc_id for r in recovered.records] == [_DOC]


# --- 合格基準 3: 保留は 24 時間かつ 2 回以上で確定する ----------------------------------------


def test_pending_is_confirmed_after_24_hours_and_second_failure(
    tmp_path: Path, edinet: _Edinet
) -> None:
    edinet.add_document(_DOC)
    edinet.add_document(_OTHER_DOC)
    edinet.documents[_DOC] = (_json({"metadata": {"status": "404"}}), "application/json")
    edinet.documents[_OTHER_DOC] = (_GOOD_ZIP, "application/octet-stream")

    first = _scan(tmp_path)
    second = _scan(tmp_path, _NOW + dt.timedelta(hours=23))
    third = _scan(tmp_path, _NOW + dt.timedelta(hours=24))

    assert first.complete is False, "1 回目で確定している"
    assert second.complete is False, "24 時間より前に確定している"
    assert third.complete is True, "24 時間たった 2 回目以降の失敗で確定していない"
    saved = _saved(tmp_path)
    assert saved is not None
    failure = {f.doc_id: f for f in saved.document_failures}[_DOC]
    assert failure.state.value == "UNRETRIEVABLE"
    assert failure.first_failed_at == _NOW
    assert failure.decided_at == _NOW + dt.timedelta(hours=24)
    # 同じ銘柄の別の書類は記録され、確定の後は「完了」として速報・判定に使える。
    assert [r.doc_id for r in saved.records] == [_OTHER_DOC]


def test_pending_survives_initial_scan_without_a_complete_day(
    tmp_path: Path, edinet: _Edinet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """初回の走査で 1 日も完了しなくても、保留の最初の失敗時刻は残る(上限に届く)。"""
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = (_json({"metadata": {"status": "404"}}), "application/json")
    # 11/30 の一覧の取得を失敗させ、初回の走査で完了した日を作らない。
    original = edinet.urlopen

    def urlopen(url: str, timeout: int = 0) -> Any:
        if "date=2026-11-30" in url:
            raise urllib.error.URLError("down")
        return original(url, timeout)

    monkeypatch.setattr(client_module.urllib.request, "urlopen", urlopen)

    first = _scan(tmp_path)

    assert first.cache is None and first.complete is False
    saved = _saved(tmp_path)
    assert saved is not None
    assert [(f.doc_id, f.state.value) for f in saved.document_failures] == [(_DOC, "PENDING")]
    # 走査済みの範囲は増やさない(走査の開始日の前日のまま)。
    assert saved.newest_scanned_date == "2026-11-28"
    assert saved.records == []


# --- 合格基準 4: 確定は 1 回、WARNING、取り直さない --------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        (b"%PDF-1.7 fake", "application/pdf"),
        (_NO_MAIN_CSV_ZIP, "application/octet-stream"),
        (_NO_TARGET_TEXT_ZIP, "application/octet-stream"),
    ],
    ids=["pdf", "no_main_csv", "no_target_text"],
)
def test_unretrievable_is_warned_once_and_not_downloaded_again(
    tmp_path: Path,
    edinet: _Edinet,
    caplog: pytest.LogCaptureFixture,
    response: tuple[bytes, str],
) -> None:
    edinet.add_document(_DOC)
    edinet.add_document(_OTHER_DOC)
    edinet.documents[_DOC] = response
    edinet.documents[_OTHER_DOC] = (_GOOD_ZIP, "application/octet-stream")

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        first = _scan(tmp_path)
        second = _scan(tmp_path, _NOW + dt.timedelta(hours=1))

    assert first.complete is True and second.complete is True
    assert edinet.download_calls.count(_DOC) == 1, "確定した書類の ZIP を取り直している"
    unretrievable = [
        r.getMessage() for r in caplog.records if "edinet document unretrievable" in r.getMessage()
    ]
    assert len(unretrievable) == 1
    assert f"doc_id={_DOC}" in unretrievable[0]
    saved = _saved(tmp_path)
    assert saved is not None
    assert [r.doc_id for r in saved.records] == [_OTHER_DOC]


def test_unparsable_submit_datetime_is_warned_and_not_downloaded(
    tmp_path: Path, edinet: _Edinet, caplog: pytest.LogCaptureFixture
) -> None:
    edinet.add_document(_DOC, submit="2026/12/01 15:00")
    edinet.documents[_DOC] = (_GOOD_ZIP, "application/octet-stream")

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        result = _scan(tmp_path)

    assert edinet.download_calls == [], "書式の違う書類の ZIP を取得している"
    assert result.complete is True
    assert any(
        "unparsable submitDateTime" in r.getMessage() and f"doc_id={_DOC}" in r.getMessage()
        for r in caplog.records
    )


# --- 合格基準 5: WARNING に秘密・本文を出さない ------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        (_json({"metadata": {"status": "404", "message": _SECRET_MESSAGE}}), "application/json"),
        (_json({"metadata": {"status": "500", "message": _SECRET_MESSAGE}}), "application/json"),
        (_NO_TARGET_TEXT_ZIP, "application/octet-stream"),
        (b"%PDF-1.7 fake", "application/pdf"),
    ],
    ids=["pending", "transient", "no_target_text", "pdf"],
)
def test_warnings_do_not_leak_message_url_key_or_text(
    tmp_path: Path,
    edinet: _Edinet,
    caplog: pytest.LogCaptureFixture,
    response: tuple[bytes, str],
) -> None:
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = response

    with caplog.at_level(logging.WARNING):
        _scan(tmp_path)

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert messages, "WARNING が出ていない"
    for message in messages:
        assert _SECRET_MESSAGE not in message
        assert _API_KEY not in message
        assert "Subscription-Key" not in message
        assert "api.edinet-fsa.go.jp" not in message
        assert _SECRET_SUMMARY not in message


# --- 合格基準 6: 失敗の無い銘柄の保存結果は以前の形 ----------------------------------------------


def test_cache_without_failures_keeps_the_previous_shape(tmp_path: Path) -> None:
    previous_json = json.dumps(
        {
            "stock_code": _STOCK_CODE,
            "records": [{"doc_id": _DOC, "submit_date": "2026-12-01", "summary": "架空"}],
            "oldest_scanned_date": "2026-11-29",
            "newest_scanned_date": "2026-12-02",
            "updated_at": "2026-12-02T01:00:00Z",
        }
    )

    cache = EdinetDisclosureCache.model_validate_json(previous_json)

    assert cache.document_failures == []
    dumped = json.loads(cache.model_dump_json())
    assert "document_failures" not in dumped
    assert set(dumped) == set(json.loads(previous_json))


def test_cache_with_failures_serializes_them(tmp_path: Path, edinet: _Edinet) -> None:
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = (b"%PDF-1.7 fake", "application/pdf")

    _scan(tmp_path)
    saved = _saved(tmp_path)

    assert saved is not None
    dumped = json.loads(saved.model_dump_json())
    assert dumped["document_failures"][0]["doc_id"] == _DOC
    assert EdinetDisclosureCache.model_validate_json(saved.model_dump_json()) == saved


# --- 独立レビューの O1 (a)(b)(c) ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("elapsed", "kept"),
    [
        (dt.timedelta(days=60), True),
        (dt.timedelta(days=60, seconds=1), False),
    ],
    ids=["exactly_60_days_kept", "after_60_days_removed"],
)
def test_unretrievable_record_is_removed_after_60_days(
    tmp_path: Path, edinet: _Edinet, elapsed: dt.timedelta, kept: bool
) -> None:
    """(a) 確定の記録は、確定から 60 日を過ぎたら消す(60 日ちょうどでは残す)。"""
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = (b"%PDF-1.7 fake", "application/pdf")
    _scan(tmp_path)
    confirmed = _saved(tmp_path)
    assert confirmed is not None
    assert [f.doc_id for f in confirmed.document_failures] == [_DOC]

    _scan(tmp_path, _NOW + elapsed)

    later = _saved(tmp_path)
    assert later is not None
    assert ([f.doc_id for f in later.document_failures] == [_DOC]) is kept


def test_document_fetched_after_pending_is_removed_from_failures(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """(b) 保留の後に取得できた書類は、記録され、失敗の記録から外れる。"""
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = (_json({"metadata": {"status": "404"}}), "application/json")
    first = _scan(tmp_path)
    assert first.complete is False
    pending = _saved(tmp_path)
    assert pending is not None
    assert [(f.doc_id, f.state.value) for f in pending.document_failures] == [(_DOC, "PENDING")]

    edinet.documents[_DOC] = (_GOOD_ZIP, "application/octet-stream")
    second = _scan(tmp_path, _NOW + dt.timedelta(hours=2))

    assert second.complete is True
    saved = _saved(tmp_path)
    assert saved is not None
    assert [r.doc_id for r in saved.records] == [_DOC]
    assert saved.document_failures == []
    assert "document_failures" not in json.loads(saved.model_dump_json())


def test_day_with_pdf_confirmed_document_completes_and_advances(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """(c) PDF で確定した書類の日は完了になり、走査済みの末尾が今日まで進む。"""
    edinet.add_document(_DOC)
    edinet.documents[_DOC] = (b"%PDF-1.7 fake", "application/pdf")

    result = _scan(tmp_path)

    assert result.complete is True
    saved = _saved(tmp_path)
    assert saved is not None
    # 走査の範囲は 11/30〜12/2(JST)。確定した 12/1 で止まらず、12/2 まで進む。
    assert saved.newest_scanned_date == "2026-12-02"


# --- 配当の取得は変わらない --------------------------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        (_json({"metadata": {"status": "404"}}), "application/json"),
        (b"%PDF-1.7 fake", "application/pdf"),
    ],
    ids=["json_error", "pdf"],
)
def test_dividend_lookup_still_returns_none_on_error_responses(
    tmp_path: Path,
    edinet: _Edinet,
    monkeypatch: pytest.MonkeyPatch,
    response: tuple[bytes, str],
) -> None:
    class _Filing:
        latest_annual_doc_id = _DOC
        latest_annual_period_end = "2026-03-31"

    monkeypatch.setattr(dividend_module, "find_latest_filings", lambda *a, **k: _Filing())
    edinet.documents[_DOC] = response
    source = EdinetDocumentSource(
        client=EdinetClient(api_key=_API_KEY),
        repository=EdinetDailyDocumentListCacheRepository(store_dir=tmp_path / "daily"),
    )

    provider = EdinetDividendDataProvider(document_source=source, now=_NOW)

    assert provider.get_dividend_info(_STOCK_CODE) is None
