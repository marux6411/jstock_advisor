"""横断整合性レビュー対応(2026-08、指摘10)の横断Invariantテスト。

個別の指摘ごとの単体テストとは別に、以下2系統の「連鎖全体」が矛盾なく
一貫していることをこのファイルでまとめて検証する。

A) RecommendationType → user-action(is_full_sell_like/is_sell_like/
   is_critical_risk) → NotificationCategory(resolve_notification_category) →
   formatter-label(recommendation_adapter) → batch-summary-category
   (holdings_watchlist_handlerの4分類集計) → cross-pipeline-priority
   (notification_priority_for_recommendation) → actionable/non-actionable
   (resolve_notification_intent_for_recommendation()、送信可否の唯一の正本) の
   一貫性。かつて存在した_NON_ACTIONABLE_CATEGORIES(カテゴリ単位のfrozenset)は
   WATCH categoryがATTENTION(送信対象)とINTERNAL_ONLY(非送信)の両方になり得る
   ことを表現できず、送信可否の正本が2つあるように見える不整合の原因になっていた
   ため削除した(再コードレビュー対応2026-08、指摘3)。

B) WatchlistJobType → resolve_watchlist_job_type() → Dispatcher/Worker/
   Finalizer(rotation commitゲート)の各分岐が一貫しており、未知値に対して
   全経路でfail-closed(暗黙のelse-fallbackが無い)であること。
"""

from __future__ import annotations

import datetime as dt
import importlib
import inspect
import pkgutil
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

import pytest

from jstock_advisor import lambda_handlers
from jstock_advisor.domain.entities.enums import (
    CRITICAL_RISK_RECOMMENDATION_TYPES,
    FULL_SELL_RECOMMENDATION_TYPES,
    SELL_LIKE_RECOMMENDATION_TYPES,
    ConfidenceLevel,
    DividendValidationStatus,
    EarningsDateStatus,
    EvidenceCoverageStatus,
    NotificationCategory,
    NotificationIntent,
    RecommendationType,
    RecordDateUnknownReason,
    is_critical_risk,
    is_full_sell_like,
)
from jstock_advisor.domain.entities.recommendation import Recommendation
from jstock_advisor.domain.notification.notification_category import resolve_notification_category
from jstock_advisor.infrastructure.aws.batch_tracker import (
    JOB_TYPE_NEW_CANDIDATE_SCREENING,
    JOB_TYPE_WATCHLIST_MAINTENANCE,
    UnknownWatchlistJobTypeError,
    WatchlistJobType,
    resolve_watchlist_job_type,
)
from jstock_advisor.infrastructure.edinet.types import EdinetFailureReason, EdinetFetchStatus
from jstock_advisor.lambda_handlers import _finalize_recovery
from jstock_advisor.services import watchlist_batch_finalizer
from jstock_advisor.services.line_notification_service import (
    notification_priority_for_recommendation,
    resolve_notification_intent_for_recommendation,
)
from jstock_advisor.services.screening_data_provider import ScreeningDataStatus
from tests.factories import build_recommendation

_NOW = dt.datetime(2026, 8, 16, 8, 0, tzinfo=dt.UTC)


def _recommendation(recommendation_type: RecommendationType) -> Recommendation:
    return build_recommendation(
        recommendation_id=f"inv-{recommendation_type.value}",
        stock_code="1234",
        stock_name="テスト銘柄",
        recommended_at=_NOW,
        recommendation_type=recommendation_type,
        price_at_recommendation=Decimal("1000"),
        confidence=ConfidenceLevel.MEDIUM,
        rule_version="v1-mvp",
    )


# ===== A: RecommendationType → 分類 → 通知カテゴリ → 優先度 の一貫性 =====


@pytest.mark.parametrize("recommendation_type", list(RecommendationType))
def test_a1_every_recommendation_type_resolves_to_a_notification_category_without_error(
    recommendation_type: RecommendationType,
) -> None:
    """全RecommendationType(buy_action=None、保有銘柄経路想定)が例外なく
    いずれか1つのNotificationCategoryへ分類できること(未対応の新規メンバー
    追加による無言の分岐漏れを検知する)。"""
    category = resolve_notification_category(_recommendation(recommendation_type))
    assert category in NotificationCategory


@pytest.mark.parametrize("recommendation_type", sorted(FULL_SELL_RECOMMENDATION_TYPES))
def test_a2_full_sell_like_types_are_categorized_as_sell(
    recommendation_type: RecommendationType,
) -> None:
    """is_full_sell_like()がTrueを返す型は、resolve_notification_category()
    でもNotificationCategory.SELLへ分類される(個別本文の「全部売却検討」
    ラベルと、まとめ通知のカテゴリ分類が同じ判定ソースに揃っていること)。"""
    assert is_full_sell_like(recommendation_type) is True
    category = resolve_notification_category(_recommendation(recommendation_type))
    assert category == NotificationCategory.SELL


def test_a3_full_sell_recommendation_types_is_subset_of_sell_like_or_explicitly_handled() -> None:
    """FULL_SELL_RECOMMENDATION_TYPESの各メンバーは、SELL_LIKE_RECOMMENDATION_
    TYPESに含まれる(STRONG_SELL_CONSIDERATION)か、resolve_notification_
    category()内で個別に「全部売却検討」としてSELLへ分類される特例
    (FULL_PROFIT_TAKE)のいずれかであり、どちらの経路でも最終的にSELL
    カテゴリへ到達することを固定する。"""
    for rt in FULL_SELL_RECOMMENDATION_TYPES:
        assert rt in SELL_LIKE_RECOMMENDATION_TYPES or rt == RecommendationType.FULL_PROFIT_TAKE


@pytest.mark.parametrize("recommendation_type", sorted(CRITICAL_RISK_RECOMMENDATION_TYPES))
def test_a4_critical_risk_types_are_categorized_as_critical_risk(
    recommendation_type: RecommendationType,
) -> None:
    """is_critical_risk()がTrueを返す型は、resolve_notification_category()
    でも必ずCRITICAL_RISKへ分類される(is_critical_riskがcheck_cross_
    pipeline_priority_eligibility等で優先度比較そのものをスキップする際の
    前提と矛盾しないことを保証する)。"""
    assert is_critical_risk(recommendation_type) is True
    category = resolve_notification_category(_recommendation(recommendation_type))
    assert category == NotificationCategory.CRITICAL_RISK


@pytest.mark.parametrize("recommendation_type", list(RecommendationType))
def test_a5_internal_only_intent_never_has_positive_priority(
    recommendation_type: RecommendationType,
) -> None:
    """あるRecommendationTypeの通知意図(resolve_notification_intent_for_
    recommendation()、送信可否の唯一の正本)がINTERNAL_ONLY(LINE非送信)の場合、
    cross-pipeline優先度表では常にpriority<=0(比較対象外)であることを保証する。
    逆に優先度が正の値を持つ場合は必ずACTIONABLEかATTENTION(送信対象)である
    (=送信しないのに優先度だけは高く記録される、または送信するのに優先度比較が
    一切効かない、という矛盾が無いことの確認)。"""
    recommendation = _recommendation(recommendation_type)
    intent = resolve_notification_intent_for_recommendation(recommendation)
    priority = notification_priority_for_recommendation(recommendation)
    if intent is NotificationIntent.INTERNAL_ONLY:
        assert priority <= 0, (recommendation_type, intent, priority)


def test_a6_sell_and_partial_sell_share_the_same_priority_tier() -> None:
    """横断整合性レビュー対応2026-08指摘7の設計固定: SELLとPARTIAL_SELLは
    「本日この銘柄について売却方向の通知は済んでいる」という点で同格として
    扱うため、cross-pipeline優先度が完全に一致すること。"""
    sell_priority = notification_priority_for_recommendation(
        _recommendation(RecommendationType.SELL)
    )
    partial_priority = notification_priority_for_recommendation(
        _recommendation(RecommendationType.PARTIAL_PROFIT_TAKE)
    )
    assert sell_priority > 0
    assert sell_priority == partial_priority


def test_a7_critical_risk_priority_outranks_all_other_actionable_categories() -> None:
    """CRITICAL_RISKの優先度が、SELL/PARTIAL_SELL/BUYのいずれよりも高い
    (要求仕様の優先順位: 重大リスク＞買い到達＞売却検討・一部売却検討(同格)
    ＞買い候補、の先頭を固定する)。"""
    critical_priority = notification_priority_for_recommendation(
        _recommendation(RecommendationType.URGENT_HOLDING_REVIEW)
    )
    sell_priority = notification_priority_for_recommendation(
        _recommendation(RecommendationType.SELL)
    )
    assert critical_priority > sell_priority


# ===== B: WatchlistJobType → resolve → Dispatcher/Worker/Finalizer の一貫性 =====


@pytest.mark.parametrize("job_type", list(WatchlistJobType))
def test_b1_every_job_type_round_trips_through_resolve(job_type: WatchlistJobType) -> None:
    """WatchlistJobTypeの全メンバーが、自身の文字列値からresolve_watchlist_
    job_type()経由で過不足なく復元できること(Dispatcher/Worker双方が
    同じ変換規則を共有していることの前提)。"""
    assert resolve_watchlist_job_type(job_type.value) is job_type


def test_b2_missing_value_without_default_is_rejected_fail_closed() -> None:
    with pytest.raises(UnknownWatchlistJobTypeError):
        resolve_watchlist_job_type(None)


def test_b3_missing_value_with_default_falls_back_to_default_only() -> None:
    """defaultはraw=None(キー自体が無い)の場合のみ有効。これはDispatcherの
    EventBridge Schedule Input未指定時の後方互換専用であり、他のどの経路にも
    暗黙のfallbackを許可しない。"""
    resolved = resolve_watchlist_job_type(None, default=WatchlistJobType.NEW_CANDIDATE_SCREENING)
    assert resolved is WatchlistJobType.NEW_CANDIDATE_SCREENING


@pytest.mark.parametrize(
    "raw",
    ["", "new_candidate_screening", "NEW_CANDIDATE_SCREENING ", "TYPO", "watchlist_maintenance"],
)
def test_b4_unknown_non_none_value_is_rejected_even_with_default(raw: str) -> None:
    """defaultを指定していても、raw自体が非Noneの未知値(typo・大文字小文字
    違い・前後空白混入等)であればfail-closedで例外を送出する(「未知値は
    defaultへ暗黙にフォールバックする」という抜け道が無いことを保証する)。
    これがDispatcher側でrotation commit・SQS投入等いかなる副作用の前にも
    確実に処理を止める根拠になっている。"""
    with pytest.raises(UnknownWatchlistJobTypeError):
        resolve_watchlist_job_type(raw, default=WatchlistJobType.NEW_CANDIDATE_SCREENING)


def test_b5_legacy_aliases_point_to_the_same_enum_members() -> None:
    """JOB_TYPE_*エイリアスは新設のWatchlistJobTypeメンバーそのものを指す
    (再定義された別の文字列ではない)。既存コード中の`job_type ==
    JOB_TYPE_NEW_CANDIDATE_SCREENING`という比較がenumメンバー同士の比較で
    あり続けることを保証する。"""
    assert JOB_TYPE_NEW_CANDIDATE_SCREENING is WatchlistJobType.NEW_CANDIDATE_SCREENING
    assert JOB_TYPE_WATCHLIST_MAINTENANCE is WatchlistJobType.WATCHLIST_MAINTENANCE


def test_b6_rotation_commit_gate_only_admits_new_candidate_screening() -> None:
    """_maybe_commit_rotation()(finalizeの唯一のrotation commit入口)は、
    job_type=="NEW_CANDIDATE_SCREENING"以外では、records/DynamoDB等の
    副作用に一切触れず即座にno-opで返る(計画Part A-9の防御的ガード)。
    WatchlistJobTypeの全メンバーについて、NEW_CANDIDATE_SCREENING以外は
    安全にno-opであることを直接確認する。"""
    for job_type in WatchlistJobType:
        if job_type == WatchlistJobType.NEW_CANDIDATE_SCREENING:
            continue
        # recordsに意図的に不正な値(None)を渡す。もしゲートを通過して
        # records を参照する経路があれば、ここで例外になり検知できる。
        result = watchlist_batch_finalizer._maybe_commit_rotation(
            "batch-invariant-test", {"job_type": job_type.value}, None, _NOW
        )
        assert result is None


# =============================================================================
# C) Issue #85 Phase B2 / Group 1: semantic status family inventory
#
# 過去バグ(BP-01 Missing value semantics)の共通根は
# 「**取得できなかった**」と「**調べた結果、値が無かった**」を同じ表現へ潰すこと。
# 本コードベースはこれを domain ごとに **別々の enum** で表現している
# (#55 利回り / #59 provider例外 / #53 EDINET / #75 平均取得単価)。
#
# ここでは個々の domain 単体テストを複製せず、
# **「この enum family 全体が semantic role を持ち続けること」** を横断で固定する。
#
# 重要: すべての enum が同じメンバー名を持つべき、という一般化はしない。
# 名称は domain ごとに違ってよい。見るのは **role が別メンバーとして残っているか**。
# =============================================================================


class _SemanticRole(StrEnum):
    """欠測 semantics の役割。domain 間で名称は違っても役割は共通。"""

    #: 値が取得でき、判定に使える。
    PRESENT = "PRESENT"
    #: 調べた結果、値が無い/該当しない。**判定として妥当な欠測**。
    ABSENT_KNOWN = "ABSENT_KNOWN"
    #: そもそも調べられなかった / 判定できない。**欠測へ潰してはいけない**。
    UNDETERMINED = "UNDETERMINED"


@dataclass(frozen=True)
class _SemanticFamily:
    """semantic role → その domain での enum メンバー名。"""

    enum_type: type[StrEnum]
    roles: dict[_SemanticRole, tuple[str, ...]]
    origin_issue: str


#: 「値あり / 値が無い / 判定できない」を表現する enum の台帳。
#: **新しい semantic status enum を追加したらここへも登録すること。**
_SEMANTIC_FAMILIES: tuple[_SemanticFamily, ...] = (
    _SemanticFamily(
        EdinetFetchStatus,
        {
            _SemanticRole.PRESENT: ("SUCCESS_WITH_DOCUMENTS",),
            _SemanticRole.ABSENT_KNOWN: ("SUCCESS_EMPTY",),
            _SemanticRole.UNDETERMINED: ("FETCH_FAILED",),
        },
        "#53",
    ),
    _SemanticFamily(
        ScreeningDataStatus,
        {
            _SemanticRole.PRESENT: ("OK",),
            _SemanticRole.ABSENT_KNOWN: ("NOT_FOUND",),
            _SemanticRole.UNDETERMINED: ("DATA_ERROR",),
        },
        "#59",
    ),
    _SemanticFamily(
        EvidenceCoverageStatus,
        {
            _SemanticRole.PRESENT: ("EVALUATED",),
            _SemanticRole.ABSENT_KNOWN: ("NOT_APPLICABLE",),
            _SemanticRole.UNDETERMINED: ("NOT_EVALUATED",),
        },
        "#55",
    ),
    _SemanticFamily(
        EarningsDateStatus,
        {
            _SemanticRole.PRESENT: ("CONFIRMED",),
            _SemanticRole.ABSENT_KNOWN: ("STALE_PAST_DATE",),
            _SemanticRole.UNDETERMINED: ("UNAVAILABLE",),
        },
        "#53",
    ),
    _SemanticFamily(
        DividendValidationStatus,
        {
            _SemanticRole.PRESENT: ("VALIDATED",),
            _SemanticRole.ABSENT_KNOWN: ("NOT_YET_VALIDATABLE",),
            _SemanticRole.UNDETERMINED: ("SECONDARY_UNAVAILABLE",),
        },
        "#59",
    ),
    _SemanticFamily(
        RecordDateUnknownReason,
        {
            _SemanticRole.ABSENT_KNOWN: ("NOT_APPLICABLE",),
            _SemanticRole.UNDETERMINED: (
                "SOURCE_NOT_FOUND",
                "PARSE_ERROR",
                "CORPORATE_ACTION_UNRESOLVED",
                "DATA_PROVIDER_MISSING",
            ),
        },
        "#59",
    ),
)


def _family_ids() -> list[str]:
    return [family.enum_type.__name__ for family in _SEMANTIC_FAMILIES]


@pytest.mark.parametrize("family", _SEMANTIC_FAMILIES, ids=_family_ids())
def test_c1_declared_members_exist_in_the_enum(family: _SemanticFamily) -> None:
    """台帳に書いたメンバーが実際に enum へ存在すること(メンバー削除・改名の検知)。"""
    actual = {member.name for member in family.enum_type}
    declared = {name for names in family.roles.values() for name in names}

    missing = sorted(declared - actual)
    assert not missing, (
        f"{family.enum_type.__name__}({family.origin_issue})から semantic メンバーが"
        f"消えている: {missing}。欠測 semantics の区別が失われていないか確認すること"
    )


@pytest.mark.parametrize("family", _SEMANTIC_FAMILIES, ids=_family_ids())
def test_c2_absent_and_undetermined_are_distinct_members(family: _SemanticFamily) -> None:
    """**「値が無い」と「判定できない」が別メンバーであること**(BP-01 の中核)。

    片方を他方へ統合すると、取得失敗が欠測として扱われる過去バグが再発する。
    """
    absent = set(family.roles.get(_SemanticRole.ABSENT_KNOWN, ()))
    undetermined = set(family.roles.get(_SemanticRole.UNDETERMINED, ()))

    assert absent, f"{family.enum_type.__name__}: ABSENT_KNOWN 役が未宣言"
    assert undetermined, f"{family.enum_type.__name__}: UNDETERMINED 役が未宣言"
    overlap = sorted(absent & undetermined)
    assert not overlap, (
        f"{family.enum_type.__name__}({family.origin_issue}): "
        f"「値が無い」と「判定できない」が同一メンバーへ統合されている: {overlap}"
    )


@pytest.mark.parametrize("family", _SEMANTIC_FAMILIES, ids=_family_ids())
def test_c3_every_enum_member_is_classified(family: _SemanticFamily) -> None:
    """enum へメンバーを追加したら台帳へも分類すること(inventory の完全性)。

    未分類のまま増えると、その値がどの semantic role なのか不明のまま
    consumer 側で暗黙に「欠測」へ寄せられる余地が生まれる。
    """
    actual = {member.name for member in family.enum_type}
    declared = {name for names in family.roles.values() for name in names}

    unclassified = sorted(actual - declared)
    assert not unclassified, (
        f"{family.enum_type.__name__} へ追加されたメンバーが semantic role へ"
        f"分類されていない: {unclassified}"
    )


def test_c4_no_single_member_covers_both_success_and_failure() -> None:
    """PRESENT と UNDETERMINED が同一メンバーで表現されていないこと(全 family)。"""
    collisions: list[str] = []
    for family in _SEMANTIC_FAMILIES:
        present = set(family.roles.get(_SemanticRole.PRESENT, ()))
        undetermined = set(family.roles.get(_SemanticRole.UNDETERMINED, ()))
        if present & undetermined:
            collisions.append(f"{family.enum_type.__name__}: {sorted(present & undetermined)}")
    assert not collisions, f"成功と判定不能が同一メンバーで表現されている: {collisions}"


def test_c5_edinet_success_empty_is_not_a_failure_reason() -> None:
    """#53 の中核契約: SUCCESS_EMPTY(0件)は FETCH_FAILED と別状態であること。

    `EdinetFailureReason` は FETCH_FAILED の内訳であり、
    SUCCESS_EMPTY の理由コードが混入していないことを確認する。
    """
    failure_reasons = {member.name for member in EdinetFailureReason}

    assert "SUCCESS_EMPTY" not in failure_reasons
    assert EdinetFetchStatus.SUCCESS_EMPTY is not EdinetFetchStatus.FETCH_FAILED
    assert EdinetFetchStatus.SUCCESS_EMPTY.value != EdinetFetchStatus.FETCH_FAILED.value


def test_c6_semantic_family_inventory_is_not_empty() -> None:
    """台帳自体が空になっていないこと(テストの空回りを防ぐ)。"""
    assert len(_SEMANTIC_FAMILIES) >= 6
    assert len(set(_family_ids())) == len(_SEMANTIC_FAMILIES), "同じ enum が重複登録されている"


# =============================================================================
# D) Issue #85 Phase B3: execution context propagation inventory(BP-02)
#
# 過去バグ(#56 job_type 伝播漏れ / #105 VALIDATION 永続化漏れ)の共通根は
# 「**呼び出し側が context を渡し忘れても、既定値のまま黙って本番動作へ倒れる**」こと。
#
# 本 Group が固定するのは **inventory / completeness 層のみ** である。
# 「全 handler が execution_mode を解決すること」という behavioral invariant は
# **対応しない handler があるので追加しない**(watchlist 系 4 handler〔#286〕と
# 評価・レビュー系 4 handler〔#287〕は、対応ではなく明示的な拒否を選んだ)。
# (F-B3 = trade_detection_confirmed の fail-open は Issue #211 で解消済み。
#  解消後の契約は test_d7_trade_detection_confirmed_is_fail_closed が固定する。
#  F-B4 = watchlist 系 4 handler の黙殺は Issue #286 で解消済み。**対応**ではなく
#  **明示的な拒否**(REJECTS_EXPLICITLY)を選んだ。解消後の契約は
#  test_d7_watchlist_handlers_reject_execution_mode が固定する。
#  F-B9 = 評価・レビュー系 4 handler の黙殺は Issue #287 で解消済み。同じく
#  明示的な拒否(REJECTS_EXPLICITLY)を選んだ。台帳との対応づけは同じ
#  test_d7_watchlist_handlers_reject_execution_mode が固定し、振る舞いは
#  test_issue_287_review_execution_mode.py が固定する。)
# ここでは代わりに、
#
#   - Lambda handler を **機械的に列挙**し、
#   - 各 handler × contract dimension を**必ず分類**させ、
#   - 分類漏れ(= handler 追加時の見逃し)を CI FAIL にし、
#   - 既知の契約違反を **KNOWN_GAP + related_issue + finding_id** で追跡可能に残す
#
# ことで、#70 が解消されるまでの間も欠陥が**見えなくならない**ようにする。
#
# 1 handler = 1 status へ粗く潰さず、**dimension ごとに**分類する
# (例: buy は execution_mode を伝播するが trade_detection_confirmed は fail-open)。
# =============================================================================


class _Dimension(StrEnum):
    """context contract の観点。handler ごとに独立して評価する。"""

    EXECUTION_MODE = "execution_mode"
    NOTIFICATION_MODE = "notification_mode"
    TRADE_DETECTION_CONFIRMED = "trade_detection_confirmed"
    JOB_TYPE = "job_type"


class _ContractStatus(StrEnum):
    #: context を解決し、必要な子処理へ同じ意味を伝播する。
    PROPAGATES = "PROPAGATES"
    #: その dimension をサポートしないが、渡されたら黙殺せず明示的に fail-close する。
    REJECTS_EXPLICITLY = "REJECTS_EXPLICITLY"
    #: そもそもこの dimension の契約対象外(理由必須)。
    NOT_APPLICABLE = "NOT_APPLICABLE"
    #: 既知の契約違反。related_issue と finding_id が必須。
    KNOWN_GAP = "KNOWN_GAP"


@dataclass(frozen=True)
class _ContractCell:
    status: _ContractStatus
    reason: str
    related_issue: str | None = None
    finding_id: str | None = None


def _cell(
    status: _ContractStatus,
    reason: str,
    *,
    related_issue: str | None = None,
    finding_id: str | None = None,
) -> _ContractCell:
    return _ContractCell(status, reason, related_issue, finding_id)


_NA_NO_CONTEXT = "この handler は execution context を受け取る設計ではない(スケジュール起動専用)"
_NA_NOT_DISPATCHER = "子 Lambda を dispatch しないため伝播対象が無い"
_NA_NO_TRADE_DETECTION = "売買イベント検知を行わない"
_NA_NO_JOB_TYPE = "watchlist job_type を扱わない"
#: Issue #286: watchlist 系 4 handler は execution_mode / notification_mode を
#: **対応せず、渡されたら例外で止める**(黙殺しない)。VALIDATION の隔離が
#: 存在しない(検証用の watchlist テーブルも rotation cursor の抑止も無い)ため、
#: 受け付けると「検証のつもりで本番の状態を変える」ことになるからである。
_WATCHLIST_REJECTS_MODE = (
    "Issue #286: VALIDATION の隔離が存在しないため対応せず、"
    "reject_execution_mode() が指定を検出して例外で止める"
)

#: Issue #287(#70 F-B9): 評価・レビュー系 4 handler も execution_mode / notification_mode を
#: **対応せず、渡されたら例外で止める**(黙殺しない)。これらの処理には検証モードで副作用を
#: 隔離する仕組みが無く(評価結果・監査ログの書き込み、週次レビューの LINE 送信・GitHub Issue 起票)、
#: 受け付けると「検証のつもりで本番を実行する」ことになるからである(USER 決定 A)。
_REVIEW_REJECTS_MODE = (
    "Issue #287: VALIDATION の隔離が存在しないため対応せず、"
    "reject_execution_mode() が指定を検出して例外で止める"
)

#: 資金入替の観測 P(#604 P-b4 A1)も、execution_mode / notification_mode を読まない。
#: review 系と同じ `reject_execution_mode()` で、渡されたら黙殺せず例外で止める
_ROTATION_OBSERVATION_REJECTS_MODE = (
    "#604 P-b4 A1: P は execution_mode / notification_mode を読まない(隔離が無い)ため、"
    "reject_execution_mode() が指定を検出して例外で止める"
)

#: handler × dimension の契約台帳。
#: **lambda_handlers へ handler module を追加したらここへも登録しないと CI が落ちる。**
_CONTEXT_CONTRACT_MATRIX: dict[str, dict[_Dimension, _ContractCell]] = {
    "buy_candidates_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.PROPAGATES,
            "resolve_execution_context() で解決し、子 payload へ execution_mode を渡す",
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.PROPAGATES, "VALIDATION 時のみ子 payload へ notification_mode を渡す"
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.PROPAGATES,
            "親が実値を渡し、子は欠落時 False(fail-close)で受ける(Issue #211 で解消)",
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "holdings_watchlist_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.PROPAGATES, "buy と同じく解決し子 payload へ渡す"
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.PROPAGATES, "VALIDATION 時のみ子 payload へ notification_mode を渡す"
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.PROPAGATES,
            "親が実値を渡し、子は欠落時 False(fail-close)で受ける(Issue #211 で解消)",
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "buy_candidate_worker_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #533: resolve_execution_context()でSQS message bodyから解決し、"
            "buy_candidates_handlerのtask=='buy_candidate'分岐と同じ規約で"
            "repository/line_clientを切り替える",
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #533: bodyのnotification_modeをresolve_execution_context()経由で解決する"
            "(親のchild_payload構築時と同じ規約)",
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #533: bodyのtrade_detection_confirmedをそのまま受け取る。"
            "欠落時False(fail-close。Issue #211と同じ規約)",
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "holdings_watchlist_worker_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #533: buy_candidate_worker_handlerと同じくresolve_execution_context()"
            "でbodyから解決する",
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #533: bodyのnotification_modeをresolve_execution_context()経由で解決する"
            "(親のchild_payload構築時と同じ規約)",
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #533: bodyのtrade_detection_confirmedをそのまま受け取る。"
            "欠落時False(fail-close。Issue #211と同じ規約)",
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "watchlist_dispatcher_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #56: SQS body へ job_type を載せ、未知値は fail-close する",
        ),
    },
    "watchlist_worker_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(
            _ContractStatus.PROPAGATES, "Issue #56: job_type で finalizer を分岐する"
        ),
    },
    "watchlist_terminal_failure_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #56: SQS body の job_type で finalizer を分岐し、未知値は fail-close",
        ),
    },
    "watchlist_batch_reconciler_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY,
            _WATCHLIST_REJECTS_MODE,
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #56: RUNNING 救済で batch record の job_type により分岐する",
        ),
    },
    "disclosure_check_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #109: handler 冒頭で resolve_execution_context(event) を解決する"
            "(未知・不正な mode は黙殺せず例外)",
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.PROPAGATES,
            "Issue #109: LineNotificationService へ execution_context を注入し、"
            "DRY_RUN の外部 push 抑止・NotificationLog / Claim 抑止を効かせる",
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "evaluation_handler": {
        _Dimension.EXECUTION_MODE: _cell(_ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    # Issue #53: 定点評価の worker・終端の失敗の handler(SQS の trigger)。親と同じ扱い
    "evaluation_worker_handler": {
        _Dimension.EXECUTION_MODE: _cell(_ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "evaluation_terminal_failure_handler": {
        _Dimension.EXECUTION_MODE: _cell(_ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "line_webhook_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.NOT_APPLICABLE,
            "API Gateway 経由のユーザー操作入口であり、スケジュール実行の mode 概念を持たない",
        ),
        _Dimension.NOTIFICATION_MODE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NOT_DISPATCHER),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "weekly_review_handler": {
        _Dimension.EXECUTION_MODE: _cell(_ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "monthly_review_handler": {
        _Dimension.EXECUTION_MODE: _cell(_ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    "quarterly_review_handler": {
        _Dimension.EXECUTION_MODE: _cell(_ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _REVIEW_REJECTS_MODE
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    # #604 P-b4 A1: 資金入替の観測 P(読取専用 + AuditLog へ日の集計 1 件。mode は設定ファイル)
    "rotation_observation_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _ROTATION_OBSERVATION_REJECTS_MODE
        ),
        _Dimension.NOTIFICATION_MODE: _cell(
            _ContractStatus.REJECTS_EXPLICITLY, _ROTATION_OBSERVATION_REJECTS_MODE
        ),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
    # Issue #503(#132 X-4): CloudWatch Alarm → SNS → LINE の中継 Lambda。
    # スケジュール実行でも子 Lambda への dispatch でもなく、execution_mode /
    # notification_mode / trade_detection / job_type のいずれの概念も持たない。
    "incident_notifier_handler": {
        _Dimension.EXECUTION_MODE: _cell(
            _ContractStatus.NOT_APPLICABLE,
            "SNS(CloudWatch Alarm)経由の中継 Lambda であり、スケジュール実行の mode 概念を持たない",
        ),
        _Dimension.NOTIFICATION_MODE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NOT_DISPATCHER),
        _Dimension.TRADE_DETECTION_CONFIRMED: _cell(
            _ContractStatus.NOT_APPLICABLE, _NA_NO_TRADE_DETECTION
        ),
        _Dimension.JOB_TYPE: _cell(_ContractStatus.NOT_APPLICABLE, _NA_NO_JOB_TYPE),
    },
}


def _discover_handler_modules() -> list[str]:
    """`lambda_handlers` package から Lambda entry point を機械的に列挙する。

    `_` 始まりの内部モジュール(`_fanout` / `_execution_mode` 等)は entry point では
    ないため除外し、`handler(event, context)` を公開しているものだけを対象にする。
    """
    discovered: list[str] = []
    for module_info in pkgutil.iter_modules(lambda_handlers.__path__):
        name = module_info.name
        if name.startswith("_"):
            continue
        module = importlib.import_module(f"{lambda_handlers.__name__}.{name}")
        if callable(getattr(module, "handler", None)):
            discovered.append(name)
    return sorted(discovered)


def test_d1_handler_discovery_is_not_empty() -> None:
    """discovery 自体が空回りしていないこと(台帳が常に空で通るのを防ぐ)。"""
    discovered = _discover_handler_modules()

    assert len(discovered) >= 10, f"Lambda handler の機械列挙に失敗している: {discovered}"
    assert "buy_candidates_handler" in discovered
    assert "watchlist_dispatcher_handler" in discovered


def test_d2_every_discovered_handler_is_registered() -> None:
    """**新しい Lambda handler を足したら台帳へも登録すること**(見逃し防止)。"""
    discovered = set(_discover_handler_modules())
    registered = set(_CONTEXT_CONTRACT_MATRIX)

    unregistered = sorted(discovered - registered)
    assert not unregistered, (
        f"Lambda handler が追加されたが context contract が分類されていない: {unregistered}。"
        "_CONTEXT_CONTRACT_MATRIX へ PROPAGATES / REJECTS_EXPLICITLY / "
        "NOT_APPLICABLE / KNOWN_GAP のいずれかで登録すること"
    )


def test_d3_no_ghost_handler_in_inventory() -> None:
    """存在しない handler が台帳へ残っていないこと(削除・改名の検知)。"""
    discovered = set(_discover_handler_modules())
    registered = set(_CONTEXT_CONTRACT_MATRIX)

    ghosts = sorted(registered - discovered)
    assert not ghosts, f"lambda_handlers に存在しない handler が台帳に残っている: {ghosts}"


@pytest.mark.parametrize("handler_name", sorted(_CONTEXT_CONTRACT_MATRIX))
def test_d4_every_dimension_is_classified(handler_name: str) -> None:
    """handler ごとに **全 dimension** が分類されていること。

    1 handler = 1 status へ粗く潰さず、観点ごとに評価させる。
    """
    cells = _CONTEXT_CONTRACT_MATRIX[handler_name]

    missing = sorted(d.value for d in _Dimension if d not in cells)
    assert not missing, f"{handler_name}: 未分類の contract dimension: {missing}"


@pytest.mark.parametrize("handler_name", sorted(_CONTEXT_CONTRACT_MATRIX))
def test_d5_known_gaps_carry_issue_and_finding(handler_name: str) -> None:
    """KNOWN_GAP は **related_issue と finding_id を必ず持つ**こと。

    理由なし除外・"legacy" だけの除外を構造的に禁止する。
    """
    untracked: list[str] = []
    for dimension, cell in _CONTEXT_CONTRACT_MATRIX[handler_name].items():
        if cell.status is not _ContractStatus.KNOWN_GAP:
            continue
        if not (cell.related_issue or "").startswith("#") or not cell.finding_id:
            untracked.append(dimension.value)
    assert not untracked, (
        f"{handler_name}: KNOWN_GAP に related_issue(#NN)/ finding_id が無い: {untracked}"
    )


@pytest.mark.parametrize("handler_name", sorted(_CONTEXT_CONTRACT_MATRIX))
def test_d6_every_cell_has_a_reason(handler_name: str) -> None:
    """全 cell が理由を持つこと(特に NOT_APPLICABLE は理由必須)。"""
    empty = sorted(
        dimension.value
        for dimension, cell in _CONTEXT_CONTRACT_MATRIX[handler_name].items()
        if not cell.reason.strip()
    )
    assert not empty, f"{handler_name}: 分類理由が空: {empty}"


def test_d7_issue_70_findings_are_tracked_in_the_inventory() -> None:
    """#70 由来の KNOWN_GAP が台帳へ**戻っていない**こと。

    設計意図は「gap の放置」と「修正の取りこぼし」を両方検知することである。
    #70 の finding は 2026-09-08 時点でいずれも解消済みのため、判定は
    「まだ残っているか」から「戻っていないか」へ反転している。

    ★ F-B3(trade_detection_confirmed の fail-open)= **Issue #211 で解消**。
      buy / holdings の 2 cell は KNOWN_GAP -> PROPAGATES。
    ★ F-B4(watchlist 系 4 handler の execution_mode 黙殺)= **Issue #286 で解消**。
      8 cell(4 handler × execution_mode / notification_mode)は
      KNOWN_GAP -> **REJECTS_EXPLICITLY**。対応ではなく明示的な拒否を選んだ
      (watchlist には VALIDATION の隔離が無く、受け付けると検証のつもりで
      本番の watchlist と rotation cursor を変えてしまうため)。

    どちらも解消後の契約そのものは別のテストが固定するため、台帳の cell を
    書き換えるだけで「直したことにする」ことはできない。
    """
    tracked: dict[str, list[str]] = {}
    for handler_name, cells in _CONTEXT_CONTRACT_MATRIX.items():
        for dimension, cell in cells.items():
            if cell.status is _ContractStatus.KNOWN_GAP and cell.related_issue == "#70":
                tracked.setdefault(cell.finding_id or "", []).append(
                    f"{handler_name}.{dimension.value}"
                )

    assert "F-B3" not in tracked, (
        "F-B3 は Issue #211 で解消済み。KNOWN_GAP として台帳へ戻さないこと"
    )
    assert "F-B4" not in tracked, (
        "F-B4 は Issue #286 で解消済み(REJECTS_EXPLICITLY)。KNOWN_GAP として台帳へ戻さないこと"
    )
    assert "F-B9" not in tracked, (
        "F-B9 は Issue #287 で解消済み(REJECTS_EXPLICITLY)。KNOWN_GAP として台帳へ戻さないこと"
    )
    assert not tracked, f"#70 由来の KNOWN_GAP が残っている: {sorted(tracked)}"


def test_d7_watchlist_handlers_reject_execution_mode() -> None:
    """★ 台帳が REJECTS_EXPLICITLY と主張する内容を、実際のソースで裏づける(#286 / #287)。

    台帳の cell を書き換えるだけでは「直したことにする」ことができてしまう。
    そこで 4 handler が実際に拒否関数を呼んでいることをソースから確かめる。

    ★ ここで見るのは**台帳と実装の対応づけ**だけである。例外の型・対象キー・
      空 event が素通りすることは test_issue_286_watchlist_execution_mode.py が
      振る舞いとして固定する。
    """
    for module_name in (
        "watchlist_dispatcher_handler",
        "watchlist_worker_handler",
        "watchlist_terminal_failure_handler",
        "watchlist_batch_reconciler_handler",
        # Issue #287(F-B9): 評価・レビュー系 4 handler
        "evaluation_handler",
        # Issue #53: 定点評価の worker・終端の失敗の handler
        "evaluation_worker_handler",
        "evaluation_terminal_failure_handler",
        "weekly_review_handler",
        "monthly_review_handler",
        "quarterly_review_handler",
    ):
        module = importlib.import_module(f"jstock_advisor.lambda_handlers.{module_name}")
        source = Path(inspect.getfile(module)).read_text(encoding="utf-8")
        assert "reject_execution_mode(event" in source, (
            f"{module_name}: reject_execution_mode() を呼んでいない。"
            "台帳の REJECTS_EXPLICITLY が実装と食い違っている(#286)"
        )
        cell = _CONTEXT_CONTRACT_MATRIX[module_name][_Dimension.EXECUTION_MODE]
        assert cell.status is _ContractStatus.REJECTS_EXPLICITLY
        notification_cell = _CONTEXT_CONTRACT_MATRIX[module_name][_Dimension.NOTIFICATION_MODE]
        assert notification_cell.status is _ContractStatus.REJECTS_EXPLICITLY


def test_d8_issue_56_job_type_contract_is_recorded_as_green() -> None:
    """#56(job_type routing)は修正済みなので PROPAGATES として台帳に載ること。

    個別の回帰は `test_watchlist_job_type_routing.py` が担当するため
    ここでは**分類のみ**を確認し、behavioral な重複追加はしない。
    """
    watchlist_handlers = [
        name for name in _CONTEXT_CONTRACT_MATRIX if name.startswith("watchlist_")
    ]
    assert len(watchlist_handlers) == 4

    for name in watchlist_handlers:
        cell = _CONTEXT_CONTRACT_MATRIX[name][_Dimension.JOB_TYPE]
        assert cell.status is _ContractStatus.PROPAGATES, f"{name}: job_type が PROPAGATES でない"


def test_d9_status_and_tracking_fields_are_consistent() -> None:
    """KNOWN_GAP 以外が related_issue / finding_id を持たないこと。

    「PROPAGATES なのに Issue 参照が残っている」ような、
    修正後の更新漏れを示す矛盾状態を検知する。
    """
    inconsistent: list[str] = []
    for handler_name, cells in _CONTEXT_CONTRACT_MATRIX.items():
        for dimension, cell in cells.items():
            if cell.status is _ContractStatus.KNOWN_GAP:
                continue
            if cell.related_issue or cell.finding_id:
                inconsistent.append(f"{handler_name}.{dimension.value}({cell.status.value})")
    assert not inconsistent, (
        f"KNOWN_GAP 以外に related_issue / finding_id が残っている: {inconsistent}。"
        "修正後に status だけ更新して追跡情報を消し忘れていないか確認すること"
    )


def test_d10_inventory_covers_every_dimension_at_least_once() -> None:
    """全 dimension が少なくとも1 handler で実質的に評価されていること。

    dimension を足したのに全 handler で NOT_APPLICABLE、という空振りを防ぐ。
    """
    meaningful = {
        dimension
        for cells in _CONTEXT_CONTRACT_MATRIX.values()
        for dimension, cell in cells.items()
        if cell.status is not _ContractStatus.NOT_APPLICABLE
    }

    missing = sorted(d.value for d in _Dimension if d not in meaningful)
    assert not missing, f"どの handler でも実質評価されていない dimension: {missing}"


def test_d7_trade_detection_confirmed_is_fail_closed() -> None:
    """★ 台帳が PROPAGATES と主張する内容を、実際のソースで裏づける(Issue #211)。

    台帳の cell を書き換えるだけでは「直したことにする」ことができてしまう。
    そこで、解消の根拠となる 2 つの事実をソースから機械的に確かめる。

      1  子 handler の既定値が fail-close(False)であること
      2  生産側(finalize-only recovery の payload)がキーを必ず載せること

    どちらかが戻れば、台帳の PROPAGATES は嘘になるためここで落ちる。
    """
    for module in ("buy_candidates_handler", "holdings_watchlist_handler"):
        source = Path(
            inspect.getfile(importlib.import_module(f"jstock_advisor.lambda_handlers.{module}"))
        ).read_text(encoding="utf-8")
        assert 'event.get("trade_detection_confirmed", False)' in source, (
            f"{module}: 既定値が fail-close(False)でない。"
            "既定 True へ戻すと payload 欠落時に通知抑止が効かなくなる(#70 F-B3)"
        )
        assert 'event.get("trade_detection_confirmed", True)' not in source, (
            f"{module}: 既定 True の読み取りが残っている"
        )

    recovery_source = Path(inspect.getfile(_finalize_recovery)).read_text(encoding="utf-8")
    assert '"trade_detection_confirmed": False' in recovery_source, (
        "finalize-only payload が trade_detection_confirmed を載せていない。"
        "省略して呼び出し先の既定に委ねると、既定が変わったとき意味が黙って反転する"
    )
