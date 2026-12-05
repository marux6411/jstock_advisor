"""Issue #32: EDINET の書類取得だけの一律の障害で、その間の臨時報告書を確定しない。

背景: #19 は「その書類だけのエラー」(JSON の 404、ZIP として読めない)を保留にし、最初の
失敗から 24 時間以上かつ 2 回以上で「取り込めない」と確定する。この規則は、失敗が 1 件の
書類に固有であることを前提にしていた。書類取得だけが一律にエラーを返す障害が 24 時間以上
続くと、その間の臨時報告書を全て確定し、障害が直っても取り直さなかった。

固定する契約(設計 = #32 issuecomment-7410814840。MANAGER の確認 = 7411049729。USER の判断 =
7434050603。準備 = 7434621315。宣言 = 7435521401):

1. 確定の直前に、同じ提出日の一覧から失敗した書類と、この実行で取得に失敗した書類を除き、
   臨時報告書以外の種別を先にして順に最大 3 件取り、どれか 1 件で ZIP か
   PDF が返ったときだけ確定する。全て失敗・候補が無いときは確定せず、保留のまま。
2. 確かめは、1 回の実行で提出日ごとに 1 回(結果をほかの銘柄で使い回す)。確かめに使った書類は
   記録に入れない。すぐ確定するもの(PDF など)には確かめをしない。
3. HTTP の 404 は JSON の 404 と同じく保留(書類に固有)。ほかの HTTP のエラーは一時的のまま。
4. 保留は、最後の失敗から 60 日を過ぎたら消す(60 日ちょうどは残す)。
5. 障害が直った後は、保留の書類を取り込み、provider を通して速報の候補になる。

client・source・finder・provider を実物でつなぎ、`urllib.request.urlopen` だけを代役にする。
値は全て架空(書類番号・API key・本文)。銘柄コードはテストの既定値。
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest

from jstock_advisor.infrastructure.edinet.client import EdinetClient
from jstock_advisor.infrastructure.edinet.disclosure_finder import (
    EdinetDisclosureCache,
    EdinetDisclosureCacheRepository,
    EdinetDocumentFailure,
    EdinetDocumentFailureState,
    ExtraordinaryReportScanResult,
    find_extraordinary_reports,
)
from jstock_advisor.infrastructure.edinet.document_list_cache import (
    EdinetDailyDocumentListCacheRepository,
    EdinetDocumentSource,
)
from jstock_advisor.providers.disclosure.edinet_yfinance_impl import (
    EdinetYfinanceDisclosureProvider,
)

_API_KEY = "fake-api-key-for-test"
_STOCK = "2914"
_OTHER_STOCK = "1301"
_DOC = "S100FAKE"
_OTHER_STOCK_DOC = "S100FAKS"
_CANARY = "S100FAKO"  # ほかの会社の臨時報告書(確かめの候補)
_SUBMIT_DAY = "2026-12-01"
# JST 2026-12-02(水)10:00。初回の遡り 3 日で 11/30〜12/2 の平日を走査する。
_NOW = dt.datetime(2026, 12, 2, 1, 0, tzinfo=dt.UTC)
_FINDER_LOGGER = "jstock_advisor.infrastructure.edinet.disclosure_finder"
_DEFERRED = "edinet document confirmation deferred"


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


_GOOD = (
    _zip(
        {
            "XBRL_TO_CSV/jpcrp050300-esr-001_E00000-000.csv": _csv(
                [
                    (
                        "jpcrp-esr_cor:ReasonForFilingTextBlock",
                        "提出理由 [テキストブロック]",
                        "架空の提出理由の本文",
                    )
                ]
            )
        }
    ),
    "application/octet-stream",
)
_JSON_404 = (json.dumps({"metadata": {"status": "404"}}).encode("utf-8"), "application/json")
_PDF = (b"%PDF-1.7 fake", "application/pdf")
_BROKEN_ZIP = (b"PK\x03\x04broken", "application/octet-stream")


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid/", code, "x", {}, None)  # type: ignore[arg-type]


class _Response(io.BytesIO):
    def __init__(self, data: bytes, content_type: str | None) -> None:
        super().__init__(data)
        self.headers = {"Content-Type": content_type} if content_type else {}

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class _Edinet:
    """EDINET API の代役。一覧は日付ごと、書類取得は書類番号ごと(`outage` なら全て失敗)。"""

    def __init__(self) -> None:
        self.lists: dict[str, list[dict[str, Any]]] = {}
        self.documents: dict[str, Any] = {}
        self.download_calls: list[str] = []
        self.outage: Any = None

    def add(self, doc_id: str, sec_code: str = "29140", doc_type: str = "180") -> None:
        self.lists.setdefault(_SUBMIT_DAY, []).append(
            {
                "secCode": sec_code,
                "docID": doc_id,
                "docTypeCode": doc_type,
                "submitDateTime": f"{_SUBMIT_DAY} 15:00",
            }
        )

    def urlopen(self, url: str, timeout: int = 0) -> Any:
        del timeout
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("/documents.json"):
            day = query["date"][0]
            body = json.dumps({"results": self.lists.get(day, [])}).encode("utf-8")
            return _Response(body, "application/json")
        doc_id = parsed.path.rsplit("/", 1)[-1]
        self.download_calls.append(doc_id)
        behaviour = self.outage if self.outage is not None else self.documents[doc_id]
        if isinstance(behaviour, BaseException):
            raise behaviour
        data, content_type = behaviour
        return _Response(data, content_type)


@pytest.fixture
def edinet(monkeypatch: pytest.MonkeyPatch) -> _Edinet:
    fake = _Edinet()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    return fake


def _source(tmp_path: Path) -> EdinetDocumentSource:
    return EdinetDocumentSource(
        client=EdinetClient(api_key=_API_KEY),
        repository=EdinetDailyDocumentListCacheRepository(store_dir=tmp_path / "daily"),
        refresh_window_days=7,
        refresh_ttl_minutes=0,
        negative_ttl_minutes=0,
    )


def _repo(tmp_path: Path) -> EdinetDisclosureCacheRepository:
    return EdinetDisclosureCacheRepository(store_dir=tmp_path / "cache")


def _scan(
    tmp_path: Path,
    now: dt.datetime = _NOW,
    stock: str = _STOCK,
    source: EdinetDocumentSource | None = None,
) -> ExtraordinaryReportScanResult:
    return find_extraordinary_reports(
        source or _source(tmp_path), _repo(tmp_path), stock, now, initial_lookback_days=3
    )


def _failures(tmp_path: Path, stock: str = _STOCK) -> dict[str, EdinetDocumentFailure]:
    saved = _repo(tmp_path).get(stock)
    return {f.doc_id: f for f in saved.document_failures} if saved else {}


def _records(tmp_path: Path, stock: str = _STOCK) -> list[str]:
    saved = _repo(tmp_path).get(stock)
    return [r.doc_id for r in saved.records] if saved else []


def _deferred(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if _DEFERRED in r.getMessage()]


# --- 合格基準 1・2・5: 一律の障害では確定せず、直った後に取り込んで速報の候補になる ----------


@pytest.mark.parametrize(
    "outage",
    [_JSON_404, _http_error(404)],
    ids=["json_404", "http_404"],
)
def test_uniform_outage_never_confirms_and_recovers(
    tmp_path: Path, edinet: _Edinet, caplog: pytest.LogCaptureFixture, outage: Any
) -> None:
    edinet.add(_DOC)
    edinet.add(_CANARY, sec_code="99990")
    edinet.documents[_DOC] = _GOOD
    edinet.documents[_CANARY] = _GOOD
    edinet.outage = outage  # 書類取得だけが一律に失敗する(一覧は取れる)

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        runs = [_scan(tmp_path, _NOW + dt.timedelta(hours=h)) for h in (0, 25, 49)]

    assert [r.complete for r in runs] == [False, False, False]
    failure = _failures(tmp_path)[_DOC]
    assert failure.state is EdinetDocumentFailureState.PENDING, "一律の障害の間に確定している"
    assert failure.first_failed_at == _NOW
    assert failure.decided_at is None
    assert len(_deferred(caplog)) == 2  # 25 時間・49 時間の実行で、確定を見送った
    assert _records(tmp_path) == []

    # 障害が直った(JST 12/4 12:00)。保留の書類を取り込み、速報の候補になる。
    edinet.outage = None
    recovered_at = _NOW + dt.timedelta(hours=50)
    provider = EdinetYfinanceDisclosureProvider(
        document_source=_source(tmp_path), cache_repository=_repo(tmp_path), now=recovered_at
    )
    result = provider.get_disclosures(_STOCK, dt.date(2026, 11, 27))

    assert result.is_available
    assert [d.source_document_id for d in result.disclosures] == [f"edinet:{_DOC}"]
    assert _failures(tmp_path) == {}
    assert _records(tmp_path) == [_DOC]


# --- 合格基準 3: 書類に固有の失敗は、今と同じく 24 時間以上・2 回以上で確定する ------------


@pytest.mark.parametrize(
    ("response", "reason"),
    [(_JSON_404, "API_404"), (_http_error(404), "HTTP_404"), (_BROKEN_ZIP, "BROKEN_ZIP")],
    ids=["json_404", "http_404", "broken_zip"],
)
def test_document_specific_failure_is_confirmed_after_24_hours(
    tmp_path: Path, edinet: _Edinet, response: Any, reason: str
) -> None:
    edinet.add(_DOC)
    edinet.add(_CANARY, sec_code="99990")
    edinet.documents[_DOC] = response
    edinet.documents[_CANARY] = _GOOD

    first = _scan(tmp_path)
    before_limit = _scan(tmp_path, _NOW + dt.timedelta(hours=23, minutes=59))
    assert edinet.download_calls.count(_CANARY) == 0, "上限の前に確かめている"
    at_limit = _scan(tmp_path, _NOW + dt.timedelta(hours=24))

    assert (first.complete, before_limit.complete, at_limit.complete) == (False, False, True)
    failure = _failures(tmp_path)[_DOC]
    assert failure.state is EdinetDocumentFailureState.UNRETRIEVABLE
    assert failure.reason == reason
    assert failure.decided_at == _NOW + dt.timedelta(hours=24)
    assert edinet.download_calls.count(_CANARY) == 1
    # 確かめに使った書類は、記録にも失敗の記録にも入らない。
    assert _records(tmp_path) == []
    assert set(_failures(tmp_path)) == {_DOC}


def test_http_500_stays_transient(tmp_path: Path, edinet: _Edinet) -> None:
    """HTTP の 404 以外の状態コードは、これまでどおり一時的(保留にしない)。"""
    edinet.add(_DOC)
    edinet.documents[_DOC] = _http_error(500)

    result = _scan(tmp_path)

    assert result.complete is False
    assert _failures(tmp_path) == {}


# --- 合格基準 4: すぐ確定するものは確かめをしない -------------------------------------------


def test_immediately_unretrievable_document_is_not_health_checked(
    tmp_path: Path, edinet: _Edinet
) -> None:
    edinet.add(_DOC)
    edinet.add(_CANARY, sec_code="99990")
    edinet.documents[_DOC] = _PDF
    edinet.documents[_CANARY] = _GOOD

    result = _scan(tmp_path)

    assert result.complete is True
    assert _failures(tmp_path)[_DOC].state is EdinetDocumentFailureState.UNRETRIEVABLE
    assert _CANARY not in edinet.download_calls


# --- 合格基準 5: 確かめは提出日ごとに 1 回、最大 3 件、候補が無ければ確定しない --------------


def test_health_check_runs_once_per_date_across_stocks(tmp_path: Path, edinet: _Edinet) -> None:
    edinet.add(_DOC)
    edinet.add(_OTHER_STOCK_DOC, sec_code="13010")
    edinet.add(_CANARY, sec_code="99990")
    edinet.documents[_DOC] = _JSON_404
    edinet.documents[_OTHER_STOCK_DOC] = _JSON_404
    edinet.documents[_CANARY] = _GOOD
    _scan(tmp_path, stock=_STOCK)
    _scan(tmp_path, stock=_OTHER_STOCK)

    shared = _source(tmp_path)  # 1 回の実行(provider_factory と同じく source を共有する)
    later = _NOW + dt.timedelta(hours=24)
    _scan(tmp_path, later, stock=_STOCK, source=shared)
    _scan(tmp_path, later, stock=_OTHER_STOCK, source=shared)

    assert _failures(tmp_path, _STOCK)[_DOC].state is EdinetDocumentFailureState.UNRETRIEVABLE
    assert (
        _failures(tmp_path, _OTHER_STOCK)[_OTHER_STOCK_DOC].state
        is EdinetDocumentFailureState.UNRETRIEVABLE
    )
    assert edinet.download_calls.count(_CANARY) == 1, "確かめの結果を使い回していない"


def test_no_candidate_keeps_pending(
    tmp_path: Path, edinet: _Edinet, caplog: pytest.LogCaptureFixture
) -> None:
    edinet.add(_DOC)  # 同じ日に、ほかの書類が無い
    edinet.documents[_DOC] = _JSON_404
    _scan(tmp_path)

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        result = _scan(tmp_path, _NOW + dt.timedelta(hours=24))

    assert result.complete is False
    assert _failures(tmp_path)[_DOC].state is EdinetDocumentFailureState.PENDING
    assert len(_deferred(caplog)) == 1


@pytest.mark.parametrize(
    ("candidate_responses", "confirmed", "probed"),
    [
        ([_JSON_404, _http_error(503), _GOOD], True, 3),
        ([_JSON_404, urllib.error.URLError("down"), _PDF], True, 3),
        ([_JSON_404, _BROKEN_ZIP, _GOOD], True, 2),
        ([_JSON_404, _JSON_404, _JSON_404, _GOOD], False, 3),
    ],
    ids=[
        "third_zip_is_healthy",
        "third_pdf_is_healthy",
        "any_zip_answer_is_healthy",
        "fourth_is_never_tried",
    ],
)
def test_health_check_tries_up_to_three_candidates(
    tmp_path: Path,
    edinet: _Edinet,
    candidate_responses: list[Any],
    confirmed: bool,
    probed: int,
) -> None:
    edinet.add(_DOC)
    edinet.documents[_DOC] = _JSON_404
    candidates = [f"S100CAN{i}" for i in range(len(candidate_responses))]
    for doc_id, response in zip(candidates, candidate_responses, strict=True):
        edinet.add(doc_id, sec_code="99990")
        edinet.documents[doc_id] = response
    _scan(tmp_path)
    edinet.download_calls.clear()

    _scan(tmp_path, _NOW + dt.timedelta(hours=24))

    state = _failures(tmp_path)[_DOC].state
    assert (state is EdinetDocumentFailureState.UNRETRIEVABLE) is confirmed
    assert [c for c in edinet.download_calls if c != _DOC] == candidates[:probed]


def test_failing_document_is_not_its_own_candidate(tmp_path: Path, edinet: _Edinet) -> None:
    """失敗した書類そのものは確かめに使わない(使うと、残りの 2 件しか試せない)。"""
    edinet.add(_DOC)
    edinet.documents[_DOC] = _JSON_404
    for doc_id, response in [("S100FAKF", _JSON_404), ("S100FAKG", _JSON_404), ("S100FAKH", _GOOD)]:
        edinet.add(doc_id, sec_code="99990")  # 書類番号は全て _DOC より後
        edinet.documents[doc_id] = response
    _scan(tmp_path)
    edinet.download_calls.clear()

    _scan(tmp_path, _NOW + dt.timedelta(hours=24))

    assert edinet.download_calls == [_DOC, "S100FAKF", "S100FAKG", "S100FAKH"]
    assert _failures(tmp_path)[_DOC].state is EdinetDocumentFailureState.UNRETRIEVABLE


def test_other_types_are_tried_before_extraordinary_reports(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """臨時報告書以外の種別を先に試す(保留になるのは保有銘柄の臨時報告書だけのため)。"""
    edinet.add(_DOC)
    edinet.documents[_DOC] = _JSON_404
    edinet.add("S100AAAA", sec_code="99990", doc_type="190")  # 書類番号は小さいが、種別が後
    edinet.documents["S100AAAA"] = _GOOD
    edinet.add("S100ZZZZ", sec_code="99990", doc_type="120")
    edinet.documents["S100ZZZZ"] = _GOOD
    _scan(tmp_path)
    edinet.download_calls.clear()

    _scan(tmp_path, _NOW + dt.timedelta(hours=24))

    assert [c for c in edinet.download_calls if c != _DOC] == ["S100ZZZZ"]


# --- R1(MANAGER の diff レビュー): ほかの保有銘柄の書類に固有の失敗が確かめを妨げない -------

_HOLDINGS = [("13010", "S100FAKA"), ("13020", "S100FAKB"), ("13030", "S100FAKC")]


def _add_failing_holdings(edinet: _Edinet) -> None:
    """ほかの保有銘柄 3 つの臨時報告書が、同じ日に書類に固有の失敗をする(書類番号は小さい)。"""
    for sec_code, doc_id in _HOLDINGS:
        edinet.add(doc_id, sec_code=sec_code)
        edinet.documents[doc_id] = _JSON_404


def test_documents_failed_in_this_run_are_not_candidates(tmp_path: Path, edinet: _Edinet) -> None:
    """この実行で既に取得に失敗した書類は、確かめの候補から除く。"""
    _add_failing_holdings(edinet)
    edinet.add(_DOC)
    edinet.documents[_DOC] = _JSON_404
    edinet.add("S100ZZZZ", sec_code="99990")  # 健全な臨時報告書(書類番号は最後)
    edinet.documents["S100ZZZZ"] = _GOOD
    _scan(tmp_path)
    later = _NOW + dt.timedelta(hours=24)
    shared = _source(tmp_path)
    # ほかの保有銘柄の書類は、同じ実行の中で先に取得に失敗する(まだ上限の前)。
    for sec_code, _doc_id in _HOLDINGS:
        _scan(tmp_path, later, stock=sec_code[:4], source=shared)
    edinet.download_calls.clear()

    _scan(tmp_path, later, source=shared)

    assert _failures(tmp_path)[_DOC].state is EdinetDocumentFailureState.UNRETRIEVABLE
    assert [c for c in edinet.download_calls if c != _DOC] == ["S100ZZZZ"]


def test_failing_holdings_checked_first_do_not_block_confirmation(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """並びで最初に確かめる場合も、ほかの種別の書類で確かめられる(ほかの保有銘柄の書類は
    この実行でまだ取得していないため、取得の失敗では除けない)。"""
    _add_failing_holdings(edinet)
    edinet.add(_DOC)
    edinet.documents[_DOC] = _JSON_404
    edinet.add("S100ZZZZ", sec_code="99990", doc_type="120")
    edinet.documents["S100ZZZZ"] = _GOOD
    _scan(tmp_path)
    edinet.download_calls.clear()

    _scan(tmp_path, _NOW + dt.timedelta(hours=24))

    assert _failures(tmp_path)[_DOC].state is EdinetDocumentFailureState.UNRETRIEVABLE
    assert [c for c in edinet.download_calls if c != _DOC] == ["S100ZZZZ"]


def test_source_health_check_contract(tmp_path: Path, edinet: _Edinet) -> None:
    """source の method: True は提出日ごとに覚え、False は覚えない。失敗した書類は除く。"""
    edinet.documents["S100CAN0"] = _JSON_404
    edinet.documents["S100CAN1"] = _PDF
    edinet.documents["S100CAN2"] = _JSON_404
    source = _source(tmp_path)
    day = dt.date(2026, 12, 1)

    assert source.download_api_is_healthy(day, []) is False
    assert source.download_api_is_healthy(day, ["S100CAN0"]) is False
    # False は覚えず、失敗した S100CAN0 を除いて試し直す。
    assert source.download_api_is_healthy(day, ["S100CAN0", "S100CAN1"]) is True
    assert source.download_api_is_healthy(day, ["S100CAN0", "S100CAN1"]) is True
    assert edinet.download_calls == ["S100CAN0", "S100CAN1"]
    # 通常の取得で失敗した書類も、候補から除く。
    other_day = dt.date(2026, 12, 2)
    assert source.download_document_zip("S100CAN2").succeeded is False
    assert source.download_api_is_healthy(other_day, ["S100CAN2"]) is False
    assert edinet.download_calls == ["S100CAN0", "S100CAN1", "S100CAN2"]


# --- 合格基準 6: 保留は最後の失敗から 60 日を過ぎたら消す ----------------------------------


def _seed_pending(tmp_path: Path, doc_id: str, first: dt.datetime, last: dt.datetime) -> None:
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK,
            records=[],
            oldest_scanned_date="2026-11-30",
            newest_scanned_date="2026-11-29",
            updated_at=last,
            document_failures=[
                EdinetDocumentFailure(
                    doc_id=doc_id,
                    doc_type_code="180",
                    submit_date=dt.date(2026, 9, 1),
                    reason="API_404",
                    state=EdinetDocumentFailureState.PENDING,
                    first_failed_at=first,
                    last_failed_at=last,
                )
            ],
        )
    )


@pytest.mark.parametrize(
    ("elapsed", "kept"),
    [(dt.timedelta(days=60), True), (dt.timedelta(days=60, seconds=1), False)],
    ids=["exactly_60_days_kept", "after_60_days_removed"],
)
def test_pending_not_seen_for_60_days_is_removed(
    tmp_path: Path, edinet: _Edinet, elapsed: dt.timedelta, kept: bool
) -> None:
    # 一覧から消えた書類の保留(走査の範囲に現れない)。
    _seed_pending(tmp_path, "S100GONE", _NOW - elapsed - dt.timedelta(days=1), _NOW - elapsed)

    _scan(tmp_path)

    assert ("S100GONE" in _failures(tmp_path)) is kept


def test_pending_still_being_retried_is_not_removed(tmp_path: Path, edinet: _Edinet) -> None:
    """走査の範囲にある保留は、最初の失敗が古くても、最後の失敗が新しくなるので消えない。"""
    edinet.add(_DOC)
    edinet.documents[_DOC] = _JSON_404  # 確かめの候補が無いので確定もしない
    first = _NOW - dt.timedelta(days=90)
    _seed_pending(tmp_path, _DOC, first, _NOW - dt.timedelta(hours=8))

    _scan(tmp_path)
    _scan(tmp_path, _NOW + dt.timedelta(days=1))

    failure = _failures(tmp_path)[_DOC]
    assert failure.state is EdinetDocumentFailureState.PENDING
    assert failure.first_failed_at == first
    assert failure.last_failed_at == _NOW + dt.timedelta(days=1)
