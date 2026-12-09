"""Issue #12: 重要開示の速報の、今の動作をテストで固定する(characterization)。

速報は稼働中である。文面や検知の条件を変える前に、今の本文・件数・検知の条件を
固定し、後の変更(#20 など)の差分を機械で示せるようにする。**動作は変えない。**

## 固定するもの(範囲 1)

- 本文の全文と行の順序、概要の有無と 300 文字の切り、銘柄名の有無、キーワードの連結、
  開示日時の行(JST の表示)。
- 開示ごとに 1 通: 識別は書類番号(`source_document_id`)。書類番号が無い場合だけ、
  題名か公開日時が違えば別の 1 通。識別の式の literal の値と、書類ごとの件数を
  handler・CLI と実物の provider でつないだ検査は、#15 のテスト
  (`test_issue_15_disclosure_identity.py`)が固定済みのため、ここでは重ねない。
- 検知: キーワードは題名と概要を空白でつないだ文字列に対する部分一致で、
  結果は重複を除いて sorted。
- 検知の 7 日窓の起点: 公開日が JST の暦日 - 7 日以降。Issue #20 で、service は provider へ
  `since` = JST の暦日 - 90 日で問い合わせ、自分で 7 日の窓(と、遅れて取り込んだ開示)に絞る
  ように変わった(test_d1・test_d4 を #20 で書き換えた。遅れて取り込んだ開示の扱いは
  `test_issue_20_late_ingested_disclosures.py`)。
- 保有銘柄だけを問い合わせる。取得不能の銘柄は通知せず WARNING を出し、次の銘柄へ進む。

## 固定しないもの(期待値にしない)

- 記録の保存だけ失敗した後の再送(#22 の O4)。
- 書類取得のエラー・本文を取り出せない書類の扱い(#19)。
- 概要を 2000 文字で切る前の検知(#21)。
- 遅れて取り込んだ書類の扱い(#20)。
- provider の中の絞り込み(`submit_date >= since`)。provider の境界より下(EDINET の
  finder・client)は #19 が変えるため、ここでは代役を置かない。`DisclosureProvider` の
  代役で、service が渡す `since` と、service の日付の絞り込みだけを見る(#20 の前は
  「service は日付で絞り込み直さない」を固定していた)。
- 本番の provider が入れる値(題名は固定の「臨時報告書」、公開日時は提出日の 00:00 UTC)。
  開示日時の行は、渡された値の書式だけを固定する。

## 値と時刻

値は全て架空である(銘柄コード・銘柄名・書類番号・概要・キーワード・所有者)。
キーワードは config を架空の語へ差し替える。時刻は全て literal で、wall clock を
使わない(handler の `dt` は固定の時刻へ差し替える)。各テストは自分の `tmp_path` だけを
使い、module の可変 state を持たない。
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jstock_advisor.config.loader import load_config
from jstock_advisor.config.models import AppConfig
from jstock_advisor.domain.entities.common import DataSourceReference
from jstock_advisor.domain.entities.enums import SourceType
from jstock_advisor.domain.screening.rules import detect_disclosure_risk_keywords
from jstock_advisor.infrastructure.local_repository.notification_claim_repository import (
    NotificationClaimRepository,
)
from jstock_advisor.infrastructure.local_repository.notification_log_repository import (
    NotificationLogRepository,
)
from jstock_advisor.infrastructure.local_repository.recommendation_repository import (
    RecommendationRepository,
)
from jstock_advisor.interfaces.disclosure import (
    DisclosureQueryResult,
    DisclosureUnavailableReason,
)
from jstock_advisor.interfaces.types import Disclosure
from jstock_advisor.lambda_handlers import disclosure_check_handler as handler_module
from jstock_advisor.services.disclosure_check_service import DisclosureCheckService
from jstock_advisor.services.line_notification_service import LineNotificationService

_BASE_CONFIG = load_config()

# 架空のキーワード。config の `sell.disclosure_risk_keywords` をこれへ差し替える。
_KW_KO = "架空語甲"
_KW_OTSU = "架空語乙"
_KW_HEI = "架空語丙"
_KW_TEI = "架空語丁"
_KW_BO = "架空語戊"
# config の並び(sorted と違う順にしておく。検知の結果が sorted であることを見るため)
_KEYWORDS = [_KW_TEI, _KW_KO, _KW_BO, _KW_HEI, _KW_OTSU]
_CONFIG: AppConfig = _BASE_CONFIG.model_copy(
    update={"sell": _BASE_CONFIG.sell.model_copy(update={"disclosure_risk_keywords": _KEYWORDS})}
)

# 架空の銘柄
_STOCK = "0000"
_STOCK_B = "0001"
_STOCK_C = "0002"
_NAME = "架空銘柄A"

# 公開日時(literal)。UTC 15:00 は JST の翌日 00:00。
_PUBLISHED = dt.datetime(2026, 10, 5, 15, 0, tzinfo=dt.UTC)
_NOW = dt.datetime(2026, 10, 6, 3, 0, tzinfo=dt.UTC)  # JST 10/06 12:00
_LATER = dt.datetime(2026, 10, 6, 6, 30, tzinfo=dt.UTC)  # JST 10/06 15:30
_JST = dt.timezone(dt.timedelta(hours=9))

# 本文の固定の行(literal。実装の定数を import しない。壊したときに落ちるようにするため)
_ACTION_LINE = "対応内容: 開示内容を確認し、投資前提に影響がないか確認してください。"
_DISCLAIMER_LINE = "※最終的な投資判断は利用者が行ってください。"


# --- 代役 ----------------------------------------------------------------------------


class _FakeLineClient:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def push_message(self, text: str) -> None:
        self.sent.append(text)

    def reply_message(self, reply_token: str, text: str) -> None:
        self.sent.append(text)


class _FakePortfolio:
    """保有銘柄の一覧の代役(`list_holdings()` だけ)。"""

    def __init__(self, holdings: list[tuple[str, str, str]]) -> None:
        self._holdings = [
            SimpleNamespace(owner=owner, stock_code=code, stock_name=name)
            for owner, code, name in holdings
        ]

    def list_holdings(self) -> list[Any]:
        return list(self._holdings)


class _FakeDisclosureProvider:
    """`DisclosureProvider` の代役(provider の境界より上で組む)。

    銘柄ごとに返す結果を持ち、問い合わせ(銘柄と `since`)を記録する。`since` で
    絞り込まない(service が絞り込み直さないことを見るため)。
    """

    def __init__(self, results: dict[str, DisclosureQueryResult]) -> None:
        self._results = results
        self.queries: list[tuple[str, dt.date]] = []

    def get_disclosures(self, stock_code: str, since: dt.date) -> DisclosureQueryResult:
        self.queries.append((stock_code, since))
        return self._results.get(stock_code, DisclosureQueryResult.available([]))

    def get_next_earnings_date(self, stock_code: str) -> dt.date | None:
        raise AssertionError("not used by the disclosure check")


def _source() -> DataSourceReference:
    return DataSourceReference(
        provider="fake",
        fetched_at=_NOW,
        source_type=SourceType.TDNET_EDINET,
        primary_source_flag=True,
    )


def _disclosure(
    *,
    stock: str = _STOCK,
    title: str = "臨時報告書",
    summary: str | None = None,
    published_at: dt.datetime = _PUBLISHED,
    doc_id: str | None = "edinet:S100FAKA",
) -> Disclosure:
    return Disclosure(
        stock_code=stock,
        published_at=published_at,
        title=title,
        category="臨時報告書",
        summary=summary,
        url=None,
        source=_source(),
        source_document_id=doc_id,
    )


def _service(tmp_path: Path, line: _FakeLineClient) -> LineNotificationService:
    store = tmp_path / "local_store"
    return LineNotificationService(
        line_client=line,  # type: ignore[arg-type]
        notification_log_repository=NotificationLogRepository(store_dir=store),
        recommendation_repository=RecommendationRepository(store_dir=store),
        config=_CONFIG,
        notification_claim_repository=NotificationClaimRepository(store_dir=store),
    )


def _notify(
    service: LineNotificationService,
    *,
    stock: str = _STOCK,
    title: str = "臨時報告書",
    summary: str | None = None,
    keywords: list[str] | None = None,
    published_at: dt.datetime = _PUBLISHED,
    now: dt.datetime = _NOW,
    stock_name: str | None = _NAME,
    doc_id: str | None = "edinet:S100FAKA",
) -> bool:
    return service.notify_disclosure_risk(
        stock_code=stock,
        disclosure_title=title,
        disclosure_summary=summary,
        matched_keywords=keywords if keywords is not None else [_KW_KO],
        published_at=published_at,
        now=now,
        stock_name=stock_name,
        source_document_id=doc_id,
        late_ingestion_days=None,
    )


def _only_message(line: _FakeLineClient) -> list[str]:
    assert len(line.sent) == 1
    return line.sent[0].split("\n")


# --- A. 本文 --------------------------------------------------------------------------


def test_a1_full_text_and_line_order_with_summary_and_name(tmp_path: Path) -> None:
    """概要と銘柄名がある場合の全文(7 行・この順・改行 1 つで連結)。"""
    line = _FakeLineClient()
    summary = f"合成の概要。{_KW_OTSU}と{_KW_KO}に触れる。"

    assert _notify(_service(tmp_path, line), summary=summary, keywords=[_KW_OTSU, _KW_KO]) is True

    assert line.sent == [
        "\n".join(
            [
                "【重要開示検知】0000 架空銘柄A",
                "検出キーワード: 架空語乙, 架空語甲",
                "開示タイトル: 臨時報告書",
                "概要: 合成の概要。架空語乙と架空語甲に触れる。",
                _ACTION_LINE,
                "開示日時: 2026-10-06 00:00 JST",
                _DISCLAIMER_LINE,
            ]
        )
    ]


@pytest.mark.parametrize("summary", [None, ""])
def test_a2_no_summary_line_when_summary_is_none_or_empty(
    tmp_path: Path, summary: str | None
) -> None:
    """概要が None・空文字なら、概要の行ごと無い(6 行)。"""
    line = _FakeLineClient()

    assert _notify(_service(tmp_path, line), summary=summary) is True

    assert _only_message(line) == [
        "【重要開示検知】0000 架空銘柄A",
        "検出キーワード: 架空語甲",
        "開示タイトル: 臨時報告書",
        _ACTION_LINE,
        "開示日時: 2026-10-06 00:00 JST",
        _DISCLAIMER_LINE,
    ]


def test_a3_whitespace_only_summary_still_has_summary_line(tmp_path: Path) -> None:
    """空白だけの概要は、行が出る(空文字とは扱いが違う。今の動作)。"""
    line = _FakeLineClient()

    assert _notify(_service(tmp_path, line), summary="   ") is True

    lines = _only_message(line)
    assert len(lines) == 7
    assert lines[3] == "概要:    "


@pytest.mark.parametrize(("length", "kept"), [(299, 299), (300, 300), (301, 300), (900, 300)])
def test_a4_summary_is_cut_to_first_300_chars_without_marker(
    tmp_path: Path, length: int, kept: int
) -> None:
    """概要は先頭 300 文字(Python の文字数)。省略の印は付かない。"""
    line = _FakeLineClient()
    summary = "".join("あいうえおかきくけこ"[i % 10] for i in range(length))

    assert _notify(_service(tmp_path, line), summary=summary) is True

    lines = _only_message(line)
    assert lines[3] == "概要: " + summary[:kept]
    assert len(lines[3]) == len("概要: ") + kept
    assert lines[4] == _ACTION_LINE


@pytest.mark.parametrize("stock_name", [None, ""])
def test_a5_heading_has_no_name_when_name_is_none_or_empty(
    tmp_path: Path, stock_name: str | None
) -> None:
    line = _FakeLineClient()

    assert _notify(_service(tmp_path, line), stock_name=stock_name) is True

    assert _only_message(line)[0] == "【重要開示検知】0000"


@pytest.mark.parametrize(
    ("keywords", "expected"),
    [
        ([_KW_OTSU, _KW_KO], "検出キーワード: 架空語乙, 架空語甲"),
        ([_KW_KO, _KW_OTSU], "検出キーワード: 架空語甲, 架空語乙"),
        ([_KW_TEI, _KW_KO, _KW_TEI], "検出キーワード: 架空語丁, 架空語甲, 架空語丁"),
    ],
)
def test_a6_keywords_are_joined_in_given_order(
    tmp_path: Path, keywords: list[str], expected: str
) -> None:
    """通知側は渡された順のまま `, ` で連結する(並べ替え・重複の除去はしない)。"""
    line = _FakeLineClient()

    assert _notify(_service(tmp_path, line), keywords=keywords) is True

    assert _only_message(line)[1] == expected


@pytest.mark.parametrize(
    ("published_at", "expected"),
    [
        # JST と UTC で暦日が違う境界(UTC 14:59 / 15:00)
        (dt.datetime(2026, 10, 5, 14, 59, tzinfo=dt.UTC), "開示日時: 2026-10-05 23:59 JST"),
        (dt.datetime(2026, 10, 5, 15, 0, tzinfo=dt.UTC), "開示日時: 2026-10-06 00:00 JST"),
        # 同じ時刻を JST の timezone で渡しても同じ表示
        (dt.datetime(2026, 10, 6, 0, 0, tzinfo=_JST), "開示日時: 2026-10-06 00:00 JST"),
        # 本番の provider が入れる形(提出日の 00:00 UTC)は、提出日の 09:00 JST と表示される
        (dt.datetime(2026, 10, 5, 0, 0, tzinfo=dt.UTC), "開示日時: 2026-10-05 09:00 JST"),
        # 年またぎ・閏日
        (dt.datetime(2026, 12, 31, 15, 0, tzinfo=dt.UTC), "開示日時: 2027-01-01 00:00 JST"),
        (dt.datetime(2028, 2, 28, 15, 0, tzinfo=dt.UTC), "開示日時: 2028-02-29 00:00 JST"),
    ],
)
def test_a7_disclosure_time_line_is_shown_in_jst(
    tmp_path: Path, published_at: dt.datetime, expected: str
) -> None:
    line = _FakeLineClient()

    assert _notify(_service(tmp_path, line), published_at=published_at) is True

    lines = _only_message(line)
    assert lines[-2] == expected
    assert lines[-1] == _DISCLAIMER_LINE


# --- B. 開示ごとに 1 通(識別) ---------------------------------------------------------


def test_b1_same_document_id_is_one_message_even_if_other_fields_differ(tmp_path: Path) -> None:
    """書類番号が同じなら、題名・公開日時・概要・キーワード・銘柄名が違っても 1 通。"""
    line = _FakeLineClient()
    service = _service(tmp_path, line)

    assert _notify(service, doc_id="edinet:S100FAKA") is True
    assert (
        _notify(
            service,
            doc_id="edinet:S100FAKA",
            title="訂正臨時報告書",
            summary="別の概要",
            keywords=[_KW_OTSU],
            published_at=_PUBLISHED + dt.timedelta(days=1),
            now=_LATER,
            stock_name="別の名前",
        )
        is False
    )
    assert len(line.sent) == 1


def test_b2_different_document_ids_are_separate_messages_even_if_all_else_is_equal(
    tmp_path: Path,
) -> None:
    """書類番号が違えば、題名・公開日時・概要が全く同じでも別の 1 通。"""
    line = _FakeLineClient()
    service = _service(tmp_path, line)

    assert _notify(service, doc_id="edinet:S100FAKA", summary="同じ概要") is True
    assert _notify(service, doc_id="edinet:S100FAKB", summary="同じ概要", now=_LATER) is True
    assert _notify(service, doc_id="edinet:S100FAKC", summary="同じ概要", now=_LATER) is True
    assert len(line.sent) == 3


def test_b3_same_document_id_on_another_stock_is_a_separate_message(tmp_path: Path) -> None:
    """識別は銘柄ごと(同じ書類番号でも、別の銘柄なら別の 1 通)。"""
    line = _FakeLineClient()
    service = _service(tmp_path, line)

    assert _notify(service, stock=_STOCK, doc_id="edinet:S100FAKA") is True
    assert _notify(service, stock=_STOCK_B, doc_id="edinet:S100FAKA", now=_LATER) is True
    assert len(line.sent) == 2


def test_b4_without_document_id_title_or_time_difference_makes_separate_messages(
    tmp_path: Path,
) -> None:
    """書類番号が無い場合だけ、題名か公開日時が違えば別の 1 通(従来の識別)。"""
    line = _FakeLineClient()
    service = _service(tmp_path, line)

    assert _notify(service, doc_id=None) is True
    # 題名だけが違う
    assert _notify(service, doc_id=None, title="訂正臨時報告書", now=_LATER) is True
    # 公開日時だけが違う
    assert (
        _notify(service, doc_id=None, published_at=_PUBLISHED + dt.timedelta(hours=1), now=_LATER)
        is True
    )
    assert len(line.sent) == 3


def test_b5_without_document_id_summary_keywords_and_name_do_not_matter(tmp_path: Path) -> None:
    """書類番号が無い場合も、概要・キーワード・銘柄名・now は識別に入らない。"""
    line = _FakeLineClient()
    service = _service(tmp_path, line)

    assert _notify(service, doc_id=None, summary="概要その一") is True
    assert (
        _notify(
            service,
            doc_id=None,
            summary="概要その二",
            keywords=[_KW_OTSU],
            stock_name="別の名前",
            now=_LATER,
        )
        is False
    )
    assert len(line.sent) == 1


def test_b6_without_document_id_timezone_notation_is_part_of_identity(tmp_path: Path) -> None:
    """書類番号が無い場合、同じ時刻でも timezone の表記が違えば別の識別(今の動作)。

    従来の式は公開日時の ISO 形式の文字列を使うため。本番の provider は書類番号を
    入れるため、本番の経路では当たらない。
    """
    line = _FakeLineClient()
    service = _service(tmp_path, line)
    same_instant_in_jst = _PUBLISHED.astimezone(_JST)
    assert same_instant_in_jst == _PUBLISHED

    assert _notify(service, doc_id=None, published_at=_PUBLISHED) is True
    assert _notify(service, doc_id=None, published_at=same_instant_in_jst, now=_LATER) is True
    assert len(line.sent) == 2


# --- C. 検知(キーワード) -------------------------------------------------------------


def _detect(title: str, summary: str | None) -> list[str]:
    return detect_disclosure_risk_keywords(
        [_disclosure(title=title, summary=summary)], list(_KEYWORDS)
    )


def test_c1_result_is_sorted_and_deduplicated_across_title_and_summary() -> None:
    """題名と概要の両方に出る語も 1 回。結果は config の順ではなく sorted。"""
    text = f"{_KW_BO}{_KW_TEI}{_KW_HEI}{_KW_OTSU}{_KW_KO}"

    assert _detect(f"題名に{_KW_KO}{_KW_TEI}", text) == [
        "架空語丁",
        "架空語丙",
        "架空語乙",
        "架空語戊",
        "架空語甲",
    ]


def test_c1b_multiple_disclosures_are_merged_into_one_sorted_list() -> None:
    found = detect_disclosure_risk_keywords(
        [
            _disclosure(title=f"一件目 {_KW_KO}", summary=None),
            _disclosure(title="二件目", summary=f"{_KW_OTSU}と{_KW_KO}"),
        ],
        list(_KEYWORDS),
    )

    assert found == ["架空語乙", "架空語甲"]


@pytest.mark.parametrize(
    ("title", "summary", "expected"),
    [
        (f"題名だけに{_KW_KO}", None, ["架空語甲"]),
        (f"題名だけに{_KW_KO}", "", ["架空語甲"]),
        ("臨時報告書", f"概要だけに{_KW_KO}", ["架空語甲"]),
        # 長い語の一部でも一致する(部分一致)
        ("臨時報告書", f"前置き{_KW_KO}後置き", ["架空語甲"]),
        ("臨時報告書", "一致しない概要", []),
        ("臨時報告書", None, []),
    ],
)
def test_c2_keyword_is_substring_of_title_or_summary(
    title: str, summary: str | None, expected: list[str]
) -> None:
    assert _detect(title, summary) == expected


def test_c3_keyword_split_between_title_and_summary_does_not_match() -> None:
    """題名と概要は空白 1 つでつなぐため、境目をまたぐ語は一致しない(今の動作)。"""
    assert _detect("題名の末尾が架空", "語甲で始まる概要") == []
    # 境目に空白を含む語なら一致する(つなぎの文字が空白 1 つであることの確認)
    assert detect_disclosure_risk_keywords(
        [_disclosure(title="末尾A", summary="B先頭")], ["A B"]
    ) == ["A B"]


# --- D. service(保有銘柄・7 日窓の起点・取得不能) -------------------------------------


def _check(
    holdings: list[tuple[str, str, str]],
    results: dict[str, DisclosureQueryResult],
    now: dt.datetime,
) -> tuple[list[Any], _FakeDisclosureProvider]:
    provider = _FakeDisclosureProvider(results)
    service = DisclosureCheckService(
        disclosure_provider=provider,
        config=_CONFIG,
        portfolio_service=_FakePortfolio(holdings),  # type: ignore[arg-type]
    )
    return service.check_holdings(now), provider


@pytest.mark.parametrize(
    ("now", "since"),
    [
        # JST と UTC で暦日が違う境界(UTC 14:59 は JST の同じ日、15:00 は JST の翌日)
        (dt.datetime(2026, 10, 5, 14, 59, tzinfo=dt.UTC), dt.date(2026, 7, 7)),
        (dt.datetime(2026, 10, 5, 15, 0, tzinfo=dt.UTC), dt.date(2026, 7, 8)),
        (dt.datetime(2026, 10, 5, 23, 59, tzinfo=dt.UTC), dt.date(2026, 7, 8)),
        (dt.datetime(2026, 10, 6, 0, 0, tzinfo=dt.UTC), dt.date(2026, 7, 8)),
        # 月またぎ
        (dt.datetime(2026, 11, 6, 15, 0, tzinfo=dt.UTC), dt.date(2026, 8, 9)),
        # 年またぎ(UTC では 12/31、JST では 1/1)
        (dt.datetime(2026, 12, 31, 14, 59, tzinfo=dt.UTC), dt.date(2026, 10, 2)),
        (dt.datetime(2026, 12, 31, 15, 0, tzinfo=dt.UTC), dt.date(2026, 10, 3)),
        # 閏日をまたぐ(2028-02-29 を数える)
        (dt.datetime(2028, 3, 6, 15, 0, tzinfo=dt.UTC), dt.date(2027, 12, 8)),
        (dt.datetime(2028, 3, 7, 14, 59, tzinfo=dt.UTC), dt.date(2027, 12, 8)),
    ],
)
def test_d1_since_is_jst_calendar_date_minus_90(now: dt.datetime, since: dt.date) -> None:
    """provider へ渡す `since` = JST の暦日 - 90 日(literal で比べる)。

    Issue #20 で書き換えた(以前は - 7 日)。遅れて取り込んだ開示(提出が 90 日以内)も
    受け取るため。7 日の窓の絞り込みは service が行う(test_d4)。
    """
    _, provider = _check([("owner-a", _STOCK, _NAME)], {}, now)

    assert provider.queries == [(_STOCK, since)]


def test_d2_only_holdings_are_queried_in_holding_order() -> None:
    holdings = [
        ("owner-a", _STOCK_C, "架空銘柄C"),
        ("owner-a", _STOCK, _NAME),
        ("owner-b", _STOCK_B, "架空銘柄B"),
    ]
    results = {
        code: DisclosureQueryResult.available([_disclosure(stock=code, summary=_KW_KO)])
        for code in ("9999", _STOCK, _STOCK_B, _STOCK_C)
    }

    alerts, provider = _check(holdings, results, _NOW)

    assert [code for code, _ in provider.queries] == [_STOCK_C, _STOCK, _STOCK_B]
    assert [(a.stock_code, a.stock_name) for a in alerts] == [
        (_STOCK_C, "架空銘柄C"),
        (_STOCK, _NAME),
        (_STOCK_B, "架空銘柄B"),
    ]


def test_d3_unavailable_stock_is_not_alerted_and_the_next_stock_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """取得不能の銘柄は通知の対象にしない(WARNING だけ)。次の銘柄は続ける。"""
    holdings = [("owner-a", _STOCK_B, "架空銘柄B"), ("owner-a", _STOCK, _NAME)]
    results = {
        _STOCK_B: DisclosureQueryResult.unavailable(DisclosureUnavailableReason.TEMPORARY_FAILURE),
        _STOCK: DisclosureQueryResult.available([_disclosure(summary=_KW_KO)]),
    }

    with caplog.at_level(logging.WARNING):
        alerts, provider = _check(holdings, results, _NOW)

    assert [code for code, _ in provider.queries] == [_STOCK_B, _STOCK]
    assert [a.stock_code for a in alerts] == [_STOCK]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "disclosure_check unavailable" in warnings[0].getMessage()
    assert f"stock_code={_STOCK_B}" in warnings[0].getMessage()


@pytest.mark.parametrize(
    ("published_at", "alerted"),
    [
        # 7 日の窓の起点(JST 10/06 - 7 日 = 9/29)。公開日は `published_at.date()` で比べる
        # (provider の `since` と同じ)。
        (dt.datetime(2026, 9, 29, 0, 0, tzinfo=dt.UTC), True),
        (dt.datetime(2026, 9, 28, 23, 59, tzinfo=dt.UTC), False),
        (dt.datetime(2020, 1, 1, tzinfo=dt.UTC), False),
    ],
    ids=["window_start", "one_day_before", "very_old"],
)
def test_d4_service_filters_to_the_7_day_window(
    published_at: dt.datetime, alerted: bool
) -> None:
    """service は、返された開示を公開日の 7 日の窓に絞る(初めて取り込んだ日を持たない開示)。

    Issue #20 で書き換えた(以前は「service は日付で絞り込み直さない」を固定していた)。
    provider へは 90 日で問い合わせるため、7 日の窓の絞り込みが service へ移った。
    """
    disclosure = _disclosure(summary=_KW_KO, published_at=published_at)

    alerts, _ = _check(
        [("owner-a", _STOCK, _NAME)],
        {_STOCK: DisclosureQueryResult.available([disclosure])},
        _NOW,
    )

    assert [a.disclosure for a in alerts] == ([disclosure] if alerted else [])
    assert all(a.late_ingestion_days is None for a in alerts)


def test_d5_each_matching_disclosure_is_one_alert_and_others_are_not() -> None:
    match_1 = _disclosure(summary=f"{_KW_OTSU}と{_KW_KO}", doc_id="edinet:S100FAKA")
    no_match = _disclosure(summary="一致しない", doc_id="edinet:S100FAKB")
    match_2 = _disclosure(title=f"題名に{_KW_HEI}", doc_id="edinet:S100FAKC")

    alerts, _ = _check(
        [("owner-a", _STOCK, _NAME)],
        {_STOCK: DisclosureQueryResult.available([match_1, no_match, match_2])},
        _NOW,
    )

    assert [(a.disclosure, a.matched_keywords) for a in alerts] == [
        (match_1, ["架空語乙", "架空語甲"]),
        (match_2, ["架空語丙"]),
    ]


# --- E. handler(検知と通知を実物でつなぐ) -------------------------------------------


class _FrozenDatetime(dt.datetime):
    """`dt.datetime.now()` だけを固定する(先例 test_issue_15_disclosure_identity.py)。"""

    frozen: dt.datetime = _NOW

    @classmethod
    def now(cls, tz: Any = None) -> dt.datetime:  # type: ignore[override]
        return cls.frozen if tz is None else cls.frozen.astimezone(tz)


class _FrozenDt:
    datetime = _FrozenDatetime

    def __getattr__(self, name: str) -> Any:
        return getattr(dt, name)


class _LambdaContext:
    function_name = "jstock-advisor-disclosure-check"


def _run_handler(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider: _FakeDisclosureProvider,
    portfolio: _FakePortfolio,
    line: _FakeLineClient,
    now: dt.datetime,
) -> dict[str, Any]:
    """Lambda handler を通す。代役は provider・LINE の client・保有の一覧だけ。"""
    store = tmp_path / "local_store"
    monkeypatch.setattr(_FrozenDatetime, "frozen", now)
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
        lambda **kw: DisclosureCheckService(**kw, portfolio_service=portfolio),  # type: ignore[arg-type]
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
    return handler_module.handler({}, _LambdaContext())


def test_e1_handler_sends_one_message_per_matching_disclosure_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """保有 3 銘柄(一致 2 件・一致なし・取得不能)。2 通を送り、次の実行では 0 通。"""
    doc_a = _disclosure(summary=f"合成の概要。{_KW_KO}", doc_id="edinet:S100FAKA")
    doc_b = _disclosure(summary=f"合成の概要。{_KW_OTSU}", doc_id="edinet:S100FAKB")
    provider = _FakeDisclosureProvider(
        {
            _STOCK: DisclosureQueryResult.available([doc_a, doc_b]),
            _STOCK_B: DisclosureQueryResult.available(
                [_disclosure(stock=_STOCK_B, summary="一致しない", doc_id="edinet:S100FAKD")]
            ),
            _STOCK_C: DisclosureQueryResult.unavailable(DisclosureUnavailableReason.OTHER),
        }
    )
    portfolio = _FakePortfolio(
        [
            ("owner-a", _STOCK_C, "架空銘柄C"),
            ("owner-a", _STOCK, _NAME),
            ("owner-a", _STOCK_B, "架空銘柄B"),
        ]
    )
    line = _FakeLineClient()
    # JST では 10/06 00:30(UTC では 10/05)。provider への問い合わせは JST の 10/06 - 90 =
    # 07/08(Issue #20 で - 7 日から変わった)。7 日の窓(起点 09/29)は service が絞る。
    run_1 = dt.datetime(2026, 10, 5, 15, 30, tzinfo=dt.UTC)

    result = _run_handler(monkeypatch, tmp_path, provider, portfolio, line, run_1)

    assert result == {"alerts": 2, "notified": 2}
    assert provider.queries == [
        (_STOCK_C, dt.date(2026, 7, 8)),
        (_STOCK, dt.date(2026, 7, 8)),
        (_STOCK_B, dt.date(2026, 7, 8)),
    ]
    assert line.sent == [
        "\n".join(
            [
                "【重要開示検知】0000 架空銘柄A",
                f"検出キーワード: {expected_kw}",
                "開示タイトル: 臨時報告書",
                f"概要: {summary}",
                _ACTION_LINE,
                "開示日時: 2026-10-06 00:00 JST",
                _DISCLAIMER_LINE,
            ]
        )
        for expected_kw, summary in [
            ("架空語甲", f"合成の概要。{_KW_KO}"),
            ("架空語乙", f"合成の概要。{_KW_OTSU}"),
        ]
    ]

    # 同じ日の後の実行: 同じ書類は送らない
    result_2 = _run_handler(monkeypatch, tmp_path, provider, portfolio, line, _LATER)

    assert result_2 == {"alerts": 2, "notified": 0}
    assert len(line.sent) == 2
