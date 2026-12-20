"""Issue #22: 重要開示の速報の claim の identity から prev(直前の送信記録)を外す。

## 何の不具合か(独立レビューの O4)

速報を送った直後に「送った」記録(NotificationLog)の保存だけが失敗し、記録の無い間に
同じ銘柄の別の書類の速報が先に記録されると、次の実行で最初の速報が再送された。claim の
identity が `v1|disclosure|銘柄|識別|prev=<直前の記録の ID>` で、2 件目の記録で prev が
変わり、最初の速報の SENT の claim と一致しなくなるためである。

## 修正(USER 決定 2026-12-04 の案 A)

identity を `v2|disclosure|銘柄|識別` にする(prev なし。版を上げて v1 と区別する)。同じ書類の
claim は記録の有無に関係なく同じになり、SENT の claim があれば送らずに記録だけを書き戻す
(repair)。推奨などほかの通知の identity は変えない。

## つなぎ方

`LineNotificationService`・送信記録・claim は**実物**(ローカルの保存先)である。代役は LINE の
client だけ。記録の保存の失敗は、service の記録の保存を 1 回だけ失敗させて作る。

値は全て架空である(銘柄コード・書類番号・概要)。時刻は literal で、wall clock を使わない。
literal の hash はテストの中で式を書いた値で、実装から取らない。
"""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path

import pytest

from jstock_advisor.config.loader import load_config
from jstock_advisor.domain.entities.enums import NotificationType
from jstock_advisor.domain.entities.notification import NotificationLog
from jstock_advisor.domain.entities.notification_claim import (
    NotificationClaimStatus,
    compute_claim_id,
)
from jstock_advisor.infrastructure.local_repository.notification_claim_repository import (
    NotificationClaimRepository,
)
from jstock_advisor.infrastructure.local_repository.notification_log_repository import (
    NotificationLogRepository,
    NotificationLookup,
)
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    RecommendationRepository,
)
from jstock_advisor.services.line_notification_service import LineNotificationService

_CONFIG = load_config()

# 架空の銘柄コードと書類番号
_STOCK = "0000"
_DOC_A = "edinet:S100TST1"
_DOC_B = "edinet:S100TST2"

# 検知に一致するキーワード(config/sell_rules.yaml の disclosure_risk_keywords にある語)
_KW = "第三者委員会"

# 公開日時(提出日の 00:00 UTC。本番の provider の形)
_PUBLISHED_A = dt.datetime(2026, 10, 5, 0, 0, tzinfo=dt.UTC)
_PUBLISHED_B = dt.datetime(2026, 10, 6, 0, 0, tzinfo=dt.UTC)

# 実行の時刻(literal)。JST では 10/06 の 12:00・15:30、10/07 の 10:00。
_RUN_1 = dt.datetime(2026, 10, 6, 3, 0, tzinfo=dt.UTC)
_RUN_2 = dt.datetime(2026, 10, 6, 6, 30, tzinfo=dt.UTC)
_RUN_3 = dt.datetime(2026, 10, 7, 1, 0, tzinfo=dt.UTC)

# 書類番号のある識別(sha256("v2|0000|edinet:S100TST1") の先頭 16 桁)
_HASH_A = "765e078761720dda"
# 書類番号の無い識別(sha256("0000|2026-10-05T00:00:00+00:00|臨時報告書") の先頭 16 桁)
_LEGACY_HASH_A = "3fda2d6d6e3821db"


class _FakeLineClient:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def push_message(self, text: str) -> None:
        self.sent.append(text)

    def reply_message(self, reply_token: str, text: str) -> None:
        self.sent.append(text)


def _service(store: Path, line: _FakeLineClient) -> LineNotificationService:
    return LineNotificationService(
        line_client=line,  # type: ignore[arg-type]
        notification_log_repository=NotificationLogRepository(store_dir=store),
        recommendation_repository=RecommendationRepository(store_dir=store),
        config=_CONFIG,
        notification_claim_repository=NotificationClaimRepository(store_dir=store),
    )


def _notify(
    service: LineNotificationService,
    source_document_id: str | None,
    published: dt.datetime,
    now: dt.datetime,
) -> bool:
    return service.notify_disclosure_risk(
        stock_code=_STOCK,
        disclosure_title="臨時報告書",
        disclosure_summary=f"合成の概要。{_KW}",
        matched_keywords=[_KW],
        published_at=published,
        now=now,
        source_document_id=source_document_id,
        late_ingestion_days=None,
    )


def _logs(store: Path) -> list[NotificationLog]:
    lookup = NotificationLogRepository(store_dir=store).latest_by_stock_and_type(
        _STOCK, NotificationType.IMPORTANT_DISCLOSURE
    )
    assert lookup.undecidable is False
    return list(lookup.records)


def _send_a_with_failed_log_save(
    store: Path, line: _FakeLineClient, source_document_id: str | None
) -> None:
    """A を送り、その記録の保存だけを失敗させる(push は成功し、claim は SENT になる)。"""
    service = _service(store, line)
    real_save = service._log_repo.save

    def _fail_once(log: NotificationLog) -> None:
        service._log_repo.save = real_save  # type: ignore[method-assign]
        raise RuntimeError("合成の保存失敗")

    service._log_repo.save = _fail_once  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="合成の保存失敗"):
        _notify(service, source_document_id, _PUBLISHED_A, _RUN_1)
    assert len(line.sent) == 1
    assert _logs(store) == []


# --- T1・T2: 記録の保存だけ失敗した後に別の書類が先に記録されても、A を再送しない ----------


@pytest.mark.parametrize(
    ("doc_a", "doc_b", "expected_hash_a"),
    [
        (_DOC_A, _DOC_B, _HASH_A),  # T1: 書類番号のある開示
        (None, None, _LEGACY_HASH_A),  # T2: 書類番号の無い開示(従来の識別。公開日時で区別)
    ],
    ids=["T1_with_document_id", "T2_without_document_id"],
)
def test_resend_does_not_happen_after_log_save_failure_and_other_document(
    tmp_path: Path, doc_a: str | None, doc_b: str | None, expected_hash_a: str
) -> None:
    store = tmp_path / "local_store"
    line = _FakeLineClient()
    _send_a_with_failed_log_save(store, line, doc_a)

    # 記録の無い間に、同じ銘柄の B が先に送られて記録される。
    assert _notify(_service(store, line), doc_b, _PUBLISHED_B, _RUN_2) is True
    assert len(line.sent) == 2
    assert len(_logs(store)) == 1

    # 次の実行で A を処理する: 送らず、A の記録を repair で書き戻す。
    assert _notify(_service(store, line), doc_a, _PUBLISHED_A, _RUN_3) is False
    assert len(line.sent) == 2
    hashes = sorted(log.content_hash for log in _logs(store))
    assert len(hashes) == 2
    assert expected_hash_a in hashes


# --- T3: 同じ書類を、間に別の記録が入った 2 つの処理で扱っても 1 通 --------------------------


def test_same_document_in_two_interleaved_runs_is_sent_once(tmp_path: Path) -> None:
    """処理 1 が A の過去の記録を読んだ後、B の記録と処理 2 の A の送信が先に終わる。

    v1(prev あり)では、処理 1 は prev=NONE、処理 2 は prev=<B の ID> で別の claim になり、
    A が 2 通届いた。v2 では同じ claim になり、処理 1 は repair だけで送らない。
    """
    store = tmp_path / "local_store"
    line = _FakeLineClient()
    first = _service(store, line)
    real_lookup = first._log_repo.latest_by_stock_and_type
    fired = {"done": False}

    def _lookup_then_interleave(
        stock_code: str, notification_type: NotificationType
    ) -> NotificationLookup:
        result = real_lookup(stock_code, notification_type)
        if not fired["done"]:
            fired["done"] = True
            assert _notify(_service(store, line), _DOC_B, _PUBLISHED_B, _RUN_1) is True
            assert _notify(_service(store, line), _DOC_A, _PUBLISHED_A, _RUN_1) is True
        return result

    first._log_repo.latest_by_stock_and_type = _lookup_then_interleave  # type: ignore[method-assign]
    assert _notify(first, _DOC_A, _PUBLISHED_A, _RUN_1) is False

    assert len(line.sent) == 2  # B と A を 1 通ずつ
    assert sorted(log.content_hash for log in _logs(store)).count(_HASH_A) == 1


# --- T4(O1): repair で書き戻された記録の hash が literal と一致し、その後も送らない ----------


@pytest.mark.parametrize(
    ("doc_a", "expected_hash_a"),
    [(_DOC_A, _HASH_A), (None, _LEGACY_HASH_A)],
    ids=["with_document_id", "without_document_id"],
)
def test_repaired_log_hash_is_literal_and_not_resent(
    tmp_path: Path, doc_a: str | None, expected_hash_a: str
) -> None:
    store = tmp_path / "local_store"
    line = _FakeLineClient()
    _send_a_with_failed_log_save(store, line, doc_a)

    assert _notify(_service(store, line), doc_a, _PUBLISHED_A, _RUN_2) is False
    assert [log.content_hash for log in _logs(store)] == [expected_hash_a]

    assert _notify(_service(store, line), doc_a, _PUBLISHED_A, _RUN_3) is False
    assert len(line.sent) == 1
    assert len(_logs(store)) == 1


# --- T5: claim の identity が literal の v2(prev なし) ---------------------------------------


def test_claim_identity_is_v2_literal_without_prev(tmp_path: Path) -> None:
    store = tmp_path / "local_store"
    line = _FakeLineClient()
    assert _notify(_service(store, line), _DOC_B, _PUBLISHED_B, _RUN_1) is True
    assert _notify(_service(store, line), _DOC_A, _PUBLISHED_A, _RUN_2) is True

    claims = NotificationClaimRepository(store_dir=store).list_all()
    claim_a = [c for c in claims if c.members[0].content_hash == _HASH_A]
    assert len(claim_a) == 1
    expected_identity = f"v2|disclosure|{_STOCK}|{_HASH_A}"
    assert claim_a[0].identity == expected_identity
    assert claim_a[0].claim_id == hashlib.sha256(expected_identity.encode()).hexdigest()
    assert claim_a[0].claim_id == compute_claim_id(expected_identity)
    assert claim_a[0].status is NotificationClaimStatus.SENT
    assert all("prev=" not in c.identity for c in claims)
