"""EDINET臨時報告書(適時開示相当)の検索+ローカルキャッシュ。

document_finder.py(有価証券報告書・半期報告書向け)とは異なり、臨時報告書は
不定期に複数回提出されうるため「最新1件」ではなく「見つかった全件」を保持する。
書類本文のダウンロード・テキスト抽出は一度行えば再利用できるよう、抽出結果も
キャッシュに含める(実測検証: 臨時報告書のCSVには"提出理由"テキストブロックが
必ず含まれ、平易な日本語でなぜ提出されたかが記載されている)。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, SerializerFunctionWrapHandler, model_serializer

from jstock_advisor.domain.jst import JST, evaluation_date_jst
from jstock_advisor.infrastructure.collection_store import CollectionStore, build_collection_store
from jstock_advisor.infrastructure.edinet.csv_parser import read_main_document_rows
from jstock_advisor.infrastructure.edinet.document_list_cache import EdinetDocumentSource
from jstock_advisor.infrastructure.edinet.scan_window import (
    advance_newest_scanned,
    business_days_between,
    compute_scan_start,
)
from jstock_advisor.infrastructure.edinet.types import (
    EdinetDocumentEntry,
    EdinetDocumentErrorClass,
    EdinetFailureReason,
)
from jstock_advisor.infrastructure.record_failure_policy import (
    ItemIdDisclosure,
    RecordFailurePolicy,
)

logger = logging.getLogger(__name__)

_EXTRAORDINARY_REPORT_DOC_TYPE_CODES = {"180", "190"}  # 臨時報告書・訂正臨時報告書
_DEFAULT_INITIAL_LOOKBACK_DAYS = 60
_MAX_SUMMARY_LENGTH = 2000  # 保存・通知メッセージが肥大化しないよう上限を設ける

# Issue #19(USER 決定 2026-12-03): 書類に固有の失敗(保留)を「取得できない」に確定する上限。
# 最初の失敗から 24 時間以上たち、かつ 2 回以上失敗したとき。config にしない(設定の一覧
# 〔#11〕と設定の読み込みに触れないため)。
_PENDING_CONFIRM_AFTER = dt.timedelta(hours=24)
# Issue #19: 確定した記録を残す日数(初回の遡り日数と同じ)。
_UNRETRIEVABLE_RETENTION = dt.timedelta(days=_DEFAULT_INITIAL_LOOKBACK_DAYS)
# Issue #32(独立レビューの O3): 保留の記録を、最後の失敗から残す日数。提出日ではなく最後の
# 失敗で数える(長い障害の間は、提出日の古い保留も走査の範囲で取り直し続けるため)。
_PENDING_RETENTION = dt.timedelta(days=_DEFAULT_INITIAL_LOOKBACK_DAYS)
_REASON_NO_TARGET_TEXT = "NO_TARGET_TEXT"
# ZIP の中身で決まる理由のうち、取り直しても変わらないもの(すぐ確定する)。
_CONTENT_REASONS_UNRETRIEVABLE = frozenset(
    {"NO_MAIN_CSV", "CSV_UNREADABLE", _REASON_NO_TARGET_TEXT}
)

# Issue #21: 2000 文字より後の「検知の語を含む部分の抜粋」(設計 1 節の案 C)。
_EXCERPT_LENGTH = 80  # 1 語の抜粋の長さ(語の前 30 文字 + 語 + 残り)
_EXCERPT_CHARS_BEFORE_WORD = 30
_EXCERPTS_TOTAL_LIMIT = 1400  # 1 書類の抜粋の合計の上限(17 語 × 80 文字を超えない)
_EXCERPT_JOINER = "…"
_SUMMARY_EXCERPT_SEPARATOR = " … "
# Issue #21: 語彙を変えたとき、作り直す記録の提出日の範囲(読む側の最も長い期間)と、
# 1 回の実行で作り直す数の上限(残りは次の実行で行う)。
_REBUILD_LOOKBACK = dt.timedelta(days=30)
_REBUILD_LIMIT_PER_RUN = 10
# Issue #21(MANAGER の確認): 提出日が 90 日より前の記録は保存の時に消す。読む側は
# 30 日より前を読まず、初回の遡りは 60 日のため、結果は変わらない。
_RECORD_RETENTION = dt.timedelta(days=90)
# Issue #20: 提出日がこの日数より前の書類を差分の走査で足したとき、取り込みが遅れたことを
# WARNING で残す(速報の検知の窓〔disclosure_check_service の 7 日〕と同じ)。
_LATE_INGESTION_AFTER = dt.timedelta(days=7)
# Issue #21: 1 銘柄の cache の大きさの安全の上限(DynamoDB の 1 項目 400KB より小さく)。
_CACHE_SIZE_GUARD_BYTES = 300_000


class EdinetDisclosureRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_id: str
    submit_date: dt.date
    summary: str
    # Issue #21: 概要(先頭 2000 文字)より後で、検知の語を含む部分の抜粋(語ごとに 1 か所)。
    beyond_limit_excerpts: list[str] = []
    # Issue #21: 抜粋を作った時点の語彙の hash。今の語彙と違えば、提出日が 30 日以内なら
    # 作り直す。None は「語彙で調べていない」(以前の記録)。
    vocabulary_hash: str | None = None
    # Issue #20: 遅れて取り込んだ書類の、取り込んだ日(JST の暦日)。走査済みの範囲がある
    # cache への差分の走査で、前回の走査の時点で既に提出されていたのに取り込めなかった書類
    # にだけ入れる(独立レビューの O1)。None は「遅れの判断をしない」(普通に新しく届いた
    # 書類・初めての銘柄の走査・走査されなかった期間の書類・cache を読めずに遡った走査・以前の
    # 記録)。一度入れた値は変えない(作り直しでも引き継ぐ)。
    first_ingested_on: dt.date | None = None
    # Issue #34: 語彙の作り直しに続けて失敗した回数(取得・取り出しのどちらの失敗も数える)。
    # 作り直しの候補を、この回数の少ない順に並べる(失敗し続ける記録が、ほかの記録の作り直しを
    # 妨げないように)。作り直しに成功すると記録を新しく作るので 0 に戻る。
    rebuild_failure_count: int = 0

    @model_serializer(mode="wrap")
    def _omit_empty_issue_21_fields(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        """Issue #21: 抜粋が空・hash が None のときは、保存の JSON にキーを出さない。

        Issue #20: `first_ingested_on` が None のときも同じく出さない。

        Issue #34: `rebuild_failure_count` が 0 のときも同じく出さない。

        語彙を渡さない呼出し(以前と同じ動作)の記録は、以前のコードと同じ形のまま保存する
        (以前のコードは `extra="forbid"` のため、これらのキーを持つ記録を読めない)。
        """
        data: dict[str, Any] = handler(self)
        if not self.beyond_limit_excerpts:
            data.pop("beyond_limit_excerpts", None)
        if self.vocabulary_hash is None:
            data.pop("vocabulary_hash", None)
        if self.first_ingested_on is None:
            data.pop("first_ingested_on", None)
        if self.rebuild_failure_count == 0:
            data.pop("rebuild_failure_count", None)
        return data


class EdinetDocumentFailureState(StrEnum):
    """Issue #19: 取得できない書類の状態。PENDING = 保留(上限まで待つ)、UNRETRIEVABLE = 確定。"""

    PENDING = "PENDING"
    UNRETRIEVABLE = "UNRETRIEVABLE"


class EdinetDocumentFailure(BaseModel):
    """Issue #19: 取り込めなかった臨時報告書の記録(速報・判定が読む `records` には入れない)。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str
    doc_type_code: str
    submit_date: dt.date
    reason: str
    state: EdinetDocumentFailureState
    first_failed_at: dt.datetime
    last_failed_at: dt.datetime
    decided_at: dt.datetime | None = None


class EdinetDisclosureCache(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stock_code: str
    records: list[EdinetDisclosureRecord] = []
    oldest_scanned_date: str
    newest_scanned_date: str
    updated_at: dt.datetime
    # Issue #19: 取り込めなかった書類(保留・確定)。既定は空。
    document_failures: list[EdinetDocumentFailure] = []

    @model_serializer(mode="wrap")
    def _omit_empty_document_failures(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        """Issue #19: 空のときは保存の JSON に `document_failures` のキーを出さない。

        失敗の無い銘柄の保存結果を、以前のコードと 1 バイトも変えないため(以前のコードは
        `extra="forbid"` のため、このキーを持つ項目を読めない。戻し方は #19 の設計 3 節)。
        """
        data: dict[str, Any] = handler(self)
        if not self.document_failures:
            data.pop("document_failures", None)
        return data


class EdinetDisclosureCacheRepository:
    def __init__(self, store_dir: Path | None = None) -> None:
        # Issue #63 PR-3a: cacheのdecode失敗は1件skipしても次回取得で置き換わる
        # ため、collection全体を止める理由がない(LENIENT)。
        # item_idはPLAIN。主キーは銘柄コードのみで所有者名を含まない
        # (#135 Phase Aが実測した6 collectionと重ならない)。
        self._store: CollectionStore[EdinetDisclosureCache] = build_collection_store(
            EdinetDisclosureCache,
            "edinet_disclosure_cache.json",
            "stock_code",
            store_dir,
            failure_policy=RecordFailurePolicy.LENIENT,
            item_id_disclosure=ItemIdDisclosure.PLAIN,
        )

    def get(self, stock_code: str) -> EdinetDisclosureCache | None:
        return self._store.get(stock_code)

    def save(self, cache: EdinetDisclosureCache) -> None:
        self._store.upsert(cache)


@dataclass(frozen=True)
class ExtraordinaryReportScanResult:
    """走査結果(Issue #53 Phase B2)。

    `complete`は「この実行で対象範囲を最後まで取得できたか」を表す。Falseの場合、
    cacheに過去の走査結果が残っていても**今回は開示状況を確認できていない**ため、
    呼び出し側は「開示なし」として扱ってはならない(provider境界で
    DisclosureQueryResult.UNAVAILABLEへ変換する)。
    """

    cache: EdinetDisclosureCache | None
    complete: bool
    failure_reason: EdinetFailureReason | None = None


def _sec_code5(stock_code: str) -> str:
    """4桁の証券コードをEDINETのsecCode(5桁、末尾チェックデジット0)に変換する。"""
    return f"{stock_code}0"


def _extract_reason_summary(zip_bytes: bytes) -> str | None:
    """本文CSVから、提出理由・報告内容のテキストブロックを結合して返す。

    表紙(会社名・住所等の定型情報)のテキストブロックは除外し、報告書固有の
    内容(なぜ提出したか・何が起きたか)のみを対象とする。
    """
    summary, _reason = _extract_reason_summary_with_reason(zip_bytes)
    return summary


def _extract_reason_summary_with_reason(zip_bytes: bytes) -> tuple[str | None, str | None]:
    """Issue #19: 概要と、取り出せなかった理由を返す。(概要, None) か (None, 理由)。

    理由は csv_parser の `BROKEN_ZIP` / `NO_MAIN_CSV` / `CSV_UNREADABLE` か、
    `NO_TARGET_TEXT`(本文 CSV はあるが、対象のテキストブロックが無い)。
    """
    text, reason = _extract_reason_text_with_reason(zip_bytes)
    if text is None:
        return None, reason
    return text[:_MAX_SUMMARY_LENGTH], None


def _extract_reason_text_with_reason(zip_bytes: bytes) -> tuple[str | None, str | None]:
    """Issue #21: 切る前の全文と、取り出せなかった理由を返す(理由は上と同じ)。"""
    rows, reason = read_main_document_rows(zip_bytes)
    if rows is None:
        return None, reason
    text_blocks = [
        r.value.strip()
        for r in rows
        if r.element_id.startswith("jpcrp-esr_cor:")
        and r.item_name.endswith("[テキストブロック]")
        and "表紙" not in r.item_name
        and r.value.strip()
    ]
    if not text_blocks:
        return None, _REASON_NO_TARGET_TEXT
    return " ".join(text_blocks), None


def risk_vocabulary_hash(vocabulary: Sequence[str]) -> str:
    """Issue #21: 語彙の hash(並びと重複によらない)。記録ごとに持ち、語彙の変更を見つける。"""
    joined = "\n".join(sorted(set(vocabulary)))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def build_beyond_limit_excerpts(full_text: str, vocabulary: Sequence[str]) -> list[str]:
    """Issue #21: 概要(先頭 2000 文字)より後で、語彙の語を含む部分の抜粋を作る。

    - 語ごとに、概要に収まりきらない最初の出現(語の末尾が 2000 文字を超えるもの)を探す。
    - 出現の前 30 文字から 80 文字を取る。重なる・接する抜粋はつなぐ。出現の順に並べる。
    - 合計は 1,400 文字まで(超えた分は切る)。全文が 2000 文字以下なら空。
    """
    return _build_beyond_limit_excerpts_with_shortfall(full_text, vocabulary)[0]


@dataclass(frozen=True)
class _ExcerptShortfall:
    """Issue #34: 抜粋の合計の上限(1,400 文字)で欠けた分の数(語・本文は持たない)。

    - truncated: 一部だけが入った抜粋の数
    - dropped: 全く入らなかった抜粋の数
    - missing_words: 上限で欠けたため、概要にも抜粋にも無くなった語の数
    """

    truncated: int = 0
    dropped: int = 0
    missing_words: int = 0

    @property
    def exceeded(self) -> bool:
        return self.truncated > 0 or self.dropped > 0


def _build_beyond_limit_excerpts_with_shortfall(
    full_text: str, vocabulary: Sequence[str]
) -> tuple[list[str], _ExcerptShortfall]:
    """Issue #34: `build_beyond_limit_excerpts` と同じ抜粋と、上限で欠けた分の数を返す。"""
    if len(full_text) <= _MAX_SUMMARY_LENGTH:
        return [], _ExcerptShortfall()
    spans: list[tuple[int, int]] = []
    words: list[str] = []
    for word in dict.fromkeys(w for w in vocabulary if w):
        position = full_text.find(word, max(_MAX_SUMMARY_LENGTH - len(word) + 1, 0))
        if position < 0:
            continue
        start = max(position - _EXCERPT_CHARS_BEFORE_WORD, 0)
        end = min(max(start + _EXCERPT_LENGTH, position + len(word)), len(full_text))
        spans.append((start, end))
        words.append(word)
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    excerpts: list[str] = []
    truncated = 0
    dropped = 0
    remaining = _EXCERPTS_TOTAL_LIMIT
    for start, end in merged:
        if remaining <= 0:
            dropped += 1
            continue
        piece = full_text[start:end][:remaining]
        if len(piece) < end - start:
            truncated += 1
        excerpts.append(piece)
        remaining -= len(piece)
    if truncated == 0 and dropped == 0:
        return excerpts, _ExcerptShortfall()
    # 読む側は「概要 + 抜粋」から語を探す。どちらにも無くなった語だけを、欠けた語と数える。
    summary = full_text[:_MAX_SUMMARY_LENGTH]
    missing_words = sum(
        1 for word in words if word not in summary and not any(word in piece for piece in excerpts)
    )
    return excerpts, _ExcerptShortfall(truncated, dropped, missing_words)


def summary_with_beyond_limit_excerpts(record: EdinetDisclosureRecord) -> str:
    """Issue #21: 概要の**後ろ**に抜粋を足した文(抜粋が無ければ概要のまま)。

    provider が `Disclosure.summary` にする。読む側は概要の全体から語を探すので、2000 文字
    より後の語も見つかる。速報の本文の「概要」の行は先頭 300 文字だけで、抜粋は出ない。
    """
    if not record.beyond_limit_excerpts:
        return record.summary
    return (
        record.summary
        + _SUMMARY_EXCERPT_SEPARATOR
        + _EXCERPT_JOINER.join(record.beyond_limit_excerpts)
    )


def _as_aware_utc(value: dt.datetime) -> dt.datetime:
    """Issue #20: 時刻を aware にする(naive は UTC とみなす。保存は aware だが念のため)。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


def _new_record(
    doc_id: str,
    submit_date: dt.date,
    full_text: str,
    vocabulary: Sequence[str] | None,
    vocabulary_hash: str | None,
    *,
    first_ingested_on: dt.date | None,
    stock_code: str,
) -> EdinetDisclosureRecord:
    excerpts: list[str] = []
    if vocabulary is not None:
        excerpts, shortfall = _build_beyond_limit_excerpts_with_shortfall(full_text, vocabulary)
        if shortfall.exceeded:
            # Issue #34: 上限で欠けたことを、識別子と件数だけで残す(語・本文は出さない)。
            logger.warning(
                "edinet disclosure excerpts over limit stock_code=%s doc_id=%s "
                "truncated=%d dropped=%d missing_words=%d limit=%d",
                stock_code,
                doc_id,
                shortfall.truncated,
                shortfall.dropped,
                shortfall.missing_words,
                _EXCERPTS_TOTAL_LIMIT,
            )
    return EdinetDisclosureRecord(
        doc_id=doc_id,
        submit_date=submit_date,
        summary=full_text[:_MAX_SUMMARY_LENGTH],
        beyond_limit_excerpts=excerpts,
        vocabulary_hash=vocabulary_hash,
        first_ingested_on=first_ingested_on,
    )


def find_extraordinary_reports(
    source: EdinetDocumentSource,
    cache_repo: EdinetDisclosureCacheRepository,
    stock_code: str,
    now: dt.datetime,
    initial_lookback_days: int = _DEFAULT_INITIAL_LOOKBACK_DAYS,
    risk_vocabulary: Sequence[str] | None = None,
) -> ExtraordinaryReportScanResult:
    """対象銘柄の臨時報告書・訂正臨時報告書をキャッシュ込みで検索する。

    Issue #21: `risk_vocabulary`(重要開示の検知の語)を渡すと、概要(先頭 2000 文字)より
    後で語を含む部分の抜粋を記録に持たせる。語彙が変わった記録は、提出日が 30 日以内なら
    作り直す(1 回 10 件まで)。None なら以前と同じ動作(抜粋を作らない)。

    戻り値は走査結果(cache + この実行で最後まで取得できたか)。EDINETが設定されて
    いない(APIキー未設定)場合や、走査範囲に取得失敗が1日でもあった場合は
    complete=Falseとなり、呼び出し側は「開示なし」と解釈してはならない
    (Issue #53 Phase B2)。

    Issue #53 Phase B1で以下を修正した。
      - 走査対象日をJST暦日(evaluation_date_jst)で決める。now.date()(UTC暦日)を
        使っていたため、JST 00:00〜08:59に起動する朝バッチでは常に前日扱いとなり、
        `newest_scanned >= today`が成立してEDINETを一度も呼ばずにキャッシュを
        返していた(domain/jst.pyの「now.date()を直接呼ばない」規約違反)。
      - 直近(当日+source.refresh_window_days暦日)は毎回再走査する。日付単位の
        `newest_scanned_date`だけでは「その日の何時時点まで見たか」を表現できず、
        10:00の走査で当日を走査済みと記録すると、同じ日の引け後(15:00-17:00)に
        提出された臨時報告書を永久に取得できなかったため。doc_idで重複排除して
        いるので再走査は冪等。
      - 取得に失敗した日を走査済みとしない。連続して成功した範囲の末尾までしか
        `newest_scanned_date`を前進させない(失敗日を走査済みにすると、その営業日は
        二度と走査されずリスク開示を恒久的に見落とす)。書類ZIPの取得失敗も
        その日を未完了として扱う。
    """
    if not source.is_configured:
        return ExtraordinaryReportScanResult(None, False, EdinetFailureReason.NOT_CONFIGURED)

    sec_code = _sec_code5(stock_code)
    today = evaluation_date_jst(now)
    cache = cache_repo.get(stock_code)
    current_hash = risk_vocabulary_hash(risk_vocabulary) if risk_vocabulary is not None else None

    records = list(cache.records) if cache else []
    known_doc_ids = {r.doc_id for r in records}
    # Issue #20: 走査済みの範囲がある cache への差分の走査か。cache が無い(初めての銘柄・
    # 読めない)ときと、初回の走査が 1 日も完了せずに保留だけを残した cache(走査済みの末尾が
    # 開始より前。#19)のときは、初めて見た過去の書類として扱い、遅れの判断をしない。
    incremental_scan = cache is not None and cache.newest_scanned_date >= cache.oldest_scanned_date
    # Issue #20(独立レビューの O1。MANAGER の判断 issuecomment-7542924907): 前回その銘柄を
    # 走査した時刻(cache の updated_at)。走査は取得に失敗した実行でも cache を保存して
    # updated_at を進めるが、走査されなかった期間は進まない。前回の走査の時点で既に提出されて
    # いたのに取り込めなかった書類だけを「遅れて取り込んだ」とし、走査されなかった期間の
    # 書類(しばらく調べていなかった銘柄を保有にした場合など)は初めて見た書類と同じに扱う。
    previous_scan_at = (
        _as_aware_utc(cache.updated_at) if cache is not None and incremental_scan else None
    )
    # Issue #19: 取り込めなかった書類の記録。確定から一定の日数を過ぎたものは消す。
    # Issue #32: 保留は、最後の失敗から一定の日数を過ぎたら消す(一覧から消えた書類の保留が
    # 残り続けないため)。走査の範囲にある保留は実行ごとに最後の失敗が新しくなるため消えない。
    failures: dict[str, EdinetDocumentFailure] = {
        f.doc_id: f
        for f in (cache.document_failures if cache else [])
        if not (
            f.state is EdinetDocumentFailureState.UNRETRIEVABLE
            and f.decided_at is not None
            and now - f.decided_at > _UNRETRIEVABLE_RETENTION
        )
        and not (
            f.state is EdinetDocumentFailureState.PENDING
            and now - f.last_failed_at > _PENDING_RETENTION
        )
    }
    # 確定した書類は、以後 ZIP を取り直さない。
    known_doc_ids |= {
        doc_id
        for doc_id, f in failures.items()
        if f.state is EdinetDocumentFailureState.UNRETRIEVABLE
    }

    previous_newest = (
        dt.date.fromisoformat(cache.newest_scanned_date) if cache is not None else None
    )
    # refresh windowの正本はEdinetDocumentSource(日付単位キャッシュのfreshness判定と
    # 必ず同じ窓を使う。ここで独自の窓を持つと両者が食い違う)。
    scan_start = compute_scan_start(
        today, previous_newest, initial_lookback_days, source.refresh_window_days
    )
    oldest_scanned = cache.oldest_scanned_date if cache is not None else scan_start.isoformat()

    last_complete: dt.date | None = None
    gap_found = False
    first_failure_reason: EdinetFailureReason | None = None
    for scan_date in business_days_between(scan_start, today):
        result = source.list_documents(scan_date, now)
        date_complete = result.succeeded
        if not result.succeeded and first_failure_reason is None:
            first_failure_reason = result.failure_reason or EdinetFailureReason.OTHER
        for entry in result.entries:
            if entry.sec_code != sec_code:
                continue
            if entry.doc_type_code not in _EXTRAORDINARY_REPORT_DOC_TYPE_CODES:
                continue
            if entry.doc_id in known_doc_ids or entry.submit_date_time is None:
                continue

            # Issue #19: 提出日時の書式の検査は ZIP を取得する前に行う(以前は取得の後で、
            # 書式の違う書類の ZIP を窓の中で毎回取り直していた)。全件に起きうる書式の
            # 変更のため、確定させずに毎回 WARNING を出して飛ばす。
            try:
                submitted_at = dt.datetime.strptime(
                    entry.submit_date_time, "%Y-%m-%d %H:%M"
                ).replace(tzinfo=JST)  # EDINET の提出日時は JST
                submit_date = submitted_at.date()
            except ValueError:
                logger.warning(
                    "edinet document skipped: unparsable submitDateTime stock_code=%s doc_id=%s",
                    stock_code,
                    entry.doc_id,
                )
                continue

            download = source.download_document_zip(entry.doc_id)
            if not download.succeeded or download.payload is None:
                error_class = download.error_class or EdinetDocumentErrorClass.TRANSIENT
                reason = download.reason_code or "UNKNOWN"
                if error_class is EdinetDocumentErrorClass.UNRETRIEVABLE:
                    _confirm_unretrievable(failures, stock_code, entry, submit_date, reason, now)
                    known_doc_ids.add(entry.doc_id)
                    continue
                if error_class is EdinetDocumentErrorClass.DOCUMENT_SPECIFIC and _hold_or_confirm(
                    failures,
                    stock_code,
                    entry,
                    submit_date,
                    reason,
                    now,
                    api_is_healthy=_health_check(source, scan_date, result.entries, entry.doc_id),
                ):
                    known_doc_ids.add(entry.doc_id)
                    continue
                if error_class is EdinetDocumentErrorClass.TRANSIENT:
                    logger.warning(
                        "edinet document fetch failed (transient) stock_code=%s doc_id=%s "
                        "reason=%s (date kept incomplete)",
                        stock_code,
                        entry.doc_id,
                        reason,
                    )
                # ZIP取得失敗はこの日の走査が未完了であることを意味する
                # (この書類を取り込めていないため、走査済みにしてはならない)。
                date_complete = False
                if first_failure_reason is None:
                    first_failure_reason = (
                        download.failure_reason or EdinetFailureReason.DOWNLOAD_ERROR
                    )
                continue

            full_text, content_reason = _extract_reason_text_with_reason(download.payload)
            if full_text is None:
                reason = content_reason or _REASON_NO_TARGET_TEXT
                if reason in _CONTENT_REASONS_UNRETRIEVABLE:
                    # 取得は成功したが、本文 CSV・対象の文が無い(不開示の書類など)。
                    # 取り直しても変わらないため、理由とともに確定し、その日は完了にする。
                    _confirm_unretrievable(failures, stock_code, entry, submit_date, reason, now)
                    known_doc_ids.add(entry.doc_id)
                    continue
                # ZIP として読めない(BROKEN_ZIP)は書類に固有の失敗(保留)。
                if _hold_or_confirm(
                    failures,
                    stock_code,
                    entry,
                    submit_date,
                    reason,
                    now,
                    api_is_healthy=_health_check(source, scan_date, result.entries, entry.doc_id),
                ):
                    known_doc_ids.add(entry.doc_id)
                    continue
                date_complete = False
                if first_failure_reason is None:
                    first_failure_reason = EdinetFailureReason.PARSE_ERROR
                continue

            # Issue #20: 遅れて取り込んだ書類の記録にだけ、取り込んだ日(JST の今日)を入れる。
            # 遅れて取り込んだ = 走査済みの範囲がある cache への差分の走査で、かつ前回の走査の
            # 時点で既に提出されていた(取得の失敗などで、その時に取り込めなかった)書類。
            # cache が無い走査・前回の走査の後に提出された書類は None(初めて見た書類と同じ)。
            # 遅れて取り込んだ書類のうち、提出日が検知の窓(7 日)より前なら WARNING を残す。
            ingested_late = previous_scan_at is not None and submitted_at < previous_scan_at
            first_ingested_on = today if ingested_late else None
            if ingested_late and submit_date < today - _LATE_INGESTION_AFTER:
                logger.warning(
                    "edinet disclosure ingested late stock_code=%s doc_id=%s submit_date=%s "
                    "ingested_on=%s days_late=%d",
                    stock_code,
                    entry.doc_id,
                    submit_date.isoformat(),
                    today.isoformat(),
                    (today - submit_date).days,
                )
            records.append(
                _new_record(
                    entry.doc_id,
                    submit_date,
                    full_text,
                    risk_vocabulary,
                    current_hash,
                    first_ingested_on=first_ingested_on,
                    stock_code=stock_code,
                )
            )
            known_doc_ids.add(entry.doc_id)
            # 保留の後に取り込めた書類は、失敗の記録から外す。
            failures.pop(entry.doc_id, None)

        if not date_complete:
            gap_found = True
        elif not gap_found:
            last_complete = scan_date

    complete = first_failure_reason is None
    newest_scanned = advance_newest_scanned(previous_newest, last_complete)
    document_failures = sorted(failures.values(), key=lambda f: (f.submit_date, f.doc_id))
    if risk_vocabulary is not None and current_hash is not None:
        records = _rebuild_for_vocabulary(
            source, stock_code, records, risk_vocabulary, current_hash, today
        )
    # Issue #21: 提出日が 90 日より前の記録は消す(読む側は 30 日より前を読まない)。
    records = [r for r in records if r.submit_date >= today - _RECORD_RETENTION]
    records = _fit_cache_size(stock_code, records, document_failures)
    if newest_scanned is None:
        # 初回走査で1日も完了しなかった場合。走査済みの記録を作らない
        # (作ると、その範囲が二度と走査されないcache poisoningになる)。
        if document_failures:
            # Issue #19: ただし保留の最初の失敗時刻を残さないと、上限(24 時間)に永久に
            # 届かない。「走査済みの末尾 = 走査の開始日の前日」として保存する。次回の
            # 走査の開始日は同じになる(compute_scan_start)ため、走査済みの範囲は増えない。
            cache_repo.save(
                EdinetDisclosureCache(
                    stock_code=stock_code,
                    records=records,
                    oldest_scanned_date=oldest_scanned,
                    newest_scanned_date=(scan_start - dt.timedelta(days=1)).isoformat(),
                    updated_at=now,
                    document_failures=document_failures,
                )
            )
        return ExtraordinaryReportScanResult(None, complete, first_failure_reason)

    updated_cache = EdinetDisclosureCache(
        stock_code=stock_code,
        records=records,
        oldest_scanned_date=oldest_scanned,
        newest_scanned_date=newest_scanned.isoformat(),
        updated_at=now,
        document_failures=document_failures,
    )
    cache_repo.save(updated_cache)
    return ExtraordinaryReportScanResult(updated_cache, complete, first_failure_reason)


def _confirm_unretrievable(
    failures: dict[str, EdinetDocumentFailure],
    stock_code: str,
    entry: EdinetDocumentEntry,
    submit_date: dt.date,
    reason: str,
    now: dt.datetime,
) -> None:
    """Issue #19: 取得できない書類を理由とともに確定し、WARNING を 1 回出す。

    WARNING には公開の識別子(銘柄コード・書類管理番号)と理由だけを出す。概要・本文・
    API の応答の文・URL(API key を含む)は出さない。
    """
    previous = failures.get(entry.doc_id)
    first_failed_at = previous.first_failed_at if previous is not None else now
    failures[entry.doc_id] = EdinetDocumentFailure(
        doc_id=entry.doc_id,
        doc_type_code=entry.doc_type_code,
        submit_date=submit_date,
        reason=reason,
        state=EdinetDocumentFailureState.UNRETRIEVABLE,
        first_failed_at=first_failed_at,
        last_failed_at=now,
        decided_at=now,
    )
    logger.warning(
        "edinet document unretrievable stock_code=%s doc_id=%s doc_type=%s submit_date=%s "
        "reason=%s (risk keywords cannot be checked for this document)",
        stock_code,
        entry.doc_id,
        entry.doc_type_code,
        submit_date.isoformat(),
        reason,
    )


def _health_check(
    source: EdinetDocumentSource,
    scan_date: dt.date,
    entries: Sequence[EdinetDocumentEntry],
    failing_doc_id: str,
) -> Callable[[], bool]:
    """Issue #32: 確定の直前に呼ぶ「書類取得の API が動いているか」の確かめ(遅延して呼ぶ)。

    候補は、その実行で読んだ同じ提出日の一覧(ほかの会社の書類を含む)から、失敗した書類を
    除いたもの。臨時報告書(180・190)**以外**の種別を先に、次に臨時報告書、それぞれ書類番号の
    順(MANAGER の diff レビューの R1)。保留になるのは保有銘柄の臨時報告書だけなので、ほかの
    種別を先に使えば、ほかの保有銘柄の書類に固有の失敗が確かめを妨げない。
    """

    def check() -> bool:
        candidates = sorted(
            {e.doc_id: e for e in entries if e.doc_id != failing_doc_id}.values(),
            key=lambda e: (e.doc_type_code in _EXTRAORDINARY_REPORT_DOC_TYPE_CODES, e.doc_id),
        )
        return source.download_api_is_healthy(scan_date, [e.doc_id for e in candidates])

    return check


def _hold_or_confirm(
    failures: dict[str, EdinetDocumentFailure],
    stock_code: str,
    entry: EdinetDocumentEntry,
    submit_date: dt.date,
    reason: str,
    now: dt.datetime,
    *,
    api_is_healthy: Callable[[], bool],
) -> bool:
    """Issue #19: 書類に固有の失敗。上限に達したら確定して True、まだなら保留して False。

    上限 = 最初の失敗から 24 時間以上たち、かつ 2 回以上失敗した(= 前の実行で保留が
    記録されている)とき(USER 決定)。保留の間は、その日を未完了のままにする。

    Issue #32: 上限に達しても、同じ提出日の書類取得の API が動いていることを確かめられ
    なければ確定しない(`api_is_healthy`。上限に達したときだけ呼ぶ)。書類取得だけが一律に
    失敗する障害の間に、その間の書類を「取り込めない」と確定して失わないため。
    """
    previous = failures.get(entry.doc_id)
    if (
        previous is not None
        and previous.state is EdinetDocumentFailureState.PENDING
        and now - previous.first_failed_at >= _PENDING_CONFIRM_AFTER
    ):
        if api_is_healthy():
            _confirm_unretrievable(failures, stock_code, entry, submit_date, reason, now)
            return True
        logger.warning(
            "edinet document confirmation deferred stock_code=%s doc_id=%s reason=%s "
            "submit_date=%s (document download API could not be confirmed healthy; "
            "kept pending)",
            stock_code,
            entry.doc_id,
            reason,
            submit_date.isoformat(),
        )
    first_failed_at = (
        previous.first_failed_at
        if previous is not None and previous.state is EdinetDocumentFailureState.PENDING
        else now
    )
    failures[entry.doc_id] = EdinetDocumentFailure(
        doc_id=entry.doc_id,
        doc_type_code=entry.doc_type_code,
        submit_date=submit_date,
        reason=reason,
        state=EdinetDocumentFailureState.PENDING,
        first_failed_at=first_failed_at,
        last_failed_at=now,
    )
    logger.warning(
        "edinet document fetch pending stock_code=%s doc_id=%s reason=%s "
        "first_failed_at=%s (date kept incomplete until limit)",
        stock_code,
        entry.doc_id,
        reason,
        first_failed_at.isoformat(),
    )
    return False


def _rebuild_for_vocabulary(
    source: EdinetDocumentSource,
    stock_code: str,
    records: list[EdinetDisclosureRecord],
    vocabulary: Sequence[str],
    current_hash: str,
    today: dt.date,
) -> list[EdinetDisclosureRecord]:
    """Issue #21: 語彙が今と違う記録のうち、提出日が 30 日以内のものを作り直す(USER 決定)。

    ZIP を取り直して抜粋を作る。1 回の実行で 10 件まで(提出日の新しい順。残りは次の実行)。
    取り直しに失敗した記録は今の記録を残し、WARNING を出す。その日を未完了にはしない
    (新しい書類の取得ではなく、既にある記録の作り直しのため)。

    Issue #34: 失敗した記録は失敗の回数を 1 増やし、候補の並びの後ろへ回す(回数の少ない順)。
    1 回の実行で取り直すのは 10 件のまま(失敗があっても、追加で試さない)。
    """
    # Issue #34: 失敗の回数の少ない順、同じ回数なら提出日の新しい順(同じ日なら書類番号の
    # 降順)。失敗し続ける記録は、まだ失敗していない記録の後ろへ回る。
    candidates = sorted(
        (
            r
            for r in records
            if r.vocabulary_hash != current_hash and r.submit_date >= today - _REBUILD_LOOKBACK
        ),
        key=lambda r: (-r.rebuild_failure_count, r.submit_date, r.doc_id),
        reverse=True,
    )[:_REBUILD_LIMIT_PER_RUN]
    if not candidates:
        return records
    rebuilt: dict[str, EdinetDisclosureRecord] = {}
    for record in candidates:
        download = source.download_document_zip(record.doc_id)
        full_text = None
        if download.succeeded and download.payload is not None:
            full_text, _reason = _extract_reason_text_with_reason(download.payload)
        if full_text is None:
            # Issue #34: 取得・取り出しのどちらの失敗も数える(MANAGER の判断 1 = 案 A)。
            # 記録は組み立て直さず、回数だけを変える(概要・抜粋・hash・初めて取り込んだ日を保つ)。
            failures = record.rebuild_failure_count + 1
            rebuilt[record.doc_id] = record.model_copy(update={"rebuild_failure_count": failures})
            logger.warning(
                "edinet disclosure rebuild failed stock_code=%s doc_id=%s failures=%d "
                "(kept the existing record without excerpts)",
                stock_code,
                record.doc_id,
                failures,
            )
            continue
        # Issue #20: 作り直しは新しい取り込みではないので、初めて取り込んだ日を引き継ぐ。
        rebuilt[record.doc_id] = _new_record(
            record.doc_id,
            record.submit_date,
            full_text,
            vocabulary,
            current_hash,
            first_ingested_on=record.first_ingested_on,
            stock_code=stock_code,
        )
    return [rebuilt.get(r.doc_id, r) for r in records]


def _fit_cache_size(
    stock_code: str,
    records: list[EdinetDisclosureRecord],
    document_failures: list[EdinetDocumentFailure],
) -> list[EdinetDisclosureRecord]:
    """Issue #21: 保存の大きさが 300KB を超えるなら、古い記録の抜粋から外して WARNING を出す。

    保存は止めない(止めると走査が進まなくなるため)。抜粋を外した記録は hash を残すので、
    作り直しの対象にはならない(大きさが戻らないように)。
    """

    def size(items: list[EdinetDisclosureRecord]) -> int:
        probe = EdinetDisclosureCache(
            stock_code=stock_code,
            records=items,
            oldest_scanned_date="",
            newest_scanned_date="",
            updated_at=dt.datetime.min.replace(tzinfo=dt.UTC),
            document_failures=document_failures,
        )
        return len(probe.model_dump_json().encode("utf-8"))

    if size(records) <= _CACHE_SIZE_GUARD_BYTES:
        return records
    trimmed = list(records)
    removed = 0
    oldest_first = sorted(
        range(len(trimmed)), key=lambda i: (trimmed[i].submit_date, trimmed[i].doc_id)
    )
    for index in oldest_first:
        if not trimmed[index].beyond_limit_excerpts:
            continue
        trimmed[index] = trimmed[index].model_copy(update={"beyond_limit_excerpts": []})
        removed += 1
        if size(trimmed) <= _CACHE_SIZE_GUARD_BYTES:
            break
    logger.warning(
        "edinet disclosure cache over size guard stock_code=%s removed_excerpts=%d "
        "(oldest records first)",
        stock_code,
        removed,
    )
    return trimmed
