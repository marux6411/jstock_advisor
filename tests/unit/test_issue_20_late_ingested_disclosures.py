"""Issue #20: 提出から 7 日より後に取り込んだ臨時報告書を、重要開示の速報の対象にする。

背景: provider は記録のうち提出日が「今日 - 7 日」以降のものだけを返していたため、EDINET の
取得障害が 7 日を超えて続いた後に取り込んだ書類は、速報の対象にならなかった。

固定する契約(設計 = #20 issuecomment-7351537684。USER 決定 = 7400915483。MANAGER の判断 =
7537105032。追加の基準 = 7403824373):

1. 記録に `first_ingested_on`(初めて取り込んだ日。JST の暦日)を持たせる。値を入れるのは、
   走査済みの範囲がある cache への差分の走査で足した記録だけ。cache が無い走査・初回の走査が
   完了していない cache(#19 の保留だけの cache)では None。
2. 速報の対象 = 公開日が直近 7 日以内、または、初めて取り込んだ日が直近 7 日以内で公開日が
   直近 90 日以内。後者だけに当たる速報には「お知らせの遅れ」の 1 行を足す(案 Y)。
3. 同じ書類は 1 回だけ送る(#15 の識別)。既存の記録(値なし)では今の動作を変えない。
4. #21 の作り直しは `first_ingested_on` を引き継ぐ。判定(provider の `since` = 30 日)は
   遅れて取り込んだ書類を受け取らない。
5. 値が None の記録は、保存の JSON にキーを出さない(戻したコードが読める形)。

EDINET の client・LINE の client・保有の一覧だけを代役にし、finder・provider・service・
通知・記録は実物でつなぐ。値は全て架空(銘柄・書類番号・キーワード・本文)。
"""

from __future__ import annotations

import datetime as dt
import inspect
import io
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jstock_advisor.cli import analyze as cli_module
from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.entities.common import DataSourceReference
from jstock_advisor.domain.entities.enums import SourceType
from jstock_advisor.infrastructure.edinet.client import EdinetClient
from jstock_advisor.infrastructure.edinet.disclosure_finder import (
    EdinetDisclosureCache,
    EdinetDisclosureCacheRepository,
    EdinetDisclosureRecord,
    EdinetDocumentFailure,
    EdinetDocumentFailureState,
    find_extraordinary_reports,
)
from jstock_advisor.infrastructure.edinet.document_list_cache import (
    EdinetDailyDocumentListCacheRepository,
    EdinetDocumentSource,
)
from jstock_advisor.infrastructure.local_repository.notification_claim_repository import (
    NotificationClaimRepository,
)
from jstock_advisor.infrastructure.local_repository.notification_log_repository import (
    NotificationLogRepository,
)
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    RecommendationRepository,
)
from jstock_advisor.interfaces.disclosure import DisclosureQueryResult
from jstock_advisor.interfaces.types import Disclosure
from jstock_advisor.lambda_handlers import disclosure_check_handler as handler_module
from jstock_advisor.providers.disclosure.edinet_yfinance_impl import (
    EdinetYfinanceDisclosureProvider,
)
from jstock_advisor.services.disclosure_check_service import DisclosureCheckService
from jstock_advisor.services.line_notification_service import LineNotificationService

_BASE_CONFIG = load_config()
_KW_KO = "架空語甲"
_KW_OTSU = "架空語乙"
# config の並び(sorted と違う順。sorted では 乙〔U+4E59〕が 甲〔U+7532〕より前)。
# 検知の結果は sorted(#12 の C1)。
_KEYWORDS = [_KW_KO, _KW_OTSU]
_CONFIG: AppConfig = _BASE_CONFIG.model_copy(
    update={"sell": _BASE_CONFIG.sell.model_copy(update={"disclosure_risk_keywords": _KEYWORDS})}
)

_API_KEY = "fake-api-key-for-test"
_STOCK = "0000"
_SEC = "00000"
_NAME = "架空銘柄A"
_DOC = "S100FAKE"
_SUBMIT_DAY = "2026-12-01"  # 火曜
# JST 2026-11-30(月)10:00。初回の走査(cache を作る)。
_FIRST_RUN = dt.datetime(2026, 11, 30, 1, 0, tzinfo=dt.UTC)
# JST 2026-12-02(水)10:00。障害の間の実行。
_OUTAGE_RUN = dt.datetime(2026, 12, 2, 1, 0, tzinfo=dt.UTC)
# JST 2026-12-11(金)10:00。回復した実行(提出から 10 日後)。
_RECOVERED_RUN = dt.datetime(2026, 12, 11, 1, 0, tzinfo=dt.UTC)
_JST = dt.timezone(dt.timedelta(hours=9))

_ACTION_LINE = "対応内容: 開示内容を確認し、投資前提に影響がないか確認してください。"
_DISCLAIMER_LINE = "※最終的な投資判断は利用者が行ってください。"
_FINDER_LOGGER = "jstock_advisor.infrastructure.edinet.disclosure_finder"
_SERVICE_LOGGER = "jstock_advisor.services.disclosure_check_service"
_SECRET_TEXT = f"架空の提出理由。{_KW_KO}について。"


def _zip_with_reason(text: str) -> bytes:
    header = (
        "要素ID\t項目名\tコンテキストID\t相対年度\t連結・個別\t期間・時点\tユニットID\t単位\t値\n"
    )
    row = (
        '"jpcrp-esr_cor:ReasonForFilingTextBlock"\t"提出理由 [テキストブロック]"\t"c"\t'
        f'"当期"\t"連結"\t"時点"\t"-"\t"-"\t"{text}"\n'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "XBRL_TO_CSV/jpcrp050300-esr-001_E00000-000.csv", (header + row).encode("utf-16")
        )
    return buf.getvalue()


_GOOD = (_zip_with_reason(_SECRET_TEXT), "application/octet-stream")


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
    """EDINET API の代役。一覧は日付ごと、書類取得は書類番号ごと。"""

    def __init__(self) -> None:
        self.lists: dict[str, list[dict[str, Any]]] = {}
        self.documents: dict[str, Any] = {}

    def add(self, doc_id: str, day: str = _SUBMIT_DAY) -> None:
        self.lists.setdefault(day, []).append(
            {
                "secCode": _SEC,
                "docID": doc_id,
                "docTypeCode": "180",
                "submitDateTime": f"{day} 15:00",
            }
        )

    def urlopen(self, url: str, timeout: int = 0) -> Any:
        del timeout
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("/documents.json"):
            body = json.dumps({"results": self.lists.get(query["date"][0], [])}).encode("utf-8")
            return _Response(body, "application/json")
        behaviour = self.documents[parsed.path.rsplit("/", 1)[-1]]
        if isinstance(behaviour, BaseException):
            raise behaviour
        data, content_type = behaviour
        return _Response(data, content_type)


@pytest.fixture
def edinet(monkeypatch: pytest.MonkeyPatch) -> _Edinet:
    fake = _Edinet()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    return fake


class _FakeLineClient:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def push_message(self, text: str) -> None:
        self.sent.append(text)

    def reply_message(self, reply_token: str, text: str) -> None:
        self.sent.append(text)


class _FakePortfolio:
    def __init__(self, holdings: list[tuple[str, str, str]]) -> None:
        self._holdings = [
            SimpleNamespace(owner=o, stock_code=c, stock_name=n) for o, c, n in holdings
        ]

    def list_holdings(self) -> list[Any]:
        return list(self._holdings)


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


def _notifier(tmp_path: Path, line: _FakeLineClient) -> LineNotificationService:
    store = tmp_path / "local_store"
    return LineNotificationService(
        line_client=line,  # type: ignore[arg-type]
        notification_log_repository=NotificationLogRepository(store_dir=store),
        recommendation_repository=RecommendationRepository(store_dir=store),
        config=_CONFIG,
        notification_claim_repository=NotificationClaimRepository(store_dir=store),
    )


def _run(tmp_path: Path, line: _FakeLineClient, now: dt.datetime) -> tuple[int, int]:
    """handler と同じ順で、finder → provider → service → 通知 → 記録を実物でつなぐ。"""
    provider = EdinetYfinanceDisclosureProvider(
        document_source=_source(tmp_path), cache_repository=_repo(tmp_path), now=now
    )
    service = DisclosureCheckService(
        disclosure_provider=provider,
        config=_CONFIG,
        portfolio_service=_FakePortfolio([("owner-a", _STOCK, _NAME)]),  # type: ignore[arg-type]
    )
    alerts = service.check_holdings(now)
    notifier = _notifier(tmp_path, line)
    notified = 0
    for alert in alerts:
        if notifier.notify_disclosure_risk(
            stock_code=alert.stock_code,
            disclosure_title=alert.disclosure.title,
            disclosure_summary=alert.disclosure.summary,
            matched_keywords=alert.matched_keywords,
            published_at=alert.disclosure.published_at,
            now=now,
            stock_name=alert.stock_name,
            source_document_id=alert.disclosure.source_document_id,
            late_ingestion_days=alert.late_ingestion_days,
        ):
            notified += 1
    return len(alerts), notified


def _records(tmp_path: Path) -> list[EdinetDisclosureRecord]:
    saved = _repo(tmp_path).get(_STOCK)
    return list(saved.records) if saved else []


def _late_message(days: int) -> str:
    return "\n".join(
        [
            f"【重要開示検知】{_STOCK} {_NAME}",
            f"検出キーワード: {_KW_KO}",
            "開示タイトル: 臨時報告書",
            f"概要: {_SECRET_TEXT}",
            _ACTION_LINE,
            "開示日時: 2026-12-01 09:00 JST",
            "お知らせの遅れ: EDINET からの取り込みが遅れたため、"
            f"提出から {days} 日後のお知らせです。",
            _DISCLAIMER_LINE,
        ]
    )


# --- 合格基準 1: 10 日後に初めて取り込んだ書類が、1 回だけ速報になる ----------------------


def test_document_ingested_10_days_late_is_alerted_once_with_delay_line(
    tmp_path: Path, edinet: _Edinet
) -> None:
    line = _FakeLineClient()
    assert _run(tmp_path, line, _FIRST_RUN) == (0, 0)  # cache を作る(書類はまだ無い)

    edinet.add(_DOC)
    edinet.documents[_DOC] = _http_error(500)  # 書類取得の一時的な障害
    assert _run(tmp_path, line, _OUTAGE_RUN) == (0, 0)
    assert _records(tmp_path) == []

    edinet.documents[_DOC] = _GOOD  # 提出から 10 日後に回復
    assert _run(tmp_path, line, _RECOVERED_RUN) == (1, 1)

    assert line.sent == [_late_message(10)]
    record = _records(tmp_path)[0]
    assert record.first_ingested_on == dt.date(2026, 12, 11)

    # 同じ日の後の実行・翌営業日の実行では送らない(書類番号の識別)。
    assert _run(tmp_path, line, _RECOVERED_RUN + dt.timedelta(hours=5, minutes=30)) == (1, 0)
    assert _run(tmp_path, line, _RECOVERED_RUN + dt.timedelta(days=3)) == (1, 0)
    assert len(line.sent) == 1


# --- 合格基準 2: 既存の記録と、cache が無い走査では、今の動作を変えない -------------------


def test_existing_record_without_value_is_not_alerted_late(tmp_path: Path, edinet: _Edinet) -> None:
    """修正の前に取り込んだ記録(値なし。提出 10 日前・キーワードあり)は送らない。"""
    edinet.lists = {}
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK,
            records=[
                EdinetDisclosureRecord(
                    doc_id=_DOC, submit_date=dt.date(2026, 12, 1), summary=_SECRET_TEXT
                )
            ],
            oldest_scanned_date="2026-10-01",
            newest_scanned_date="2026-12-10",
            updated_at=_RECOVERED_RUN - dt.timedelta(days=1),
        )
    )
    line = _FakeLineClient()

    assert _run(tmp_path, line, _RECOVERED_RUN) == (0, 0)
    assert line.sent == []


def test_first_scan_of_a_stock_does_not_mark_records_late(tmp_path: Path, edinet: _Edinet) -> None:
    """cache が無い走査(初めての銘柄)で足した提出 10 日前の書類は、遅れの対象にしない。"""
    edinet.add(_DOC)
    edinet.documents[_DOC] = _GOOD
    line = _FakeLineClient()

    assert _run(tmp_path, line, _RECOVERED_RUN) == (0, 0)
    assert [r.first_ingested_on for r in _records(tmp_path)] == [None]


def test_unreadable_cache_rescan_does_not_mark_records_late(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """cache を読めない(LENIENT で cache 無しの扱い)走査も、遅れの対象にしない。"""
    edinet.add(_DOC)
    edinet.documents[_DOC] = _GOOD
    store_file = tmp_path / "cache" / "edinet_disclosure_cache.json"
    store_file.parent.mkdir(parents=True)
    # 戻したコードなどが書いた、今の model で読めない項目(extra="forbid")。
    store_file.write_text(
        json.dumps([{"stock_code": _STOCK, "unknown_field": 1}]), encoding="utf-8"
    )
    line = _FakeLineClient()

    assert _run(tmp_path, line, _RECOVERED_RUN) == (0, 0)
    assert [r.first_ingested_on for r in _records(tmp_path)] == [None]


def test_cache_with_only_pending_from_first_scan_does_not_mark_records_late(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """初回の走査が 1 日も完了せず、保留だけを残した cache(#19。走査済みの末尾が開始より前)
    からの走査で足した書類は、初めて見た過去の書類として扱う。"""
    edinet.add(_DOC)
    edinet.documents[_DOC] = _GOOD
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK,
            records=[],
            oldest_scanned_date="2026-10-12",
            newest_scanned_date="2026-10-11",
            updated_at=_RECOVERED_RUN - dt.timedelta(days=1),
            document_failures=[
                EdinetDocumentFailure(
                    doc_id="S100PEND",
                    doc_type_code="180",
                    submit_date=dt.date(2026, 10, 20),
                    reason="API_404",
                    state=EdinetDocumentFailureState.PENDING,
                    first_failed_at=_RECOVERED_RUN - dt.timedelta(hours=2),
                    last_failed_at=_RECOVERED_RUN - dt.timedelta(hours=2),
                )
            ],
        )
    )
    line = _FakeLineClient()

    assert _run(tmp_path, line, _RECOVERED_RUN) == (0, 0)
    assert [(r.doc_id, r.first_ingested_on) for r in _records(tmp_path)] == [(_DOC, None)]


# --- 合格基準 1(境界): 7 日・90 日 -------------------------------------------------------

_TODAY = dt.date(2026, 12, 11)  # _RECOVERED_RUN の JST の暦日


def _disclosure(published_on: dt.date, ingested_on: dt.date | None) -> Disclosure:
    return Disclosure(
        stock_code=_STOCK,
        published_at=dt.datetime.combine(published_on, dt.time.min, tzinfo=dt.UTC),
        title="臨時報告書",
        category="臨時報告書",
        summary=_SECRET_TEXT,
        url=None,
        source=DataSourceReference(
            provider="fake",
            fetched_at=_RECOVERED_RUN,
            source_type=SourceType.TDNET_EDINET,
            primary_source_flag=True,
        ),
        source_document_id="edinet:S100FAKE",
        first_ingested_on=ingested_on,
    )


class _FakeProvider:
    def __init__(self, disclosures: list[Disclosure]) -> None:
        self._disclosures = disclosures
        self.queries: list[tuple[str, dt.date]] = []

    def get_disclosures(self, stock_code: str, since: dt.date) -> DisclosureQueryResult:
        self.queries.append((stock_code, since))
        return DisclosureQueryResult.available(list(self._disclosures))

    def get_next_earnings_date(self, stock_code: str) -> dt.date | None:
        raise AssertionError("not used")


def _service_alerts(disclosure: Disclosure) -> list[Any]:
    service = DisclosureCheckService(
        disclosure_provider=_FakeProvider([disclosure]),
        config=_CONFIG,
        portfolio_service=_FakePortfolio([("owner-a", _STOCK, _NAME)]),  # type: ignore[arg-type]
    )
    return service.check_holdings(_RECOVERED_RUN)


@pytest.mark.parametrize(
    ("published_on", "ingested_on", "late_days"),
    [
        # 公開日が 7 日の窓の中: 今と同じ(遅れの行なし)。取り込んだ日によらない。
        (_TODAY - dt.timedelta(days=7), _TODAY, None),
        (_TODAY - dt.timedelta(days=7), None, None),
        # 窓の外で、今日取り込んだ: 遅れて取り込んだ開示(日数 = 公開日から今日まで)
        (_TODAY - dt.timedelta(days=8), _TODAY, 8),
        # 取り込んだ日が 7 日の窓の端
        (_TODAY - dt.timedelta(days=30), _TODAY - dt.timedelta(days=7), 30),
        # 公開日が 90 日ちょうど
        (_TODAY - dt.timedelta(days=90), _TODAY, 90),
    ],
    ids=["window_with_value", "window_without_value", "late_8", "ingested_7_days_ago", "late_90"],
)
def test_alert_targets(
    published_on: dt.date, ingested_on: dt.date | None, late_days: int | None
) -> None:
    alerts = _service_alerts(_disclosure(published_on, ingested_on))

    assert [a.late_ingestion_days for a in alerts] == [late_days]


@pytest.mark.parametrize(
    ("published_on", "ingested_on"),
    [
        (_TODAY - dt.timedelta(days=8), None),  # 既存の記録(値なし)
        (_TODAY - dt.timedelta(days=30), _TODAY - dt.timedelta(days=8)),  # 取り込みが古い
        (_TODAY - dt.timedelta(days=91), _TODAY),  # 公開日が 90 日より前
        (_TODAY - dt.timedelta(days=100), _TODAY),
    ],
    ids=["no_value", "ingested_8_days_ago", "published_91_days_ago", "published_100_days_ago"],
)
def test_not_alert_targets(published_on: dt.date, ingested_on: dt.date | None) -> None:
    assert _service_alerts(_disclosure(published_on, ingested_on)) == []


def test_service_queries_provider_with_90_days_in_jst() -> None:
    provider = _FakeProvider([])
    DisclosureCheckService(
        disclosure_provider=provider,
        config=_CONFIG,
        portfolio_service=_FakePortfolio([("owner-a", _STOCK, _NAME)]),  # type: ignore[arg-type]
    ).check_holdings(dt.datetime(2026, 12, 10, 15, 0, tzinfo=dt.UTC))  # JST 12/11 00:00

    assert provider.queries == [(_STOCK, dt.date(2026, 9, 12))]


def test_document_published_100_days_ago_added_late_is_not_alerted(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """差分の走査で、提出 100 日前の書類を足しても送らない(90 日の条件)。"""
    old_day = "2026-09-02"
    edinet.add(_DOC, day=old_day)
    edinet.documents[_DOC] = _GOOD
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK,
            records=[],
            oldest_scanned_date="2026-08-01",
            newest_scanned_date="2026-09-01",  # 9/02 から走査し直す
            updated_at=_RECOVERED_RUN - dt.timedelta(days=1),
        )
    )
    line = _FakeLineClient()

    assert _run(tmp_path, line, _RECOVERED_RUN) == (0, 0)
    # 取り込みの遅れは WARNING に残り、記録は #21 の 90 日の整理で保存されない。
    assert _records(tmp_path) == []


# --- 合格基準 1: #21 の作り直しは値を引き継ぐ。判定は遅れた書類を受け取らない --------------


def test_vocabulary_rebuild_keeps_first_ingested_on(tmp_path: Path, edinet: _Edinet) -> None:
    edinet.add(_DOC)
    edinet.documents[_DOC] = _GOOD
    ingested = dt.date(2026, 12, 9)
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK,
            records=[
                EdinetDisclosureRecord(
                    doc_id=_DOC,
                    submit_date=dt.date(2026, 12, 1),
                    summary="古い概要",
                    vocabulary_hash="old-hash",
                    first_ingested_on=ingested,
                )
            ],
            oldest_scanned_date="2026-10-01",
            newest_scanned_date="2026-12-10",
            updated_at=_RECOVERED_RUN - dt.timedelta(days=1),
        )
    )

    find_extraordinary_reports(
        _source(tmp_path), _repo(tmp_path), _STOCK, _RECOVERED_RUN, risk_vocabulary=[_KW_KO]
    )

    record = _records(tmp_path)[0]
    assert record.vocabulary_hash not in (None, "old-hash"), "作り直しが起きていない"
    assert record.first_ingested_on == ingested


def test_judgment_window_does_not_receive_late_documents(tmp_path: Path, edinet: _Edinet) -> None:
    """判定(`since` = 30 日)は、提出 40 日前・今日取り込んだ書類を受け取らない。"""
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK,
            records=[
                EdinetDisclosureRecord(
                    doc_id=_DOC,
                    submit_date=_TODAY - dt.timedelta(days=40),
                    summary=_SECRET_TEXT,
                    first_ingested_on=_TODAY,
                )
            ],
            oldest_scanned_date="2026-09-01",
            newest_scanned_date="2026-12-10",
            updated_at=_RECOVERED_RUN - dt.timedelta(days=1),
        )
    )
    provider = EdinetYfinanceDisclosureProvider(
        document_source=_source(tmp_path), cache_repository=_repo(tmp_path), now=_RECOVERED_RUN
    )

    result = provider.get_disclosures(_STOCK, _TODAY - dt.timedelta(days=30))

    assert result.is_available
    assert result.disclosures == []


# --- 合格基準 3: 保存の形 -------------------------------------------------------------------


def test_record_without_value_keeps_the_previous_shape() -> None:
    record = EdinetDisclosureRecord(doc_id=_DOC, submit_date=dt.date(2026, 12, 1), summary="x")

    assert json.loads(record.model_dump_json()) == {
        "doc_id": _DOC,
        "submit_date": "2026-12-01",
        "summary": "x",
    }
    with_value = record.model_copy(update={"first_ingested_on": dt.date(2026, 12, 11)})
    assert json.loads(with_value.model_dump_json())["first_ingested_on"] == "2026-12-11"
    assert EdinetDisclosureRecord.model_validate_json(with_value.model_dump_json()) == with_value


# --- 案 Y: 遅れの行・引数・ログ -------------------------------------------------------------


def test_late_ingestion_days_is_required_keyword_only() -> None:
    parameter = inspect.signature(LineNotificationService.notify_disclosure_risk).parameters[
        "late_ingestion_days"
    ]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_logs_do_not_contain_the_text(
    tmp_path: Path, edinet: _Edinet, caplog: pytest.LogCaptureFixture
) -> None:
    line = _FakeLineClient()
    _run(tmp_path, line, _FIRST_RUN)
    edinet.add(_DOC)
    edinet.documents[_DOC] = _http_error(500)
    _run(tmp_path, line, _OUTAGE_RUN)  # 提出の後の走査で取り込めなかった
    edinet.documents[_DOC] = _GOOD

    with caplog.at_level(logging.INFO):
        _run(tmp_path, line, _RECOVERED_RUN)

    finder = [
        r.getMessage()
        for r in caplog.records
        if r.name == _FINDER_LOGGER and "ingested late" in r.getMessage()
    ]
    service = [
        r.getMessage()
        for r in caplog.records
        if r.name == _SERVICE_LOGGER and "late-ingested candidate" in r.getMessage()
    ]
    assert finder == [
        "edinet disclosure ingested late stock_code=0000 doc_id=S100FAKE "
        "submit_date=2026-12-01 ingested_on=2026-12-11 days_late=10"
    ]
    assert service == [
        "disclosure_check late-ingested candidate stock_code=0000 doc_id=edinet:S100FAKE "
        "submit_date=2026-12-01 first_ingested_on=2026-12-11 matched=1"
    ]
    assert all("架空の提出理由" not in r.getMessage() for r in caplog.records)


# --- MANAGER の追加の基準(7403824373): handler 経由の本文のキーワードの順 -----------------


class _FrozenDatetime(dt.datetime):
    frozen: dt.datetime = _RECOVERED_RUN

    @classmethod
    def now(cls, tz: Any = None) -> dt.datetime:  # type: ignore[override]
        return cls.frozen if tz is None else cls.frozen.astimezone(tz)


class _FrozenDt:
    datetime = _FrozenDatetime

    def __getattr__(self, name: str) -> Any:
        return getattr(dt, name)


class _LambdaContext:
    function_name = "jstock-advisor-disclosure-check"


def test_handler_sends_late_alert_with_sorted_keywords(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """2 語が一致する遅れた開示: handler 経由の本文は、キーワードを sorted の順で並べ、
    遅れの行を足す(config の並びは sorted と違う)。"""
    summary = f"架空の概要。{_KW_OTSU}と{_KW_KO}。"
    late = _disclosure(dt.date(2026, 11, 29), _TODAY).model_copy(update={"summary": summary})
    provider = _FakeProvider([late])
    line = _FakeLineClient()
    store = tmp_path / "local_store"
    monkeypatch.setattr(handler_module, "dt", _FrozenDt())
    monkeypatch.setattr(handler_module, "load_config", lambda: _CONFIG)
    monkeypatch.setattr(
        handler_module,
        "build_real_provider_bundle",
        lambda now_, config: SimpleNamespace(disclosure=provider),
    )
    monkeypatch.setattr(
        handler_module,
        "DisclosureCheckService",
        lambda **kw: DisclosureCheckService(
            **kw,
            portfolio_service=_FakePortfolio([("owner-a", _STOCK, _NAME)]),  # type: ignore[arg-type]
        ),
    )
    monkeypatch.setattr(
        handler_module,
        "NotificationLogRepository",
        lambda: NotificationLogRepository(store_dir=store),
    )
    monkeypatch.setattr(
        handler_module,
        "NotificationClaimRepository",
        lambda: NotificationClaimRepository(store_dir=store),
    )
    monkeypatch.setattr(
        handler_module,
        "RecommendationRepository",
        lambda: RecommendationRepository(store_dir=store),
    )
    monkeypatch.setattr(handler_module, "build_line_client_for_run", lambda **kw: line)

    result = handler_module.handler({}, _LambdaContext())

    assert result == {"alerts": 1, "notified": 1}
    assert line.sent == [
        "\n".join(
            [
                f"【重要開示検知】{_STOCK} {_NAME}",
                f"検出キーワード: {_KW_OTSU}, {_KW_KO}",
                "開示タイトル: 臨時報告書",
                f"概要: {summary}",
                _ACTION_LINE,
                "開示日時: 2026-11-29 09:00 JST",
                "お知らせの遅れ: EDINET からの取り込みが遅れたため、"
                "提出から 12 日後のお知らせです。",
                _DISCLAIMER_LINE,
            ]
        )
    ]
    sorted_keywords = sorted(_KEYWORDS)
    assert sorted_keywords == [_KW_OTSU, _KW_KO]  # 期待の順は sorted
    assert sorted_keywords != _KEYWORDS  # config の並びとは違う


def test_cli_sends_late_alert_with_delay_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI `analyze disclosure-check --source real --notify` も遅れの行を足す(handler と同じ)。"""
    late = _disclosure(dt.date(2026, 11, 29), _TODAY)
    provider = _FakeProvider([late])
    line = _FakeLineClient()
    store = tmp_path / "local_store"
    monkeypatch.setattr(cli_module, "dt", _FrozenDt())
    monkeypatch.setattr(cli_module, "load_config", lambda: _CONFIG)
    monkeypatch.setattr(
        cli_module,
        "_build_providers",
        lambda source, now_, config: SimpleNamespace(disclosure=provider),
    )
    monkeypatch.setattr(
        cli_module,
        "DisclosureCheckService",
        lambda **kw: DisclosureCheckService(
            **kw,
            portfolio_service=_FakePortfolio([("owner-a", _STOCK, _NAME)]),  # type: ignore[arg-type]
        ),
    )
    monkeypatch.setattr(
        cli_module, "NotificationLogRepository", lambda: NotificationLogRepository(store_dir=store)
    )
    monkeypatch.setattr(
        cli_module,
        "NotificationClaimRepository",
        lambda: NotificationClaimRepository(store_dir=store),
    )
    monkeypatch.setattr(
        cli_module, "RecommendationRepository", lambda: RecommendationRepository(store_dir=store)
    )
    monkeypatch.setattr(cli_module, "build_line_client_from_env", lambda: line)

    cli_module.analyze_disclosure_check(notify=True, source="real")

    assert len(line.sent) == 1
    assert line.sent[0].splitlines()[-2] == (
        "お知らせの遅れ: EDINET からの取り込みが遅れたため、提出から 12 日後のお知らせです。"
    )


# --- 独立レビューの O1(MANAGER の判断 issuecomment-7542924907): 走査されなかった期間 -------
#
# 遅れて取り込んだ = 差分の走査で、前回の走査(cache の updated_at)の時点で既に提出されて
# いたのに取り込めなかった書類。走査されなかった期間に提出された書類は遅れにしない。


def _seed_cache(tmp_path: Path, *, newest: str, oldest: str, updated_at: dt.datetime) -> None:
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK,
            records=[],
            oldest_scanned_date=oldest,
            newest_scanned_date=newest,
            updated_at=updated_at,
        )
    )


def _ingested(tmp_path: Path) -> dict[str, dt.date | None]:
    return {r.doc_id: r.first_ingested_on for r in _records(tmp_path)}


def _late_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == _FINDER_LOGGER and "ingested late" in r.getMessage()
    ]


def test_o1_documents_from_an_unscanned_period_are_not_late(
    tmp_path: Path, edinet: _Edinet, caplog: pytest.LogCaptureFixture
) -> None:
    """60 日走査されなかった銘柄を保有にした: 空いた期間の書類は遅れにせず、送らない。"""
    _seed_cache(
        tmp_path,
        newest="2026-10-12",
        oldest="2026-08-01",
        updated_at=dt.datetime(2026, 10, 12, 1, 0, tzinfo=dt.UTC),
    )
    edinet.add(_DOC, day="2026-11-11")  # 提出 30 日前・語あり
    edinet.documents[_DOC] = _GOOD
    line = _FakeLineClient()

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        assert _run(tmp_path, line, _RECOVERED_RUN) == (0, 0)

    assert _ingested(tmp_path) == {_DOC: None}
    assert _late_warnings(caplog) == []
    assert line.sent == []


def test_o1_only_documents_submitted_before_the_previous_scan_are_late(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """取得の障害の後に走査されない期間がある: 前回の走査より前に提出された書類だけが遅れ。"""
    _seed_cache(
        tmp_path,
        newest="2026-11-17",  # 11/18 から先は取得の失敗で走査が止まっていた
        oldest="2026-10-01",
        updated_at=dt.datetime(2026, 11, 20, 1, 0, tzinfo=dt.UTC),  # JST 11/20 10:00
    )
    edinet.add("S100FAKA", day="2026-11-18")  # 前回の走査より前に提出
    edinet.add("S100FAKB", day="2026-11-25")  # 前回の走査の後に提出(走査されなかった期間)
    edinet.documents["S100FAKA"] = _GOOD
    edinet.documents["S100FAKB"] = _GOOD

    find_extraordinary_reports(_source(tmp_path), _repo(tmp_path), _STOCK, _RECOVERED_RUN)

    assert _ingested(tmp_path) == {"S100FAKA": _TODAY, "S100FAKB": None}


@pytest.mark.parametrize(
    ("submitted", "late"),
    [("2026-12-01 14:59", True), ("2026-12-01 15:00", False)],
    ids=["one_minute_before_previous_scan", "same_time_as_previous_scan"],
)
def test_o1_boundary_is_the_previous_scan_time_in_jst(
    tmp_path: Path, edinet: _Edinet, submitted: str, late: bool
) -> None:
    """前回の走査 = UTC 06:00(JST 15:00)。提出日時(JST)がそれより前なら遅れ。"""
    _seed_cache(
        tmp_path,
        newest="2026-11-30",
        oldest="2026-11-01",
        updated_at=dt.datetime(2026, 12, 1, 6, 0, tzinfo=dt.UTC),
    )
    edinet.lists.setdefault(_SUBMIT_DAY, []).append(
        {"secCode": _SEC, "docID": _DOC, "docTypeCode": "180", "submitDateTime": submitted}
    )
    edinet.documents[_DOC] = _GOOD

    find_extraordinary_reports(_source(tmp_path), _repo(tmp_path), _STOCK, _RECOVERED_RUN)

    assert _ingested(tmp_path) == {_DOC: _TODAY if late else None}


def test_o1_naive_previous_scan_time_is_read_as_utc(tmp_path: Path, edinet: _Edinet) -> None:
    """updated_at が naive なら UTC とみなす(JST 15:00 = UTC 06:00)。"""
    _seed_cache(
        tmp_path,
        newest="2026-11-30",
        oldest="2026-11-01",
        updated_at=dt.datetime(2026, 12, 1, 6, 0),  # noqa: DTZ001 - naive を意図して作る
    )
    edinet.lists.setdefault(_SUBMIT_DAY, []).append(
        {"secCode": _SEC, "docID": _DOC, "docTypeCode": "180", "submitDateTime": "2026-12-01 14:59"}
    )
    edinet.documents[_DOC] = _GOOD

    find_extraordinary_reports(_source(tmp_path), _repo(tmp_path), _STOCK, _RECOVERED_RUN)

    assert _ingested(tmp_path) == {_DOC: _TODAY}


# --- 独立レビューの O2〜O4 -----------------------------------------------------------------


def _seed_after_outage_started(tmp_path: Path) -> None:
    """12/1 の書類を、提出の後の走査(JST 12/2 10:00)で取り込めなかった cache。"""
    _seed_cache(
        tmp_path,
        newest="2026-11-30",
        oldest="2026-11-01",
        updated_at=_OUTAGE_RUN,
    )


@pytest.mark.parametrize(
    ("now", "ingested_on"),
    [
        (dt.datetime(2026, 12, 10, 14, 59, tzinfo=dt.UTC), dt.date(2026, 12, 10)),
        (dt.datetime(2026, 12, 10, 15, 0, tzinfo=dt.UTC), dt.date(2026, 12, 11)),
    ],
    ids=["utc_14_59_is_jst_same_day", "utc_15_00_is_jst_next_day"],
)
def test_o2_first_ingested_on_is_the_jst_calendar_date(
    tmp_path: Path, edinet: _Edinet, now: dt.datetime, ingested_on: dt.date
) -> None:
    _seed_after_outage_started(tmp_path)
    edinet.add(_DOC)
    edinet.documents[_DOC] = _GOOD

    find_extraordinary_reports(_source(tmp_path), _repo(tmp_path), _STOCK, now)

    assert _ingested(tmp_path) == {_DOC: ingested_on}


def test_o3_cache_with_exactly_one_scanned_day_is_incremental(
    tmp_path: Path, edinet: _Edinet
) -> None:
    """走査済みの範囲が 1 日だけ(newest == oldest)の cache も、差分の走査として扱う。"""
    _seed_cache(tmp_path, newest="2026-11-30", oldest="2026-11-30", updated_at=_OUTAGE_RUN)
    edinet.add(_DOC)
    edinet.documents[_DOC] = _GOOD

    find_extraordinary_reports(_source(tmp_path), _repo(tmp_path), _STOCK, _RECOVERED_RUN)

    assert _ingested(tmp_path) == {_DOC: _TODAY}


@pytest.mark.parametrize(
    ("submit_day", "warned"),
    [("2026-12-04", False), ("2026-12-03", True)],
    ids=["submitted_7_days_ago", "submitted_8_days_ago"],
)
def test_o4_late_warning_only_when_submitted_more_than_7_days_ago(
    tmp_path: Path,
    edinet: _Edinet,
    caplog: pytest.LogCaptureFixture,
    submit_day: str,
    warned: bool,
) -> None:
    _seed_cache(
        tmp_path,
        newest="2026-12-02",
        oldest="2026-11-01",
        updated_at=dt.datetime(2026, 12, 10, 1, 0, tzinfo=dt.UTC),
    )
    edinet.add(_DOC, day=submit_day)
    edinet.documents[_DOC] = _GOOD

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        find_extraordinary_reports(_source(tmp_path), _repo(tmp_path), _STOCK, _RECOVERED_RUN)

    assert _ingested(tmp_path) == {_DOC: _TODAY}
    assert (len(_late_warnings(caplog)) == 1) is warned
