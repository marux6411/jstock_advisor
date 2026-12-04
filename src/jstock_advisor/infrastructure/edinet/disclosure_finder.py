"""EDINET臨時報告書(適時開示相当)の検索+ローカルキャッシュ。

document_finder.py(有価証券報告書・半期報告書向け)とは異なり、臨時報告書は
不定期に複数回提出されうるため「最新1件」ではなく「見つかった全件」を保持する。
書類本文のダウンロード・テキスト抽出は一度行えば再利用できるよう、抽出結果も
キャッシュに含める(実測検証: 臨時報告書のCSVには"提出理由"テキストブロックが
必ず含まれ、平易な日本語でなぜ提出されたかが記載されている)。
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, SerializerFunctionWrapHandler, model_serializer

from jstock_advisor.domain.jst import evaluation_date_jst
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
# Issue #19: 確定した記録を残す日数(初回の遡り日数と同じ)。保留は消さない。
_UNRETRIEVABLE_RETENTION = dt.timedelta(days=_DEFAULT_INITIAL_LOOKBACK_DAYS)
_REASON_NO_TARGET_TEXT = "NO_TARGET_TEXT"
# ZIP の中身で決まる理由のうち、取り直しても変わらないもの(すぐ確定する)。
_CONTENT_REASONS_UNRETRIEVABLE = frozenset(
    {"NO_MAIN_CSV", "CSV_UNREADABLE", _REASON_NO_TARGET_TEXT}
)


class EdinetDisclosureRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_id: str
    submit_date: dt.date
    summary: str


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
    return " ".join(text_blocks)[:_MAX_SUMMARY_LENGTH], None


def find_extraordinary_reports(
    source: EdinetDocumentSource,
    cache_repo: EdinetDisclosureCacheRepository,
    stock_code: str,
    now: dt.datetime,
    initial_lookback_days: int = _DEFAULT_INITIAL_LOOKBACK_DAYS,
) -> ExtraordinaryReportScanResult:
    """対象銘柄の臨時報告書・訂正臨時報告書をキャッシュ込みで検索する。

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

    records = list(cache.records) if cache else []
    known_doc_ids = {r.doc_id for r in records}
    # Issue #19: 取り込めなかった書類の記録。確定から一定の日数を過ぎたものは消す(保留は消さない)。
    failures: dict[str, EdinetDocumentFailure] = {
        f.doc_id: f
        for f in (cache.document_failures if cache else [])
        if not (
            f.state is EdinetDocumentFailureState.UNRETRIEVABLE
            and f.decided_at is not None
            and now - f.decided_at > _UNRETRIEVABLE_RETENTION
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
                submit_date = dt.datetime.strptime(
                    entry.submit_date_time, "%Y-%m-%d %H:%M"
                ).date()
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
                    failures, stock_code, entry, submit_date, reason, now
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

            summary, content_reason = _extract_reason_summary_with_reason(download.payload)
            if summary is None:
                reason = content_reason or _REASON_NO_TARGET_TEXT
                if reason in _CONTENT_REASONS_UNRETRIEVABLE:
                    # 取得は成功したが、本文 CSV・対象の文が無い(不開示の書類など)。
                    # 取り直しても変わらないため、理由とともに確定し、その日は完了にする。
                    _confirm_unretrievable(failures, stock_code, entry, submit_date, reason, now)
                    known_doc_ids.add(entry.doc_id)
                    continue
                # ZIP として読めない(BROKEN_ZIP)は書類に固有の失敗(保留)。
                if _hold_or_confirm(failures, stock_code, entry, submit_date, reason, now):
                    known_doc_ids.add(entry.doc_id)
                    continue
                date_complete = False
                if first_failure_reason is None:
                    first_failure_reason = EdinetFailureReason.PARSE_ERROR
                continue

            records.append(
                EdinetDisclosureRecord(
                    doc_id=entry.doc_id, submit_date=submit_date, summary=summary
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


def _hold_or_confirm(
    failures: dict[str, EdinetDocumentFailure],
    stock_code: str,
    entry: EdinetDocumentEntry,
    submit_date: dt.date,
    reason: str,
    now: dt.datetime,
) -> bool:
    """Issue #19: 書類に固有の失敗。上限に達したら確定して True、まだなら保留して False。

    上限 = 最初の失敗から 24 時間以上たち、かつ 2 回以上失敗した(= 前の実行で保留が
    記録されている)とき(USER 決定)。保留の間は、その日を未完了のままにする。
    """
    previous = failures.get(entry.doc_id)
    if (
        previous is not None
        and previous.state is EdinetDocumentFailureState.PENDING
        and now - previous.first_failed_at >= _PENDING_CONFIRM_AFTER
    ):
        _confirm_unretrievable(failures, stock_code, entry, submit_date, reason, now)
        return True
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
