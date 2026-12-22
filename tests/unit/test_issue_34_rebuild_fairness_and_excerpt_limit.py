"""Issue #34: 作り直しに失敗し続ける記録がほかの作り直しを妨げず、上限で欠けた抜粋に警告を出す。

背景(#21 の独立レビューの O4・O5):
- O4: 語彙が変わった記録の作り直しで、取り直すたびに失敗する記録が、毎回の候補の先頭に残る。
  1 銘柄に 10 件以上あると、それより古い記録の作り直しが進まない。
- O5: 1 書類の抜粋が合計 1,400 文字の上限に達すると、後ろの語の抜粋が警告なく欠ける。

固定する契約(設計 = #34 issuecomment-7434528721。MANAGER の承認 = 7434544981。実装前の判断 =
7931373148〔判断 1 = 全ての失敗を数える、判断 2 = 欠けた語の数を出す、確認 3 = 各語の抜粋の
長さの合計で上限を確かめる〕):

1. 失敗し続ける記録が 10 件以上あっても、2 回目の実行で、ほかの記録が作り直される。
2. 失敗の回数は失敗ごとに 1 増え、作り直しに成功すると保存から消える(0)。失敗の無い記録の
   保存の JSON は、今までと同じ形。
3. 1 回の実行の取り直しは 10 件のまま。
4. 抜粋が上限で欠けたとき、WARNING を 1 回出す(識別子と件数だけ。語・本文を含まない)。
   欠けないときは出さない。
5. 今の語彙の、各語の抜粋の長さの合計が 1,400 文字以下である。
6. #20 の「初めて取り込んだ日」は、作り直しの成否で変わらない。
7. #34 を戻したコードが新しい項目を読めず、cache を失って走査し直しても、同じ書類の速報を
   送り直さない(MANAGER の diff レビューの条件 D1)。

値は全て架空(書類番号・本文・語)。銘柄コードはテストの既定値。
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
from jstock_advisor.infrastructure.edinet.disclosure_finder import (
    _EXCERPTS_TOTAL_LIMIT,
    EdinetDisclosureCache,
    EdinetDisclosureCacheRepository,
    EdinetDisclosureRecord,
    build_beyond_limit_excerpts,
    find_extraordinary_reports,
    risk_vocabulary_hash,
)
from jstock_advisor.infrastructure.edinet.types import (
    EdinetDocumentEntry,
    EdinetDownloadResult,
    EdinetFailureReason,
    EdinetFetchStatus,
    EdinetListResult,
)
from jstock_advisor.services.provider_factory import disclosure_risk_vocabulary
from tests.unit import test_issue_20_late_ingested_disclosures as t20

_STOCK_CODE = "2914"
_SEC_CODE = "29140"
# JST 2026-12-04(金)10:00。
_NOW = dt.datetime(2026, 12, 4, 1, 0, tzinfo=dt.UTC)
_TODAY = dt.date(2026, 12, 4)
_FINDER_LOGGER = "jstock_advisor.infrastructure.edinet.disclosure_finder"
_VOCABULARY = disclosure_risk_vocabulary(load_config())
_CURRENT_HASH = risk_vocabulary_hash(_VOCABULARY)
_FILLER = "役員の経歴を記載します。"  # 架空の前置き(どの語も含まない)
_OVER_LIMIT = "excerpts over limit"
_REBUILD_FAILED = "rebuild failed"

# 架空の語彙 30 語(重ならないように 100 文字ずつ離して置くと、抜粋は 30 × 80 = 2,400 文字)。
_FAKE_WORDS = tuple(f"架空語{i:02d}" for i in range(30))


def _long_text(tail: str, head_length: int = 2100) -> str:
    head = (_FILLER * (head_length // len(_FILLER) + 1))[:head_length]
    return head + tail


def _spaced_words_text(words: tuple[str, ...]) -> str:
    """2000 文字より後に、語を 100 文字ずつ離して置いた全文(架空)。"""
    gap = (_FILLER * 10)[:100]
    return _long_text("".join(gap + word for word in words))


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

    def add(self, doc_id: str, submit_day: dt.date, text: str) -> None:
        self.lists.setdefault(submit_day, []).append(
            EdinetDocumentEntry(
                sec_code=_SEC_CODE,
                doc_id=doc_id,
                doc_type_code="180",
                submit_date_time=f"{submit_day.isoformat()} 15:00",
            )
        )
        self.zips[doc_id] = _zip_with_text(text)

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
    vocabulary: tuple[str, ...] = _VOCABULARY,
) -> None:
    find_extraordinary_reports(
        source,  # type: ignore[arg-type]
        _repo(tmp_path),
        _STOCK_CODE,
        _NOW,
        initial_lookback_days=10,
        risk_vocabulary=vocabulary,
    )


def _record(
    doc_id: str,
    submit_date: dt.date,
    *,
    vocabulary_hash: str | None = "old-hash",
    first_ingested_on: dt.date | None = None,
    rebuild_failure_count: int = 0,
) -> EdinetDisclosureRecord:
    return EdinetDisclosureRecord(
        doc_id=doc_id,
        submit_date=submit_date,
        summary="架空の概要",
        beyond_limit_excerpts=["架空の抜粋"],
        vocabulary_hash=vocabulary_hash,
        first_ingested_on=first_ingested_on,
        rebuild_failure_count=rebuild_failure_count,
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


def _saved_by_id(tmp_path: Path) -> dict[str, EdinetDisclosureRecord]:
    saved = _repo(tmp_path).get(_STOCK_CODE)
    assert saved is not None
    return {r.doc_id: r for r in saved.records}


def _saved_json_records(tmp_path: Path) -> dict[str, dict[str, object]]:
    saved = _repo(tmp_path).get(_STOCK_CODE)
    assert saved is not None
    data = json.loads(saved.model_dump_json())
    return {r["doc_id"]: r for r in data["records"]}


def _messages(caplog: pytest.LogCaptureFixture, fragment: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if fragment in r.getMessage()]


# --- 合格基準 1・3: 失敗し続ける記録があっても、ほかの記録の作り直しが進む ----------


def _failing_newest_and_good_older(tmp_path: Path) -> tuple[_Source, list[str], list[str]]:
    """提出日の新しい 12 件は取り直すたびに失敗し、それより古い 5 件は成功する銘柄。"""
    source = _Source()
    failing = [f"F{i:02d}" for i in range(12)]
    good = [f"G{i:02d}" for i in range(5)]
    records = []
    for i, doc_id in enumerate(failing):
        source.zips[doc_id] = None
        records.append(_record(doc_id, _TODAY - dt.timedelta(days=1 + i)))
    for i, doc_id in enumerate(good):
        source.zips[doc_id] = _zip_with_text("短い架空の本文")
        records.append(_record(doc_id, _TODAY - dt.timedelta(days=13 + i)))
    _seed(tmp_path, records)
    return source, failing, good


def test_records_that_keep_failing_do_not_block_older_records(tmp_path: Path) -> None:
    source, failing, good = _failing_newest_and_good_older(tmp_path)

    _scan(source, tmp_path)
    assert source.download_calls == failing[:10], "1 回目は提出日の新しい 10 件を試す"

    source.download_calls.clear()
    _scan(source, tmp_path)

    assert set(good) <= set(source.download_calls), "2 回目に、古い 5 件を作り直していない"
    by_id = _saved_by_id(tmp_path)
    for doc_id in good:
        assert by_id[doc_id].vocabulary_hash == _CURRENT_HASH
        assert by_id[doc_id].rebuild_failure_count == 0


def test_second_run_order_is_fewest_failures_then_newest(tmp_path: Path) -> None:
    source, failing, good = _failing_newest_and_good_older(tmp_path)
    _scan(source, tmp_path)
    source.download_calls.clear()

    _scan(source, tmp_path)

    # 失敗 0 回の 7 件(まだ試していない F10・F11 と、G00〜G04)を提出日の新しい順に試し、
    # 残りの 3 件は失敗 1 回の記録の新しい順。
    assert source.download_calls == [*failing[10:], *good, *failing[:3]]


def test_each_run_downloads_at_most_10(tmp_path: Path) -> None:
    source, _failing, _good = _failing_newest_and_good_older(tmp_path)

    for _ in range(3):
        source.download_calls.clear()
        _scan(source, tmp_path)
        assert len(source.download_calls) <= 10, "失敗のあとに追加で試している"


# --- 合格基準 2: 失敗の回数の増え方と、保存の形 ----------


def test_failure_count_increases_by_one_per_failure_and_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = _Source()
    source.zips["F00"] = None
    _seed(tmp_path, [_record("F00", _TODAY - dt.timedelta(days=1))])

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        _scan(source, tmp_path)
        assert _saved_by_id(tmp_path)["F00"].rebuild_failure_count == 1
        _scan(source, tmp_path)

    assert _saved_by_id(tmp_path)["F00"].rebuild_failure_count == 2
    assert _saved_json_records(tmp_path)["F00"]["rebuild_failure_count"] == 2
    messages = _messages(caplog, _REBUILD_FAILED)
    assert [m.split("failures=")[1].split(" ")[0] for m in messages] == ["1", "2"]
    assert all("doc_id=F00" in m and f"stock_code={_STOCK_CODE}" in m for m in messages)


def test_extraction_failure_is_counted_like_a_download_failure(tmp_path: Path) -> None:
    """判断 1 = 案 A: ZIP は取れても本文を取り出せない失敗も数える。"""
    source = _Source()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("notes.txt", b"no csv")  # 架空。本文の CSV が無い
    source.zips["F00"] = buf.getvalue()
    _seed(tmp_path, [_record("F00", _TODAY - dt.timedelta(days=1))])

    _scan(source, tmp_path)

    assert _saved_by_id(tmp_path)["F00"].rebuild_failure_count == 1


def test_success_clears_the_count_and_keeps_first_ingested_on(tmp_path: Path) -> None:
    """T-B: 回数 2・初めて取り込んだ日を持つ記録の作り直しが成功する。"""
    source = _Source()
    source.zips["G00"] = _zip_with_text(_long_text("当社は第三者委員会を設置しました。"))
    ingested = _TODAY - dt.timedelta(days=2)
    _seed(
        tmp_path,
        [
            _record(
                "G00",
                _TODAY - dt.timedelta(days=5),
                first_ingested_on=ingested,
                rebuild_failure_count=2,
            )
        ],
    )

    _scan(source, tmp_path)

    record = _saved_by_id(tmp_path)["G00"]
    assert record.rebuild_failure_count == 0
    assert record.vocabulary_hash == _CURRENT_HASH
    assert record.first_ingested_on == ingested, "作り直しで初めて取り込んだ日を落としている"
    assert "rebuild_failure_count" not in _saved_json_records(tmp_path)["G00"]


def test_failure_keeps_the_rest_of_the_record(tmp_path: Path) -> None:
    """T-A: 失敗のときは回数だけが変わる(概要・抜粋・hash・初めて取り込んだ日を保つ)。"""
    source = _Source()
    source.zips["F00"] = None
    before = _record(
        "F00", _TODAY - dt.timedelta(days=3), first_ingested_on=_TODAY - dt.timedelta(days=1)
    )
    _seed(tmp_path, [before])

    _scan(source, tmp_path)

    after = _saved_by_id(tmp_path)["F00"]
    assert after.rebuild_failure_count == 1
    assert after.model_copy(update={"rebuild_failure_count": 0}) == before


def test_record_without_failures_keeps_the_previous_json_shape() -> None:
    """T-C: 回数 0・初めて取り込んだ日なし・抜粋なし・hash なしの記録は 3 項目だけ。"""
    record = EdinetDisclosureRecord(doc_id="D00", submit_date=_TODAY, summary="架空の概要")

    assert set(json.loads(record.model_dump_json())) == {"doc_id", "submit_date", "summary"}


def test_saved_count_is_readable_again() -> None:
    record = _record("F00", _TODAY, rebuild_failure_count=3)

    restored = EdinetDisclosureRecord.model_validate_json(record.model_dump_json())

    assert restored.rebuild_failure_count == 3


# --- 合格基準 4: 上限で欠けた抜粋の WARNING ----------


def test_excerpts_over_limit_warn_once_with_counts_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = _Source()
    source.add("N00", _TODAY, _spaced_words_text(_FAKE_WORDS))

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        _scan(source, tmp_path, vocabulary=_FAKE_WORDS)

    messages = _messages(caplog, _OVER_LIMIT)
    assert messages == [
        f"edinet disclosure excerpts over limit stock_code={_STOCK_CODE} doc_id=N00 "
        "truncated=1 dropped=12 missing_words=12 limit=1400"
    ]
    assert not any(word in messages[0] for word in _FAKE_WORDS), "語を WARNING に出している"
    saved = _saved_by_id(tmp_path)["N00"]
    assert sum(len(e) for e in saved.beyond_limit_excerpts) == 1400


def test_excerpts_over_limit_warn_on_rebuild_too(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = _Source()
    source.zips["R00"] = _zip_with_text(_spaced_words_text(_FAKE_WORDS))
    _seed(tmp_path, [_record("R00", _TODAY - dt.timedelta(days=1))])

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        _scan(source, tmp_path, vocabulary=_FAKE_WORDS)

    assert len(_messages(caplog, _OVER_LIMIT)) == 1
    assert "doc_id=R00" in _messages(caplog, _OVER_LIMIT)[0]


def test_excerpts_within_limit_do_not_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = _Source()
    source.add("N00", _TODAY, _spaced_words_text(_FAKE_WORDS[:17]))  # 17 × 80 = 1,360

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        _scan(source, tmp_path, vocabulary=_FAKE_WORDS[:17])

    assert _messages(caplog, _OVER_LIMIT) == []


def test_word_also_in_summary_is_not_counted_as_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """判断 2: 欠けた語は「概要にも抜粋にも無くなった語」だけを数える。"""
    words = _FAKE_WORDS[:20]
    text = _spaced_words_text(words)
    # 最後の語(抜粋に入らない)を、概要(先頭 2000 文字)の中にも置く。
    text = words[-1] + text[len(words[-1]) :]
    source = _Source()
    source.add("N00", _TODAY, text)

    with caplog.at_level(logging.WARNING, logger=_FINDER_LOGGER):
        _scan(source, tmp_path, vocabulary=words)

    # 20 語: 17 語が入り、18 語目は一部(語は入る)、19・20 語目は入らない。20 語目は概要にある。
    assert _messages(caplog, _OVER_LIMIT) == [
        f"edinet disclosure excerpts over limit stock_code={_STOCK_CODE} doc_id=N00 "
        "truncated=1 dropped=2 missing_words=1 limit=1400"
    ]


def test_public_excerpt_builder_is_unchanged_by_the_count() -> None:
    """外から呼ばれる `build_beyond_limit_excerpts` の形と結果は変えない(#21 のテストのため)。"""
    excerpts = build_beyond_limit_excerpts(_spaced_words_text(_FAKE_WORDS), _FAKE_WORDS)

    assert isinstance(excerpts, list)
    assert sum(len(e) for e in excerpts) == 1400
    assert len(excerpts) == 18


# --- 合格基準 5: 今の語彙は上限に収まる ----------


def test_current_vocabulary_fits_in_the_excerpt_limit() -> None:
    """確認 3: 各語の抜粋の長さ(max(80, 前 30 文字 + 語の長さ))の合計 ≤ 1,400。

    語彙(`config/sell_rules.yaml` の `disclosure_risk_keywords` と `MATERIAL_EVENT_KEYWORDS`)に
    語を足してこのテストが落ちたら、上限(`_EXCERPTS_TOTAL_LIMIT`)を見直す。
    """
    words = list(dict.fromkeys(w for w in _VOCABULARY if w))

    total = sum(max(80, 30 + len(word)) for word in words)

    assert _EXCERPTS_TOTAL_LIMIT == 1400, "上限の値を変えている(設計では変えない)"
    assert total <= _EXCERPTS_TOTAL_LIMIT, f"語彙の抜粋の合計 {total} 文字が上限を超える"


# --- 戻したときの速報の重複(MANAGER の承認 7434544981・diff レビューの条件 D1) ----------
#
# #34 を戻したコードは、新しい項目(rebuild_failure_count)を持つ記録を読めない(extra="forbid")。
# この cache は LENIENT なので、読めない銘柄は「cache が無い」として最初から走査し直す。
# 走査し直して同じ書類を再び取り込んでも、速報は送り直さないこと(重複防止の記録は finder の
# cache とは別)を、finder → provider → service → 通知 → 記録を実物でつないで確かめる。
# 部品は #20 のテストのもの(EDINET の代役・LINE の代役・通知の記録の保存先)を使う。

_LATER_SAME_DAY = t20._OUTAGE_RUN + dt.timedelta(hours=1)  # JST 2026-12-02(水)11:00
_NEXT_DAY = t20._OUTAGE_RUN + dt.timedelta(days=1)  # JST 2026-12-03(木)10:00

edinet = t20.edinet  # EDINET API の代役の fixture


def _make_cache_unreadable(tmp_path: Path) -> None:
    """記録に、今の型が知らない項目を足す(戻したコードが新しい項目を読めないのと同じ形)。"""
    store_file = tmp_path / "cache" / "edinet_disclosure_cache.json"
    caches = json.loads(store_file.read_text(encoding="utf-8"))
    for cache in caches:
        for record in cache["records"]:
            record["unknown_field"] = 1
    store_file.write_text(json.dumps(caches), encoding="utf-8")


def test_rescan_after_unreadable_cache_does_not_resend_the_alert(
    tmp_path: Path, edinet: t20._Edinet
) -> None:
    edinet.add(t20._DOC)  # 提出 2026-12-01(火)。キーワードを含む(架空)
    edinet.documents[t20._DOC] = t20._GOOD
    line = t20._FakeLineClient()

    assert t20._run(tmp_path, line, t20._OUTAGE_RUN) == (1, 1)
    assert len(line.sent) == 1

    _make_cache_unreadable(tmp_path)
    assert t20._repo(tmp_path).get(t20._STOCK) is None, "cache を読めない状態になっていない"

    # 走査し直して同じ書類を再び取り込み、速報の対象になるが、送らない。
    assert t20._run(tmp_path, line, _LATER_SAME_DAY) == (1, 0)
    assert [r.doc_id for r in t20._records(tmp_path)] == [t20._DOC], "走査し直していない"
    assert t20._run(tmp_path, line, _NEXT_DAY) == (1, 0)
    assert len(line.sent) == 1, "cache を失った後の走査で、同じ速報を送り直している"
