"""Issue #21: 重要開示のキーワードを、2000 文字で切る前の全文から検知する。

背景: 臨時報告書の概要は先頭 2000 文字で切って保存し、速報・判定はその概要からキーワードを
探していた。そのため、2000 文字より後にだけある語(例: 第三者委員会)を見落としていた。

固定する契約(設計 = #21 issuecomment-7351379165〔案 C〕。MANAGER の確認 = 7351420299。
USER 決定 = 7400870595):

1. 2000 文字より後にだけある語が、速報の検知・確認語の検知で見つかる(抜粋を概要の後ろに足す)。
2. 速報の本文の「概要」の行(先頭 300 文字)は変わらない(抜粋は 2000 文字より後に足す)。
3. 抜粋は語ごとに 1 か所・1 か所 80 文字・合計 1,400 文字まで。
4. 以前の形の記録を読め、語彙を渡さない呼出しの保存は以前の形のまま。
5. 提出日が 90 日より前の記録は消す(30 日以内の結果は変わらない)。
6. cache が 300KB を超えたら、古い記録の抜粋から外して WARNING を出し、保存する。
7. 語彙が変わったら、提出日が 30 日以内の記録だけを作り直す(1 回 10 件まで)。作り直しの
   失敗は、その日を未完了にしない。

値は全て架空(書類番号・本文)。銘柄コードはテストの既定値。
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import zipfile
from pathlib import Path

import pytest

from jstock_advisor.config.loader import load_config
from jstock_advisor.domain.screening.rules import (
    MATERIAL_EVENT_KEYWORDS,
    detect_disclosure_risk_keywords,
    detect_material_event_keywords,
)
from jstock_advisor.infrastructure.edinet.disclosure_finder import (
    EdinetDisclosureCache,
    EdinetDisclosureCacheRepository,
    EdinetDisclosureRecord,
    build_beyond_limit_excerpts,
    find_extraordinary_reports,
    risk_vocabulary_hash,
    summary_with_beyond_limit_excerpts,
)
from jstock_advisor.infrastructure.edinet.types import (
    EdinetDocumentEntry,
    EdinetDownloadResult,
    EdinetFailureReason,
    EdinetFetchStatus,
    EdinetListResult,
)
from jstock_advisor.providers.disclosure.edinet_yfinance_impl import (
    EdinetYfinanceDisclosureProvider,
)
from jstock_advisor.services.provider_factory import disclosure_risk_vocabulary

_STOCK_CODE = "2914"
_SEC_CODE = "29140"
# JST 2026-12-04(金)10:00。
_NOW = dt.datetime(2026, 12, 4, 1, 0, tzinfo=dt.UTC)
_TODAY = dt.date(2026, 12, 4)
_FINDER_LOGGER = "jstock_advisor.infrastructure.edinet.disclosure_finder"
_CONFIG = load_config()
_VOCABULARY = disclosure_risk_vocabulary(_CONFIG)
_FILLER = "役員の経歴を記載します。"  # 架空の前置き(キーワードを含まない)


def _long_text(tail: str, head_length: int = 2100) -> str:
    """先頭 head_length 文字は前置き、その後に tail を置いた全文(架空)。"""
    head = (_FILLER * (head_length // len(_FILLER) + 1))[:head_length]
    return head + tail


def _zip_with_text(text: str) -> bytes:
    header = (
        "要素ID\t項目名\tコンテキストID\t相対年度\t連結・個別\t期間・時点\tユニットID\t単位\t値\n"
    )
    row = (
        '"jpcrp-esr_cor:ReasonForFilingTextBlock"\t"提出理由 [テキストブロック]"\t'
        f'"c"\t"当期"\t"連結"\t"時点"\t"-"\t"-"\t"{text}"\n'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "XBRL_TO_CSV/jpcrp050300-esr-001_E00000-000.csv", (header + row).encode("utf-16")
        )
    return buf.getvalue()


class _Source:
    """EdinetDocumentSource の代役(書類一覧は日付ごと、ZIP は書類番号ごと)。"""

    is_configured = True
    refresh_window_days = 7

    def __init__(self) -> None:
        self.lists: dict[dt.date, list[EdinetDocumentEntry]] = {}
        self.zips: dict[str, bytes | None] = {}
        self.download_calls: list[str] = []

    def add(self, doc_id: str, submit_day: dt.date, text: str | None) -> None:
        self.lists.setdefault(submit_day, []).append(
            EdinetDocumentEntry(
                sec_code=_SEC_CODE,
                doc_id=doc_id,
                doc_type_code="180",
                submit_date_time=f"{submit_day.isoformat()} 15:00",
            )
        )
        self.zips[doc_id] = _zip_with_text(text) if text is not None else None

    def list_documents(self, scan_date: dt.date, now: dt.datetime) -> EdinetListResult:
        del now
        entries = self.lists.get(scan_date, [])
        status = (
            EdinetFetchStatus.SUCCESS_WITH_DOCUMENTS if entries else EdinetFetchStatus.SUCCESS_EMPTY
        )
        return EdinetListResult(status, list(entries))

    def download_document_zip(self, doc_id: str) -> EdinetDownloadResult:
        self.download_calls.append(doc_id)
        payload = self.zips.get(doc_id)
        if payload is None:
            return EdinetDownloadResult(
                EdinetFetchStatus.FETCH_FAILED, None, EdinetFailureReason.DOWNLOAD_ERROR
            )
        return EdinetDownloadResult(EdinetFetchStatus.SUCCESS_WITH_DOCUMENTS, payload)


def _repo(tmp_path: Path) -> EdinetDisclosureCacheRepository:
    return EdinetDisclosureCacheRepository(store_dir=tmp_path)


def _scan(
    source: _Source,
    tmp_path: Path,
    now: dt.datetime = _NOW,
    vocabulary: tuple[str, ...] | None = _VOCABULARY,
):
    return find_extraordinary_reports(
        source,  # type: ignore[arg-type]
        _repo(tmp_path),
        _STOCK_CODE,
        now,
        initial_lookback_days=10,
        risk_vocabulary=vocabulary,
    )


def _record(
    doc_id: str,
    submit_date: dt.date,
    vocabulary_hash: str | None = None,
    excerpts: list[str] | None = None,
) -> EdinetDisclosureRecord:
    return EdinetDisclosureRecord(
        doc_id=doc_id,
        submit_date=submit_date,
        summary="架空の概要",
        beyond_limit_excerpts=excerpts or [],
        vocabulary_hash=vocabulary_hash,
    )


def _seed(tmp_path: Path, records: list[EdinetDisclosureRecord]) -> None:
    _repo(tmp_path).save(
        EdinetDisclosureCache(
            stock_code=_STOCK_CODE,
            records=records,
            oldest_scanned_date="2026-08-01",
            newest_scanned_date=_TODAY.isoformat(),
            updated_at=_NOW,
        )
    )


# --- 合格基準 1: 2000 文字より後の語が見つかる ----------


def test_keyword_only_beyond_2000_chars_is_detected_through_provider(tmp_path: Path) -> None:
    """finder → provider → 速報の検知で、2000 文字より後にだけある語が見つかる。"""
    source = _Source()
    source.add("S100FAKA", dt.date(2026, 12, 2), _long_text("当社は第三者委員会を設置しました。"))
    provider = EdinetYfinanceDisclosureProvider(
        document_source=source,  # type: ignore[arg-type]
        cache_repository=_repo(tmp_path),
        now=_NOW,
        risk_vocabulary=_VOCABULARY,
    )

    result = provider.get_disclosures(_STOCK_CODE, _TODAY - dt.timedelta(days=7))

    assert result.disclosures, "取得できていない"
    disclosure = result.disclosures[0]
    assert "第三者委員会" not in disclosure.summary[:2000], "前提: 先頭 2000 文字に語が無い"
    assert detect_disclosure_risk_keywords([disclosure], _CONFIG.sell.disclosure_risk_keywords) == [
        "第三者委員会"
    ]


def test_material_event_keyword_beyond_2000_chars_is_detected(tmp_path: Path) -> None:
    """確認語(判定が使う)も 2000 文字より後から見つかる。"""
    source = _Source()
    source.add(
        "S100FAKB", dt.date(2026, 12, 2), _long_text("調査の結果、不正の事実を確認しました。")
    )
    provider = EdinetYfinanceDisclosureProvider(
        document_source=source,  # type: ignore[arg-type]
        cache_repository=_repo(tmp_path),
        now=_NOW,
        risk_vocabulary=_VOCABULARY,
    )

    disclosures = provider.get_disclosures(_STOCK_CODE, _TODAY - dt.timedelta(days=30)).disclosures

    assert "不正の事実" in MATERIAL_EVENT_KEYWORDS
    assert detect_material_event_keywords(disclosures) == ["不正の事実"]


def test_without_vocabulary_behaves_as_before(tmp_path: Path) -> None:
    """語彙を渡さなければ、抜粋は作らず、保存の形も以前のまま。"""
    source = _Source()
    source.add("S100FAKC", dt.date(2026, 12, 2), _long_text("当社は第三者委員会を設置しました。"))

    _scan(source, tmp_path, vocabulary=None)

    saved = _repo(tmp_path).get(_STOCK_CODE)
    assert saved is not None
    record = saved.records[0]
    assert record.beyond_limit_excerpts == [] and record.vocabulary_hash is None
    assert set(json.loads(record.model_dump_json())) == {"doc_id", "submit_date", "summary"}


# --- 合格基準 2: 速報の「概要」の行は変わらない -------------------------------------------------


def test_summary_head_is_unchanged_and_excerpt_follows_2000_chars(tmp_path: Path) -> None:
    source = _Source()
    source.add("S100FAKD", dt.date(2026, 12, 2), _long_text("当社は第三者委員会を設置しました。"))
    _scan(source, tmp_path)
    record = _repo(tmp_path).get(_STOCK_CODE).records[0]  # type: ignore[union-attr]

    combined = summary_with_beyond_limit_excerpts(record)

    assert len(record.summary) == 2000
    assert combined[:300] == record.summary[:300], "速報の「概要」の行(先頭 300 文字)が変わる"
    assert combined.startswith(record.summary)
    assert "第三者委員会" in combined[2000:]


# --- 合格基準 3: 抜粋の大きさ ----------


def test_excerpts_are_one_per_word_80_chars_and_capped() -> None:
    """語彙の全語が 2000 文字より後に 2 回ずつ現れても、語ごとに 1 か所・合計 1,400 文字まで。"""
    spacer = "あ" * 120
    tail = "".join(f"{spacer}{word}{spacer}{word}" for word in _VOCABULARY)
    text = _long_text(tail)

    excerpts = build_beyond_limit_excerpts(text, _VOCABULARY)

    assert sum(len(e) for e in excerpts) <= 1400
    assert all(len(e) <= 80 for e in excerpts)
    joined = "".join(excerpts)
    found = [word for word in _VOCABULARY if word in joined]
    for word in found:
        assert joined.count(word) == 1, f"{word} の抜粋が 2 か所以上ある"


def test_excerpts_total_is_capped_at_1400_chars() -> None:
    """合計の上限。今の語彙(17 語 × 80 文字 = 1,360)では届かないため、30 語の架空の語彙で
    確かめる(語彙が増えても 1 書類の抜粋が 1,400 文字を超えない)。"""
    vocabulary = tuple(f"架空語{i:02d}" for i in range(30))
    spacer = "い" * 120
    text = _long_text("".join(f"{spacer}{word}" for word in vocabulary))

    excerpts = build_beyond_limit_excerpts(text, vocabulary)

    assert sum(len(e) for e in excerpts) == 1400


def test_excerpts_empty_when_text_fits_in_summary() -> None:
    assert build_beyond_limit_excerpts("第三者委員会" + "あ" * 100, _VOCABULARY) == []


# --- 合格基準 4: 以前の形の記録を読める ----------


def test_previous_record_shape_is_readable() -> None:
    previous = json.dumps({"doc_id": "S100FAKE", "submit_date": "2026-12-01", "summary": "架空"})

    record = EdinetDisclosureRecord.model_validate_json(previous)

    assert record.beyond_limit_excerpts == [] and record.vocabulary_hash is None
    assert summary_with_beyond_limit_excerpts(record) == "架空"
    assert json.loads(record.model_dump_json()) == json.loads(previous)


# --- 合格基準 5: 90 日より前の記録を消す ----------


def test_records_older_than_90_days_are_pruned(tmp_path: Path) -> None:
    current = risk_vocabulary_hash(_VOCABULARY)
    _seed(
        tmp_path,
        [
            _record("D-30", _TODAY - dt.timedelta(days=30), current),
            _record("D-90", _TODAY - dt.timedelta(days=90), current),
            _record("D-91", _TODAY - dt.timedelta(days=91), current),
        ],
    )

    _scan(_Source(), tmp_path)

    saved = _repo(tmp_path).get(_STOCK_CODE)
    assert saved is not None
    assert [r.doc_id for r in saved.records] == ["D-30", "D-90"]


# --- 合格基準 6: 大きさの安全の上限 ----------


def test_cache_over_size_guard_drops_oldest_excerpts_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    current = risk_vocabulary_hash(_VOCABULARY)
    big = ["語" * 1400]  # 1 記録あたり約 4.2KB(UTF-8)の抜粋
    records = [
        _record(f"D{i:03d}", _TODAY - dt.timedelta(days=89 - (i % 80)), current, big)
        for i in range(80)
    ]
    _seed(tmp_path, records)

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        _scan(_Source(), tmp_path)

    saved = _repo(tmp_path).get(_STOCK_CODE)
    assert saved is not None
    assert len(saved.model_dump_json().encode("utf-8")) <= 300_000
    assert any("over size guard" in r.getMessage() for r in caplog.records)
    newest = max(saved.records, key=lambda r: r.submit_date)
    assert newest.beyond_limit_excerpts == big, "新しい記録の抜粋まで外している"


# --- 合格基準 7: 語彙の変更で 30 日以内だけ作り直す ----------


def test_vocabulary_change_rebuilds_only_records_within_30_days(tmp_path: Path) -> None:
    source = _Source()
    text = _long_text("当社は第三者委員会を設置しました。")
    for doc_id in ("D-30", "D-31"):
        source.zips[doc_id] = _zip_with_text(text)
    _seed(
        tmp_path,
        [
            _record("D-30", _TODAY - dt.timedelta(days=30), "old-hash"),
            _record("D-31", _TODAY - dt.timedelta(days=31), "old-hash"),
        ],
    )

    result = _scan(source, tmp_path)

    assert source.download_calls == ["D-30"], "30 日より前の記録を作り直している"
    saved = _repo(tmp_path).get(_STOCK_CODE)
    assert saved is not None
    by_id = {r.doc_id: r for r in saved.records}
    assert by_id["D-30"].vocabulary_hash == risk_vocabulary_hash(_VOCABULARY)
    assert any("第三者委員会" in e for e in by_id["D-30"].beyond_limit_excerpts)
    assert by_id["D-31"].vocabulary_hash == "old-hash"
    assert result.complete is True


def test_rebuild_failure_keeps_record_and_does_not_make_day_incomplete(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = _Source()
    source.zips["D-01"] = None  # 取り直しに失敗する
    _seed(tmp_path, [_record("D-01", _TODAY - dt.timedelta(days=1), None)])

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        result = _scan(source, tmp_path)

    assert result.complete is True, "作り直しの失敗で日を未完了にしている"
    saved = _repo(tmp_path).get(_STOCK_CODE)
    assert saved is not None
    assert [(r.doc_id, r.vocabulary_hash) for r in saved.records] == [("D-01", None)]
    assert any("rebuild failed" in r.getMessage() for r in caplog.records)


def test_rebuild_is_limited_to_10_per_run(tmp_path: Path) -> None:
    source = _Source()
    records = []
    for i in range(12):
        doc_id = f"D{i:02d}"
        source.zips[doc_id] = _zip_with_text("短い架空の本文")
        records.append(_record(doc_id, _TODAY - dt.timedelta(days=i), None))
    _seed(tmp_path, records)

    _scan(source, tmp_path)
    first = len(source.download_calls)
    _scan(source, tmp_path, _NOW + dt.timedelta(hours=1))

    assert first == 10
    assert len(source.download_calls) == 12, "残りが次の実行で作り直されていない"


# --- 独立レビューの O1 (a)〜(d) ----------


def test_real_bundle_passes_risk_vocabulary_to_disclosure_provider() -> None:
    """(a) 本番の構築(provider_factory)が、語彙を provider に渡す。

    渡さないと、本番では抜粋が作られず、この修正が全く効かない。
    """
    from jstock_advisor.services.provider_factory import build_real_provider_bundle

    bundle = build_real_provider_bundle(_NOW, _CONFIG)

    provider = bundle.disclosure
    assert isinstance(provider, EdinetYfinanceDisclosureProvider)
    vocabulary = provider._risk_vocabulary  # noqa: SLF001
    assert vocabulary == disclosure_risk_vocabulary(_CONFIG)
    assert vocabulary is not None
    assert "第三者委員会" in vocabulary and "不正の事実" in vocabulary


def test_word_straddling_the_2000_char_boundary_is_found() -> None:
    """(b) 2000 文字の境目をまたぐ語(概要の中で切れて見つからない語)も抜粋に入る。"""
    word = "第三者委員会"
    text = _long_text(word + "を設置しました。", head_length=2000 - 3)
    assert text[:2000].endswith(word[:3]), "前提: 語の前半だけが概要に入る"
    assert word not in text[:2000]

    excerpts = build_beyond_limit_excerpts(text, _VOCABULARY)

    assert any(word in e for e in excerpts)


def test_vocabulary_change_changes_hash_and_rebuilds(tmp_path: Path) -> None:
    """(c) 語彙を変えると hash が変わり、30 日以内の記録を作り直す(USER 決定 2)。"""
    old_vocabulary = tuple(w for w in _VOCABULARY if w != "上場廃止基準")
    assert risk_vocabulary_hash(old_vocabulary) != risk_vocabulary_hash(_VOCABULARY)
    assert risk_vocabulary_hash(tuple(reversed(_VOCABULARY))) == risk_vocabulary_hash(
        _VOCABULARY
    ), "hash が語の並びで変わる"
    source = _Source()
    source.add("S100FAKF", dt.date(2026, 12, 2), _long_text("上場廃止基準に抵触しました。"))
    _scan(source, tmp_path, vocabulary=old_vocabulary)
    before = _repo(tmp_path).get(_STOCK_CODE).records[0]  # type: ignore[union-attr]
    assert before.beyond_limit_excerpts == [], "前提: 古い語彙には語が無い"

    _scan(source, tmp_path, _NOW + dt.timedelta(hours=1), vocabulary=_VOCABULARY)

    after = _repo(tmp_path).get(_STOCK_CODE).records[0]  # type: ignore[union-attr]
    assert source.download_calls == ["S100FAKF", "S100FAKF"], "作り直しで取り直していない"
    assert after.vocabulary_hash == risk_vocabulary_hash(_VOCABULARY)
    assert any("上場廃止基準" in e for e in after.beyond_limit_excerpts)


def test_new_record_gets_hash_and_is_not_downloaded_again(tmp_path: Path) -> None:
    """(d) 新しい記録に今の語彙の hash を付け、次の実行で取り直さない。"""
    source = _Source()
    source.add("S100FAKG", dt.date(2026, 12, 2), _long_text("当社は第三者委員会を設置しました。"))

    _scan(source, tmp_path)
    record = _repo(tmp_path).get(_STOCK_CODE).records[0]  # type: ignore[union-attr]
    _scan(source, tmp_path, _NOW + dt.timedelta(hours=1))

    assert record.vocabulary_hash == risk_vocabulary_hash(_VOCABULARY)
    assert source.download_calls == ["S100FAKG"], "hash のある記録を次の実行で取り直している"
