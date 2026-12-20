"""Issue #15: 重要開示の速報の「同じ開示」の識別を、EDINET の書類番号で行う。

## 何の不具合か

本番の provider(`edinet_yfinance_impl.py`)は、全ての開示の題名を固定の「臨時報告書」、
公開日時を提出日の 00:00 UTC にする。速報の識別は `銘柄|公開日時|題名` の hash だったため、
**同じ銘柄に同じ日に提出された 2 件目以降の開示(訂正を含む)が、送信済みとして送られなかった**。
書類番号は銘柄の cache まで届いていたが、provider の境界で捨てていた。

## 修正(USER の決定。2026-12-02)

- 識別 = 案A: `Disclosure.source_document_id`(`edinet:<書類番号>`)を provider が入れ、
  識別を `sha256("v2|銘柄|識別子")` の先頭 16 桁にする。欠けた場合(None・空・空白)は
  旧い式に戻し、WARNING を出す。
- 移行 = M0: 旧い式の記録は見ない。反映後の最初の実行で、窓の中の送信済みの開示が
  1 回だけ再送されうる(このテストで件数を固定する)。
- 速報の「開示日時」の行は変えない(提出日の 09:00 JST のまま)。
- 同時の実行による二重送信は直さない(合格基準 2 から除く)。claim の identity の prev は、
  この Issue では触らなかった(Issue #22 で、速報の claim の identity から prev を外した)。

## つなぎ方(合格基準 1)

finder・銘柄の cache・書類一覧の cache(`EdinetDocumentSource`)・provider・
`DisclosureCheckService`・`LineNotificationService`・送信記録・claim は**全て実物**である。
代役は、EDINET の client・LINE の client・保有銘柄の一覧(`list_holdings()` だけ)の 3 つ。
Lambda handler と CLI `analyze disclosure-check` の両方を通す(片方で渡し忘れると、
その経路だけ不具合が残るため)。

値は全て架空である(銘柄コード・書類番号・概要・所有者)。時刻は literal で、wall clock を
使わない(handler・CLI の `dt` は固定の時刻へ差し替える)。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import io
import logging
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jstock_advisor.cli import analyze as cli_module
from jstock_advisor.config.loader import load_config
from jstock_advisor.domain.entities.common import DataSourceReference
from jstock_advisor.domain.entities.enums import NotificationType
from jstock_advisor.domain.entities.notification import NotificationLog
from jstock_advisor.infrastructure.edinet.disclosure_finder import (
    EdinetDisclosureCacheRepository,
)
from jstock_advisor.infrastructure.edinet.document_list_cache import (
    EdinetDailyDocumentListCacheRepository,
    EdinetDocumentSource,
)
from jstock_advisor.infrastructure.edinet.types import (
    EdinetDocumentEntry,
    EdinetDownloadResult,
    EdinetFailureReason,
    EdinetFetchStatus,
    EdinetListResult,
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
from jstock_advisor.interfaces.types import Disclosure
from jstock_advisor.lambda_handlers import disclosure_check_handler as handler_module
from jstock_advisor.providers.disclosure.edinet_yfinance_impl import (
    EdinetYfinanceDisclosureProvider,
)
from jstock_advisor.services import line_notification_service as service_module
from jstock_advisor.services.disclosure_check_service import DisclosureCheckService
from jstock_advisor.services.line_notification_service import LineNotificationService

_CONFIG = load_config()

# 架空の銘柄コード(EDINET の secCode は末尾に 0 を付けた 5 桁)
_STOCK = "0000"
_SEC_CODE = "00000"
_OTHER_STOCK = "0001"

# 検知に一致するキーワード(config/sell_rules.yaml の disclosure_risk_keywords にある語)
_KW_A = "第三者委員会"
_KW_B = "特別調査委員会"

# 実行の時刻(literal)。2026-10-06 は火曜日で、JST では 10/06 の 12:00。
_RUN_1 = dt.datetime(2026, 10, 6, 3, 0, tzinfo=dt.UTC)
# 同じ日の後の実行(15:30 JST)
_RUN_2 = dt.datetime(2026, 10, 6, 6, 30, tzinfo=dt.UTC)
# 翌営業日の実行(10:00 JST)
_RUN_NEXT_DAY = dt.datetime(2026, 10, 7, 1, 0, tzinfo=dt.UTC)
# JST と UTC で暦日が違う時刻。UTC では 10/05、JST では 10/06 の 00:30。
_RUN_JST_BOUNDARY = dt.datetime(2026, 10, 5, 15, 30, tzinfo=dt.UTC)


# --- 代役 ----------------------------------------------------------------------------


def _csv_zip(summary: str) -> bytes:
    """EDINET の CSV 同梱 ZIP の形で、提出理由のテキストブロック 1 行だけを持つ書類を作る。"""
    header = (
        "要素ID\t項目名\tコンテキストID\t相対年度\t連結・個別\t期間・時点\tユニットID\t単位\t値\n"
    )
    row = (
        '"jpcrp-esr_cor:ReasonForFilingTextBlock"\t"提出理由 [テキストブロック]"\t"c"\t"当期"'
        f'\t"連結"\t"時点"\t"-"\t"-"\t"{summary}"\n'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "XBRL_TO_CSV/jpcrp050300-esr-001_E00000-000.csv", (header + row).encode("utf-16")
        )
    return buf.getvalue()


@dataclass(frozen=True)
class _Doc:
    """書類一覧の 1 行(架空)。`file_date` は一覧の日付(ファイル日付)。"""

    doc_id: str
    file_date: dt.date
    submit: str  # "YYYY-MM-DD hh:mm"
    summary: str
    doc_type: str = "180"  # 180 = 臨時報告書、190 = 訂正臨時報告書
    sec_code: str = _SEC_CODE


class _FakeEdinetClient:
    """`EdinetClient` の代役。一覧と ZIP だけを返す(API key は使わない)。"""

    is_configured = True

    def __init__(self, docs: list[_Doc]) -> None:
        self.docs = list(docs)
        self.downloads: list[str] = []

    def list_documents(self, date: dt.date) -> EdinetListResult:
        entries = [
            EdinetDocumentEntry(
                sec_code=d.sec_code,
                doc_id=d.doc_id,
                doc_type_code=d.doc_type,
                submit_date_time=d.submit,
            )
            for d in self.docs
            if d.file_date == date
        ]
        status = (
            EdinetFetchStatus.SUCCESS_WITH_DOCUMENTS if entries else EdinetFetchStatus.SUCCESS_EMPTY
        )
        return EdinetListResult(status, entries)

    def download_document_zip(self, doc_id: str) -> EdinetDownloadResult:
        self.downloads.append(doc_id)
        for d in self.docs:
            if d.doc_id == doc_id:
                return EdinetDownloadResult(
                    EdinetFetchStatus.SUCCESS_WITH_DOCUMENTS, _csv_zip(d.summary)
                )
        return EdinetDownloadResult(
            EdinetFetchStatus.FETCH_FAILED, None, EdinetFailureReason.DOWNLOAD_ERROR
        )


class _FakeLineClient:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def push_message(self, text: str) -> None:
        self.sent.append(text)

    def reply_message(self, reply_token: str, text: str) -> None:
        self.sent.append(text)


class _FakePortfolio:
    """保有銘柄の一覧の代役(`DisclosureCheckService` が呼ぶ `list_holdings()` だけ)。"""

    def __init__(self, holdings: list[tuple[str, str]]) -> None:
        self._holdings = [
            SimpleNamespace(owner=owner, stock_code=code, stock_name=f"銘柄 {code}")
            for owner, code in holdings
        ]

    def list_holdings(self) -> list[Any]:
        return list(self._holdings)


class _FrozenDatetime(dt.datetime):
    """`dt.datetime.now()` だけを固定する(先例 test_market_holiday_gate.py)。"""

    frozen: dt.datetime = _RUN_1

    @classmethod
    def now(cls, tz: Any = None) -> dt.datetime:  # type: ignore[override]
        return cls.frozen if tz is None else cls.frozen.astimezone(tz)


class _FrozenDt:
    datetime = _FrozenDatetime

    def __getattr__(self, name: str) -> Any:
        return getattr(dt, name)


class _LambdaContext:
    function_name = "jstock-advisor-disclosure-check"


@dataclass
class _World:
    """実行をまたいで残るもの(銘柄の cache・送信記録・claim)と、代役。"""

    tmp_path: Path
    edinet: _FakeEdinetClient
    portfolio: _FakePortfolio
    line: _FakeLineClient = field(default_factory=_FakeLineClient)
    runs: int = 0

    @property
    def store(self) -> Path:
        return self.tmp_path / "local_store"

    def provider(self, now: dt.datetime) -> EdinetYfinanceDisclosureProvider:
        # 書類一覧の cache は実行ごとに別の場所にする(一覧の freshness の TTL は
        # このテストの関心ではなく、実行の間に一覧へ書類を足す場合があるため)。
        # 銘柄の cache(EdinetDisclosureCacheRepository)は実行をまたいで残す。
        self.runs += 1
        source = EdinetDocumentSource(
            client=self.edinet,  # type: ignore[arg-type]
            repository=EdinetDailyDocumentListCacheRepository(
                store_dir=self.tmp_path / f"list_cache_{self.runs}"
            ),
        )
        return EdinetYfinanceDisclosureProvider(
            document_source=source,
            cache_repository=EdinetDisclosureCacheRepository(store_dir=self.store),
            now=now,
        )

    def log_repo(self) -> NotificationLogRepository:
        return NotificationLogRepository(store_dir=self.store)

    def disclosure_logs(self, stock: str = _STOCK) -> list[NotificationLog]:
        lookup = self.log_repo().latest_by_stock_and_type(
            stock, NotificationType.IMPORTANT_DISCLOSURE
        )
        assert lookup.undecidable is False
        return list(lookup.records)


def _world(
    tmp_path: Path, docs: list[_Doc], holdings: list[tuple[str, str]] | None = None
) -> _World:
    return _World(
        tmp_path=tmp_path,
        edinet=_FakeEdinetClient(docs),
        portfolio=_FakePortfolio(holdings or [("owner-a", _STOCK)]),
    )


def _wire_common(monkeypatch: pytest.MonkeyPatch, module: Any, world: _World) -> None:
    monkeypatch.setattr(module, "load_config", lambda: _CONFIG)
    monkeypatch.setattr(
        module,
        "DisclosureCheckService",
        lambda **kw: DisclosureCheckService(**kw, portfolio_service=world.portfolio),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(module, "NotificationLogRepository", lambda: world.log_repo())
    monkeypatch.setattr(
        module,
        "NotificationClaimRepository",
        lambda: NotificationClaimRepository(store_dir=world.store),
    )
    monkeypatch.setattr(
        module, "RecommendationRepository", lambda: RecommendationRepository(store_dir=world.store)
    )


def _run_handler(
    monkeypatch: pytest.MonkeyPatch, world: _World, now: dt.datetime
) -> dict[str, Any]:
    """Lambda handler を実物で通す(外部の client と保有の一覧だけ代役)。"""
    monkeypatch.setattr(_FrozenDatetime, "frozen", now)
    monkeypatch.setattr(handler_module, "dt", _FrozenDt())
    _wire_common(monkeypatch, handler_module, world)
    monkeypatch.setattr(
        handler_module,
        "build_real_provider_bundle",
        lambda now_, config: SimpleNamespace(disclosure=world.provider(now_)),
    )
    monkeypatch.setattr(handler_module, "build_line_client_for_run", lambda **kw: world.line)
    return handler_module.handler({}, _LambdaContext())


def _run_cli(monkeypatch: pytest.MonkeyPatch, world: _World, now: dt.datetime) -> None:
    """CLI `analyze disclosure-check --source real --notify` を実物で通す。"""
    monkeypatch.setattr(_FrozenDatetime, "frozen", now)
    monkeypatch.setattr(cli_module, "dt", _FrozenDt())
    _wire_common(monkeypatch, cli_module, world)
    monkeypatch.setattr(
        cli_module,
        "_build_providers",
        lambda source, now_, config: SimpleNamespace(disclosure=world.provider(now_)),
    )
    monkeypatch.setattr(cli_module, "build_line_client_from_env", lambda: world.line)
    cli_module.analyze_disclosure_check(notify=True, source="real")


_D1005 = dt.date(2026, 10, 5)
_D1006 = dt.date(2026, 10, 6)

# 同じ銘柄・同じ提出日(10/05)の別の書類 4 件。
#   S100TST1  11:00 の臨時報告書
#   S100TST2  14:00 の別の臨時報告書
#   S100TST3  16:00 の訂正臨時報告書(S100TST1 の訂正。番号は親と独立)
#   S100TST4  14:00(S100TST2 と同じ分)で、概要も S100TST2 と全く同じ
_SAME_DAY_DOCS = [
    _Doc("S100TST1", _D1005, "2026-10-05 11:00", f"合成の概要その一。{_KW_A}を設置しました。"),
    _Doc("S100TST2", _D1005, "2026-10-05 14:00", f"合成の概要その二。{_KW_B}を設置しました。"),
    _Doc(
        "S100TST3",
        _D1005,
        "2026-10-05 16:00",
        f"合成の概要その一の訂正。{_KW_A}の構成を訂正します。",
        doc_type="190",
    ),
    _Doc("S100TST4", _D1005, "2026-10-05 14:00", f"合成の概要その二。{_KW_B}を設置しました。"),
]


# --- 合格基準 1: 同じ銘柄・同じ日の別の開示が、別の速報として送られる ----------------------------


@pytest.mark.parametrize("runner", ["handler", "cli"])
def test_c1_same_day_distinct_documents_are_each_sent_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: str
) -> None:
    """同じ日の 2 件・訂正・同じ分・同じ概要の 4 書類 → 4 通。cache から読み直す 2 回目は 0 通。

    修正前は、4 件とも識別が `0000|2026-10-05T00:00:00+00:00|臨時報告書` になり、1 通だけだった。
    """
    world = _world(tmp_path, _SAME_DAY_DOCS)
    run = _run_handler if runner == "handler" else _run_cli

    first = run(monkeypatch, world, _RUN_1)
    assert len(world.line.sent) == 4
    if runner == "handler":
        assert first == {"alerts": 4, "notified": 4}
    assert len(world.disclosure_logs()) == 4
    assert len({log.content_hash for log in world.disclosure_logs()}) == 4

    # 2 回目は、銘柄の cache(既知の書類番号)から読み直す。新しい ZIP の取得は無い。
    downloads_after_first = list(world.edinet.downloads)
    second = run(monkeypatch, world, _RUN_2)
    assert len(world.line.sent) == 4
    assert world.edinet.downloads == downloads_after_first
    if runner == "handler":
        assert second == {"alerts": 4, "notified": 0}


def test_c1_message_keeps_disclosure_time_line_and_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Q4: 開示日時の行は変えない(提出日の 09:00 JST)。文面の他の行も変えない。"""
    world = _world(tmp_path, _SAME_DAY_DOCS[:1])
    _run_handler(monkeypatch, world, _RUN_1)

    assert world.line.sent == [
        "\n".join(
            [
                f"【重要開示検知】{_STOCK} 銘柄 {_STOCK}",
                f"検出キーワード: {_KW_A}",
                "開示タイトル: 臨時報告書",
                f"概要: 合成の概要その一。{_KW_A}を設置しました。",
                "対応内容: 開示内容を確認し、投資前提に影響がないか確認してください。",
                "開示日時: 2026-10-05 09:00 JST",
                "※最終的な投資判断は利用者が行ってください。",
            ]
        )
    ]


def test_c1_provider_passes_edinet_document_id(tmp_path: Path) -> None:
    """provider は `edinet:<書類番号>` を `Disclosure.source_document_id` に入れる。"""
    world = _world(tmp_path, _SAME_DAY_DOCS[:2])
    result = world.provider(_RUN_1).get_disclosures(_STOCK, dt.date(2026, 9, 29))

    assert result.is_available
    assert sorted(d.source_document_id or "" for d in result.disclosures) == [
        "edinet:S100TST1",
        "edinet:S100TST2",
    ]
    # 題名・公開日時は従来どおり(識別だけを変える)
    assert {d.title for d in result.disclosures} == {"臨時報告書"}
    assert {d.published_at for d in result.disclosures} == {
        dt.datetime(2026, 10, 5, 0, 0, tzinfo=dt.UTC)
    }


# --- 合格基準 2: 同じ開示は再送されない ------------------------------------------------------


def test_c2_same_document_is_not_resent_across_runs_and_days(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """別の実行・翌営業日・CLI と handler の混在でも、1 書類 1 通。"""
    world = _world(tmp_path, _SAME_DAY_DOCS[:2])

    _run_handler(monkeypatch, world, _RUN_1)
    _run_cli(monkeypatch, world, _RUN_2)
    _run_handler(monkeypatch, world, _RUN_NEXT_DAY)

    assert len(world.line.sent) == 2
    assert len(world.disclosure_logs()) == 2


def test_c2_document_info_correction_row_with_same_id_is_one_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """書類情報修正(別のファイル日付に、同じ書類番号の行が提出日時を変えて出る)でも 1 通。

    EDINET API 仕様書 3-1-6: 書類情報修正は、修正した日のファイル日付に同じ書類番号の行を足す。
    修正対象には提出日時が含まれる。書類自体は同じである。
    """
    original = _Doc("S100TST1", _D1005, "2026-10-05 11:00", f"合成の概要。{_KW_A}を設置しました。")
    corrected_row = _Doc(
        "S100TST1", _D1006, "2026-10-06 09:30", f"合成の概要。{_KW_A}を設置しました。"
    )
    world = _world(tmp_path, [original])
    _run_handler(monkeypatch, world, _RUN_1)
    world.edinet.docs.append(corrected_row)
    second = _run_handler(monkeypatch, world, _RUN_2)
    third = _run_handler(monkeypatch, world, _RUN_NEXT_DAY)

    assert len(world.line.sent) == 1
    # finder は書類番号で重複を除くので、修正の行で検知が 2 件にならない
    assert second == {"alerts": 1, "notified": 0}
    assert third == {"alerts": 1, "notified": 0}
    assert world.edinet.downloads == ["S100TST1"]


def test_c2_reordered_listing_and_cache_rebuild_do_not_resend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """一覧の並びが変わっても、銘柄の cache を作り直しても(書類番号は不変)、再送しない。"""
    world = _world(tmp_path, _SAME_DAY_DOCS)
    _run_handler(monkeypatch, world, _RUN_1)
    assert len(world.line.sent) == 4

    world.edinet.docs.reverse()
    _run_handler(monkeypatch, world, _RUN_2)
    assert len(world.line.sent) == 4

    # 銘柄の cache を消して作り直す(全書類の ZIP を取り直す)
    cache_file = world.store / "edinet_disclosure_cache.json"
    assert cache_file.exists()
    cache_file.unlink()
    downloads_before = len(world.edinet.downloads)
    _run_handler(monkeypatch, world, _RUN_NEXT_DAY)
    assert len(world.edinet.downloads) == downloads_before + 4
    assert len(world.line.sent) == 4


def test_c2_multiple_owners_of_same_stock_get_one_message_per_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """同じ銘柄を 2 人が保有 → 検知は 2 倍だが、送信は 1 書類 1 通(従来と同じ)。"""
    world = _world(tmp_path, _SAME_DAY_DOCS[:2], [("owner-a", _STOCK), ("owner-b", _STOCK)])
    result = _run_handler(monkeypatch, world, _RUN_1)

    assert result == {"alerts": 4, "notified": 2}
    assert len(world.line.sent) == 2


def test_c2_other_stock_with_same_document_id_text_is_not_suppressed(tmp_path: Path) -> None:
    """識別に銘柄が入るため、別の銘柄の記録とは混ざらない(service を直接呼ぶ)。"""
    world = _world(tmp_path, [])
    service = _service(world)
    published = dt.datetime(2026, 10, 5, tzinfo=dt.UTC)
    assert _notify(service, _STOCK, "edinet:S100TST1", published, _RUN_1) is True
    assert _notify(service, _OTHER_STOCK, "edinet:S100TST1", published, _RUN_1) is True
    assert len(world.line.sent) == 2


def _service_failing_first_log_save(world: _World) -> LineNotificationService:
    """1 回目の記録の保存だけが失敗する service(push は成功し、claim は SENT になる)。"""
    service = _service(world)
    real_save = service._log_repo.save
    calls = {"n": 0}

    def _fail_first_save(log: NotificationLog) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("合成の保存失敗")
        real_save(log)

    service._log_repo.save = _fail_first_save  # type: ignore[method-assign]
    published = dt.datetime(2026, 10, 5, tzinfo=dt.UTC)
    with pytest.raises(RuntimeError, match="合成の保存失敗"):
        _notify(service, _STOCK, "edinet:S100TST1", published, _RUN_1)
    assert len(world.line.sent) == 1
    assert world.disclosure_logs() == []
    return service


def test_c2_claim_identity_distinguishes_documents_after_log_save_failure(
    tmp_path: Path,
) -> None:
    """記録の保存だけ失敗した後(claim は SENT、記録は無い)でも、同じ日の別の書類は送る。

    claim の identity に識別(hash)が入るため、別の claim になる。identity から hash を
    外すと、同じ銘柄の claim が 1 つになるため、別の書類が送信済みと見なされて欠ける
    (Issue #22 の後の identity は `v2|disclosure|銘柄|hash` で、prev を含まない)。
    """
    world = _world(tmp_path, [])
    service = _service_failing_first_log_save(world)

    published = dt.datetime(2026, 10, 5, tzinfo=dt.UTC)
    assert _notify(service, _STOCK, "edinet:S100TST2", published, _RUN_1) is True
    assert len(world.line.sent) == 2


def test_c2_same_document_after_log_save_failure_is_repaired_not_resent(
    tmp_path: Path,
) -> None:
    """記録の保存だけ失敗した書類の再実行は、claim の repair で記録だけを直し、再送しない。"""
    world = _world(tmp_path, [])
    service = _service_failing_first_log_save(world)

    published = dt.datetime(2026, 10, 5, tzinfo=dt.UTC)
    assert _notify(service, _STOCK, "edinet:S100TST1", published, _RUN_2) is False
    assert len(world.line.sent) == 1
    assert len(world.disclosure_logs()) == 1


# --- M0: 修正の直後の再送(USER が承認した範囲と件数) ------------------------------------------


def _legacy_hash_for(stock: str, submit_date: dt.date) -> str:
    """修正前のコードが保存した識別(テストの中で式を書く。実装から取らない)。"""
    published = dt.datetime.combine(submit_date, dt.time.min, tzinfo=dt.UTC)
    return hashlib.sha256(f"{stock}|{published.isoformat()}|臨時報告書".encode()).hexdigest()[:16]


def _seed_legacy_log(world: _World, stock: str, submit_date: dt.date, sent_at: dt.datetime) -> None:
    world.log_repo().save(
        NotificationLog(
            notification_id=f"legacy-{stock}-{submit_date.isoformat()}",
            notification_type=NotificationType.IMPORTANT_DISCLOSURE,
            stock_code=stock,
            content_hash=_legacy_hash_for(stock, submit_date),
            sent_at=sent_at,
            related_recommendation_id=None,
        )
    )


def test_m0_first_run_after_fix_resends_once_per_stock_and_submit_date(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M0 の件数の固定。

    修正前のコードは、10/05 の 2 書類のうち 1 通だけを送り、旧い識別で記録していた
    (どちらを送ったかは記録から分からない)。反映後の最初の実行では、
    - 再送 1 通(送信済みだった書類)+ 本来の通知 1 通(抑止されていた書類)= 2 通
    - 以後の実行は 0 通
    旧い記録は消さない(730 日の TTL で消える)。
    """
    world = _world(tmp_path, _SAME_DAY_DOCS[:2])
    _seed_legacy_log(world, _STOCK, _D1005, sent_at=dt.datetime(2026, 10, 5, 3, 30, tzinfo=dt.UTC))

    first = _run_handler(monkeypatch, world, _RUN_1)
    assert first == {"alerts": 2, "notified": 2}

    second = _run_handler(monkeypatch, world, _RUN_2)
    _run_cli(monkeypatch, world, _RUN_NEXT_DAY)
    assert second == {"alerts": 2, "notified": 0}
    assert len(world.line.sent) == 2
    # 旧い記録 1 件 + 新しい記録 2 件
    assert len(world.disclosure_logs()) == 3


def test_m0_resend_is_limited_to_the_detection_window_jst(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """窓の端: JST の評価日(10/06)の 7 日前(9/29)は含み、8 日前(9/28)は含まない。

    実行は UTC では 10/05 だが JST では 10/06 の 00:30。窓を UTC の暦日で決めると 9/28 が入る。
    9/28 の送信済みの書類は、M0 でも再送されない(窓の外の書類は取得されない)。
    """
    d0928 = dt.date(2026, 9, 28)
    d0929 = dt.date(2026, 9, 29)
    docs = [
        _Doc("S100OLD8", d0928, "2026-09-28 15:00", f"合成の古い概要。{_KW_A}を設置しました。"),
        _Doc("S100OLD7", d0929, "2026-09-29 15:00", f"合成の古い概要。{_KW_B}を設置しました。"),
    ]
    world = _world(tmp_path, docs)
    _seed_legacy_log(world, _STOCK, d0928, sent_at=dt.datetime(2026, 9, 28, 6, 30, tzinfo=dt.UTC))
    _seed_legacy_log(world, _STOCK, d0929, sent_at=dt.datetime(2026, 9, 29, 6, 30, tzinfo=dt.UTC))

    first = _run_handler(monkeypatch, world, _RUN_JST_BOUNDARY)
    assert first == {"alerts": 1, "notified": 1}
    assert len(world.line.sent) == 1
    assert "合成の古い概要。特別調査委員会" in world.line.sent[0]

    second = _run_handler(monkeypatch, world, _RUN_1)
    assert second == {"alerts": 1, "notified": 0}
    assert len(world.line.sent) == 1


# --- 合格基準 3: 識別の情報が欠けた場合 --------------------------------------------------------

# 旧い式の literal(sha256("0000|2026-10-05T00:00:00+00:00|臨時報告書") の先頭 16 桁)
_LEGACY_LITERAL = "3fda2d6d6e3821db"
# 新しい式の literal(sha256("v2|0000|edinet:S100TST1") の先頭 16 桁)
_V2_LITERAL = "765e078761720dda"
_PUBLISHED_1005 = dt.datetime(2026, 10, 5, 0, 0, tzinfo=dt.UTC)


def test_c3_identity_with_document_id_is_v2_literal() -> None:
    assert (
        service_module._disclosure_content_hash(
            stock_code=_STOCK,
            published_at=_PUBLISHED_1005,
            disclosure_title="臨時報告書",
            source_document_id="edinet:S100TST1",
        )
        == _V2_LITERAL
    )


@pytest.mark.parametrize("missing", [None, "", "   ", "\t"])
def test_c3_missing_document_id_falls_back_to_legacy_literal_with_warning(
    caplog: pytest.LogCaptureFixture, missing: str | None
) -> None:
    with caplog.at_level(logging.WARNING, logger=service_module.logger.name):
        value = service_module._disclosure_content_hash(
            stock_code=_STOCK,
            published_at=_PUBLISHED_1005,
            disclosure_title="臨時報告書",
            source_document_id=missing,
        )

    assert value == _LEGACY_LITERAL
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "source_document_id missing" in message
    assert f"stock_code={_STOCK}" in message
    assert "臨時報告書" not in message  # 題名は出さない


def test_c3_document_id_present_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=service_module.logger.name):
        service_module._disclosure_content_hash(
            stock_code=_STOCK,
            published_at=_PUBLISHED_1005,
            disclosure_title="臨時報告書",
            source_document_id="edinet:S100TST1",
        )
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


def _service(world: _World) -> LineNotificationService:
    return LineNotificationService(
        line_client=world.line,  # type: ignore[arg-type]
        notification_log_repository=world.log_repo(),
        recommendation_repository=RecommendationRepository(store_dir=world.store),
        config=_CONFIG,
        notification_claim_repository=NotificationClaimRepository(store_dir=world.store),
    )


def _notify(
    service: LineNotificationService,
    stock: str,
    source_document_id: str | None,
    published: dt.datetime,
    now: dt.datetime,
    title: str = "臨時報告書",
) -> bool:
    return service.notify_disclosure_risk(
        stock_code=stock,
        disclosure_title=title,
        disclosure_summary=f"合成の概要。{_KW_A}",
        matched_keywords=[_KW_A],
        published_at=published,
        now=now,
        source_document_id=source_document_id,
        late_ingestion_days=None,
    )


def test_c3_missing_ids_keep_legacy_collision_and_still_send_first(tmp_path: Path) -> None:
    """欠けた開示は止めず(1 通目は送る)、毎回別にもしない(同じ式なら 2 通目は送らない)。

    欠けた開示どうしの衝突は従来どおり残る(限界)。番号のある開示とは衝突しない。
    """
    world = _world(tmp_path, [])
    service = _service(world)

    assert _notify(service, _STOCK, None, _PUBLISHED_1005, _RUN_1) is True
    assert _notify(service, _STOCK, "  ", _PUBLISHED_1005, _RUN_2) is False
    assert _notify(service, _STOCK, "edinet:S100TST1", _PUBLISHED_1005, _RUN_2) is True
    assert sorted(log.content_hash for log in world.disclosure_logs()) == sorted(
        [_LEGACY_LITERAL, _V2_LITERAL]
    )
    assert len(world.line.sent) == 2


def test_c3_mock_disclosure_without_id_keeps_legacy_behavior(tmp_path: Path) -> None:
    """番号を持たない provider(mock 等)の Disclosure は既定で None(従来の識別)。"""
    disclosure = Disclosure(
        stock_code=_STOCK,
        published_at=_PUBLISHED_1005,
        title="臨時報告書",
        source=DataSourceReference(provider="mock", fetched_at=_RUN_1),
    )
    assert disclosure.source_document_id is None


# --- 渡し忘れの検出(型検査と実行時) -----------------------------------------------------------


def test_source_document_id_is_required_keyword_only() -> None:
    parameter = inspect.signature(LineNotificationService.notify_disclosure_risk).parameters[
        "source_document_id"
    ]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_omitting_source_document_id_raises_type_error(tmp_path: Path) -> None:
    service = _service(_world(tmp_path, []))
    with pytest.raises(TypeError, match="source_document_id"):
        service.notify_disclosure_risk(  # type: ignore[call-arg]
            stock_code=_STOCK,
            disclosure_title="臨時報告書",
            disclosure_summary=None,
            matched_keywords=[_KW_A],
            published_at=_PUBLISHED_1005,
            now=_RUN_1,
            late_ingestion_days=None,
        )
