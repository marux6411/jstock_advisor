"""Issue #501(#132 X-2): 本番ジョブの異常を LINE へ知らせる「異常 1 通」の本文を組み立てる。

**純粋な関数と型だけ**である。ネットワーク・ファイル・AWS・永続化に触れない(送信・接続は
#503 = X-4 の責務)。既存の通知の判定・文面・送信経路を変更しない(新規 module の追加のみ)。

本文は **allowlist(#132 H-30)を不変条件**とする。出してよいのは、job の利用者向けの名称・
時刻・件数・日数・真偽値だけである。次は本文に現れない(現れない**構造**にしてある)。

    識別子 / 銘柄 / 所有者 / stack trace / exception message / ARN / account ID / request ID /
    DynamoDB key / 内部パス / secret / 個人情報 / 保有株数 / 取得価格 / 内部の関数名・job 名

どう締めているか:

    ・自由な文字列を受け取らない。`IncidentNotice` は、`IncidentJob`(列挙。値は利用者向けの名称)・
      時刻・件数・日数・真偽値だけを、型と値の検査つきで受け取る(`bool` を件数として通さない等)。
    ・内部の関数名・job 名は `resolve_incident_job()` で列挙へ引くためだけに使い、**返り値にも
      本文にも残らない**。対応表に無い名前は、汎用の名称(`IncidentJob.OTHER`)へ落ちる。
    ・本文は固定の文型(`_HEADLINE` + 対象 + 発生時刻 + 任意の件数・回数・日数・継続中)だけで
      組み立てる。

時刻は JST の「時:分」で表示する(内部の日時は UTC のまま渡す。`domain/jst.py`)。現在時刻は
内部で取得しない(呼び出し側が `occurred_at` を渡す)。

例(Issue #29。USER 決定 = 案 2):

    ⚠️ 本番処理でエラーが発生しました。詳しい内容はシステムのログに残っています。
    対象: 買い候補チェック
    発生時刻: 08:03
    同じエラーの通知: 3回目(初回 11/4)
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum

from jstock_advisor.domain.jst import require_timezone_aware, to_jst
from jstock_advisor.domain.notification.incident_signal import FailureClass

# UNHANDLED_FAILURE用。HANDLED_FAILURE用は_HANDLED_HEADLINE。
# Issue #29(USER 決定 = 案 2): 以前の後半「システム側で調査情報を記録しました。」は GitHub Issue の
# 自動起票を含意したが、本番は起票が無効で記録はどこにも作られない。起票の有効・無効によらず
# 事実である「ログに残っています」へ替えた(各 Lambda のログ)。
_HEADLINE = "⚠️ 本番処理でエラーが発生しました。詳しい内容はシステムのログに残っています。"
# Issue #724: HANDLED_FAILUREはGitHub Issueを自動作成しないため、恒久記録を
# 示唆する文言(「システム側で調査情報を記録しました」)を含めない中立的な文面。
_HANDLED_HEADLINE = "⚠️ 本番処理の一部で問題が発生しました。"

# Lambda の関数名は、スタック名が前置される(`jstock-advisor-buy-candidates` 等)。
_STACK_PREFIX = "jstock-advisor-"


class IncidentJob(StrEnum):
    """異常の対象となる job の**利用者向けの名称**(値がそのまま本文に出る)。"""

    BUY_CANDIDATES = "買い候補チェック"
    HOLDINGS_WATCHLIST = "保有株チェック"
    DISCLOSURE_CHECK = "開示チェック"
    EVALUATION = "過去の推奨の評価"
    WATCHLIST_SCREENING = "ウォッチリスト自動追加"
    WEEKLY_REVIEW = "週次レビュー"
    MONTHLY_REVIEW = "月次レビュー"
    QUARTERLY_REVIEW = "四半期レビュー"
    LINE_WEBHOOK = "LINE の応答"
    # Issue #503: IncidentNotifierFunction自身(異常通知の中継Lambda)。自身のErrors Alarmは
    # 自己再帰を避けるため同一Topicへは接続しない(本段階では実際にはこの経路を通らない)が、
    # 対応表の網羅性テスト(全Lambda関数を列挙する)のために明示のIncidentJobを持つ。
    INCIDENT_NOTIFIER = "異常通知の中継処理"
    # Issue #349: AsyncInvokeFailureDLQは、BuyCandidatesFunction/HoldingsWatchlistFunctionの
    # 両方が非同期呼び出し失敗時の送信先として共有する(#318)。DLQへ入ったメッセージ単体からは
    # どちらの関数由来かを区別できないため、既存の2 job(買い候補チェック/保有株チェック)の
    # どちらか一方へ誤って割り当てず、専用の名称を持つ(USER決定)。
    ASYNC_INVOKE_FAILURE = "非同期実行の失敗"
    # Issue #675(HF-10): 株主優待registryの健全性チェック(買い候補・保有株の両バッチが
    # 呼ぶ共通処理)。どちらのバッチ由来かは利用者向けに区別しない(USER決定。表示名も確定済み)。
    SHAREHOLDER_BENEFIT_REGISTRY = "株主優待データの確認"
    # Issue #1003(#604 P-b4): 資金入替の観測 P(rotation-observation)の Errors Alarm の通知の対象名。
    # USER 確定(#122 …6214116489。『通知名称を「資金入替の観測」に変更。通知の発火条件、重要度、
    # 通知先は変更しない』)。それまでは対応表に無く『その他の処理』へ落ちていた。
    ROTATION_OBSERVATION = "資金入替の観測"
    # Issue #60: 対象の Dimension を持たない Alarm の通知の対象名(USER 確定。3 本とも新しい名前)。
    # 評価の予定の書き込みの失敗(Issue #52)。書いているのは日中のバッチなので、夕方の
    # 「過去の推奨の評価」そのものの異常と区別する。
    EVALUATION_SCHEDULE = "評価の予定の記録"
    # 資金配分の試験計算(Shadow)の鍵の設定の不備・鍵の異常の 2 本(同じ名前)。買い候補の
    # 判定そのものは止まっていないことを、名前で区別する。
    ALLOCATION_SHADOW = "資金配分の試験計算"
    OTHER = "その他の処理"  # 対応表に無い名前の落ち先(内部名を出さない)


# 内部の関数名(スタック名の前置を除いたもの)→ 利用者向けの名称。
# 全 Lambda 関数を網羅する(tests/unit/test_issue_501_incident_message.py が infra/template.yaml と
# 突き合わせる。関数が増えたら、ここへ足すまでテストが赤になる)。
_INTERNAL_NAME_TO_JOB: dict[str, IncidentJob] = {
    "buy-candidates": IncidentJob.BUY_CANDIDATES,
    # Issue #533(#319 Phase 2): SQS worker Lambda。dispatch経路(トグル既定false)が
    # 何であってもwatchlist-worker/watchlist-dispatcherと同様、実行内容は親と同じ
    # 「買い候補チェック」であるため同一jobへ割り当てる(専用jobは作らない)。
    "buy-candidate-worker": IncidentJob.BUY_CANDIDATES,
    "holdings-watchlist": IncidentJob.HOLDINGS_WATCHLIST,
    "holdings-watchlist-worker": IncidentJob.HOLDINGS_WATCHLIST,
    "disclosure-check": IncidentJob.DISCLOSURE_CHECK,
    "evaluation": IncidentJob.EVALUATION,
    # Issue #53: 評価を銘柄ごとの行列で処理する worker と終端の失敗の handler。実行の内容は
    # 親と同じ「過去の推奨の評価」なので、同じ job へ割り当てる(専用の job は作らない)。
    "evaluation-worker": IncidentJob.EVALUATION,
    "evaluation-terminal-failure-handler": IncidentJob.EVALUATION,
    "watchlist-dispatcher": IncidentJob.WATCHLIST_SCREENING,
    "watchlist-worker": IncidentJob.WATCHLIST_SCREENING,
    "watchlist-terminal-failure-handler": IncidentJob.WATCHLIST_SCREENING,
    "watchlist-batch-reconciler": IncidentJob.WATCHLIST_SCREENING,
    "weekly-review": IncidentJob.WEEKLY_REVIEW,
    "monthly-review": IncidentJob.MONTHLY_REVIEW,
    "quarterly-review": IncidentJob.QUARTERLY_REVIEW,
    "line-webhook": IncidentJob.LINE_WEBHOOK,
    "incident-notifier": IncidentJob.INCIDENT_NOTIFIER,
    # Issue #604 P-b4 A2 / #1003: 資金入替の観測 P。A2 では利用者向けの新しい名称を作らず
    # 『その他の処理』へ落としていた(本文に出る文言の追加は外部仕様 = USER の確認が要るため)。
    # USER が専用の名称『資金入替の観測』を確定した(#122 …6214116489)ので、専用のメンバーへ向ける。
    # Alarm の発火条件・重要度・通知先は変えない(template は変更しない)。
    "rotation-observation": IncidentJob.ROTATION_OBSERVATION,
    # Issue #675(HF-10): Lambda関数ではなく、2つのバッチが呼ぶ共通処理のため、呼び出し元に
    # 依存しない固定の内部名を持つ(USER決定)。
    "shareholder-benefit-registry": IncidentJob.SHAREHOLDER_BENEFIT_REGISTRY,
}

# Issue #349: Alarm の対象の SQS キュー名(スタック名の前置を除いたもの)→ 利用者向けの名称。
# 当初は DLQ の滞留の Alarm だけだった。Issue #59 で、DLQ ではない主の行列の Alarm の対象も足した。
# `_INTERNAL_NAME_TO_JOB` とは別の対応表にする(全 Lambda 関数を網羅する既存の網羅性テスト
# `test_every_lambda_function_in_the_template_has_an_entry` が完全一致検査のため、Lambda
# 関数ではないキュー名をそこへ混ぜると赤くなる)。
_QUEUE_NAME_TO_JOB: dict[str, IncidentJob] = {
    "watchlist-terminal-failure-dlq": IncidentJob.WATCHLIST_SCREENING,
    "buy-candidate-terminal-failure-dlq": IncidentJob.BUY_CANDIDATES,
    "holdings-watchlist-terminal-failure-dlq": IncidentJob.HOLDINGS_WATCHLIST,
    "async-invoke-failure-dlq": IncidentJob.ASYNC_INVOKE_FAILURE,
    # Issue #53: 評価の終端の失敗の handler 自身が 3 回失敗したメッセージの行き先(真の DLQ)。
    "evaluation-terminal-failure-dlq": IncidentJob.EVALUATION,
    # Issue #59: DLQ ではない。定点評価の fan-out の主の行列(Issue #53)で、最古のメッセージの
    # 経過時間の Alarm の対象。対応表に無いと『その他の処理』へ落ちていた。
    "evaluation-queue": IncidentJob.EVALUATION,
}


def resolve_incident_job(internal_name: object) -> IncidentJob:
    """内部の関数名・キュー名・job 名を、利用者向けの名称(列挙)へ引く。

    対応表に無い名前・文字列でない値は `IncidentJob.OTHER` へ落ちる(例外にしない: 異常の通知を
    組み立てる経路で、入力の不備によって通知自体が失われないようにする)。**入力の文字列は返り値へ
    残らない**(識別子・ARN・例外文が紛れ込んでいても、列挙のどれかへ引かれるか OTHER になる)。
    Lambda 関数名の対応表(`_INTERNAL_NAME_TO_JOB`)を先に見て、無ければ SQS キュー名の対応表
    (`_QUEUE_NAME_TO_JOB`。Issue #349)を見る。
    """
    if not isinstance(internal_name, str):
        return IncidentJob.OTHER
    name = internal_name.removeprefix(_STACK_PREFIX)
    if name in _INTERNAL_NAME_TO_JOB:
        return _INTERNAL_NAME_TO_JOB[name]
    return _QUEUE_NAME_TO_JOB.get(name, IncidentJob.OTHER)


# Issue #60: 対象の Dimension(関数名・キュー名)を持たない Alarm の、Alarm の名前(スタック名の
# 前置を除いたもの)→ 利用者向けの名称。Dimension で引けた job が先で、引けなかったときだけ見る。
# 網羅性は tests/unit/test_issue_60_alarm_name_job.py が infra/template.yaml と突き合わせる
# (Dimension の無い Alarm が増えたら、ここへ足すまでテストが赤になる)。
_ALARM_NAME_TO_JOB: dict[str, IncidentJob] = {
    "evaluation-schedule-write-failure": IncidentJob.EVALUATION_SCHEDULE,
    "allocation-shadow-key-config-issue": IncidentJob.ALLOCATION_SHADOW,
    "allocation-shadow-key-anomaly": IncidentJob.ALLOCATION_SHADOW,
}


def resolve_alarm_incident_job(target_name: object, alarm_name: object) -> IncidentJob:
    """Alarm 由来の異常の対象を、利用者向けの名称(列挙)へ引く(Issue #60)。

    まず Alarm の対象(関数名・キュー名。`resolve_incident_job`)で引く。引けずに
    `IncidentJob.OTHER` になったときだけ、Alarm の名前の対応表(`_ALARM_NAME_TO_JOB`)を見る。
    対応表に無い名前・文字列でない値は OTHER のまま(例外にしない)。**入力の文字列は返り値へ
    残らない**。この関数は名称を決めるだけで、fingerprint の入力(signal の job_name)は変えない。
    """
    job = resolve_incident_job(target_name)
    if job is not IncidentJob.OTHER or not isinstance(alarm_name, str):
        return job
    return _ALARM_NAME_TO_JOB.get(alarm_name.removeprefix(_STACK_PREFIX), IncidentJob.OTHER)


class IncidentContent(StrEnum):
    """HANDLED_FAILURE通知の「内容」行に出してよい、既知のreason_codeの
    利用者向け説明文(値がそのまま本文に出る)。IncidentJob/
    IncidentFailureStageと同じ設計(Issue #724)。"""

    BUY_CANDIDATES_ANALYSIS_FAILED = "銘柄分析の一部が完了しませんでした"
    # Issue #724 PR #740レビュー是正(MUST F-1由来の派生修正): 当初
    # HOLDINGS_WATCHLIST_EVALUATION_RECORD_SAVE_FAILEDと文言が完全一致して
    # おり、StrEnumの値重複によりaliasになっていた(IncidentContentの
    # 列挙から名前が1つ消える)ことを、網羅性guardの実装過程で発見し是正した。
    BUY_CANDIDATES_EVALUATION_RECORD_SAVE_FAILED = "買い候補の判定結果の記録保存に失敗しました"
    BUY_CANDIDATES_NOTIFICATION_OUTCOME_RECORD_UPDATE_FAILED = "通知結果の記録更新に失敗しました"
    HOLDINGS_WATCHLIST_PORTFOLIO_PRICE_FETCH_FAILED = (
        "保有資産見積もりに必要な株価取得の一部に失敗しました"
    )
    HOLDINGS_WATCHLIST_EVALUATION_RECORD_SAVE_FAILED = "保有銘柄の判定結果の記録保存に失敗しました"
    HOLDINGS_WATCHLIST_ANALYSIS_FAILED = "保有銘柄分析の一部が完了しませんでした"
    EVALUATION_AGGREGATE_COMMIT_FAILED = "評価結果の集計確定に失敗しました"
    EVALUATION_AUDIT_PERSIST_FAILED = "評価処理の記録保存に失敗しました"
    # Issue #53: ★ PROVISIONAL(暫定の文言)。USER が承認したのは「この種類の知らせを 1 つ足す
    # (1 日 1 通まで)」ことで(#53 issuecomment-8020009175 の項目 7)、この「内容」文の一字一句
    # ではない。既存の文型に揃えた暫定案であり、deploy 前に USER の確認が要る項目として PR 本文に
    # 載せる。評価できなかった銘柄を翌日に自動でやり直すことを伝える。銘柄名は載せない。
    EVALUATION_FANOUT_PARTIAL_DEFERRED = (
        "一部の銘柄の評価ができなかったため、翌日に自動でやり直します"
    )
    WATCHLIST_FINALIZER_REPOSITORY_ADD_FAILED = "ウォッチリストへの銘柄追加の一部に失敗しました"
    WATCHLIST_FINALIZER_UNEXPECTED_ERROR_COUNT = (
        "ウォッチリスト判定処理で想定外のエラーが発生しました"
    )
    RECONCILER_COMPLETION_RECOVERY_INVOKE_FAILED = "処理完了の復旧処理の呼び出しに失敗しました"
    RECONCILER_TRADE_EVENT_RECONCILIATION_FAILED = "売買記録の整合性確認処理に失敗しました"
    RECONCILER_FINALIZE_RETRY_UNEXPECTED_ERROR = "処理完了の再試行で想定外のエラーが発生しました"
    RECONCILER_NOTIFICATION_RETRY_UNEXPECTED_ERROR = "通知の再試行で想定外のエラーが発生しました"
    RECONCILER_TIMEOUT_FINALIZING_UNEXPECTED_ERROR = (
        "処理時間超過後の後処理で想定外のエラーが発生しました"
    )
    RECONCILER_MAINTENANCE_TRIGGER_RETRY_UNEXPECTED_ERROR = (
        "メンテナンス処理の再試行で想定外のエラーが発生しました"
    )
    WATCHLIST_MISSED_SCHEDULE = "定時実行が行われなかった可能性があります"
    WATCHLIST_UNIVERSE_LOAD_FAILURE_STREAK = "銘柄ユニバースの取得が複数日連続で失敗しています"
    WATCHLIST_QUEUE_BACKLOG = "処理待ちが滞留しています"
    WATCHLIST_DELETION_ZERO_STREAK = "ウォッチリストからの削除が複数日連続で発生していません"
    BUY_CANDIDATES_STUCK_BATCH = "買い候補チェックの処理が完了せず滞留している可能性があります"
    HOLDINGS_WATCHLIST_STUCK_BATCH = "保有株チェックの処理が完了せず滞留している可能性があります"
    # Issue #675(HF-10): ★ PROVISIONAL(暫定の文言)。この「内容」文についてのUSERの承認は無い
    # (USERが確定したのは表示名「株主優待データの確認」とjob_nameの固定値のみ)。既存の
    # 文言の文型「<対象>の<処理>に失敗しました」に揃えた暫定案であり、deploy前に
    # USERの確認が要る項目としてRELEASE_SCOPE_GATEの材料に載せる(「USER決定」ではない)。
    SHAREHOLDER_BENEFIT_REGISTRY_HEALTH_CHECK_FAILED = "株主優待データの確認処理に失敗しました"
    # Issue #672(HF-7): ★ PROVISIONAL(暫定の文言)。この2件の「内容」文についてのUSERの承認は無い。
    # 既存の文言の文型「<対象>の<処理>に失敗しました」に揃えた暫定案であり、Recommendation保存
    # (「判定結果の記録保存」)とは別の保存(DecisionSnapshot)であることを対象語で区別している
    # が、利用者に分かりやすいかは未検証。deploy前にUSERの確認が要る項目として
    # RELEASE_SCOPE_GATEの材料に載せる(「USER決定」ではない)。
    BUY_CANDIDATES_DECISION_SNAPSHOT_SAVE_FAILED = "買い候補の判定時点のデータの保存に失敗しました"
    HOLDINGS_WATCHLIST_DECISION_SNAPSHOT_SAVE_FAILED = (
        "保有銘柄の判定時点のデータの保存に失敗しました"
    )
    # Issue #669(HF-4): ★ PROVISIONAL(暫定の文言)。この3件の「内容」文についてのUSERの承認は無い
    # (USER承認の範囲は、暫定の文面で実装してよく、deploy前にUSERが文面を承認する、という進め方〔
    # #122 issuecomment-5978254843〕のみ)。既存の文言の文型に揃えた暫定案であり、
    # fallbackで処理を続けている事実(保有判断の設定)と、投資判断の通知を止めた事実(通知設定)を
    # 区別して伝えることを意図している。利用者に分かりやすいかは未検証。deploy前にUSERの確認が
    # 要る項目としてPR本文に一覧で載せる(「USER決定」ではない)。内部のreason code・例外・
    # stack trace・識別子は含めない(allowlist方式)。
    HOLDINGS_WATCHLIST_RUNTIME_CONFIG_STALE_CACHE_USED = (
        "保有判断の設定を取得できず、直前に取得した設定で処理を続けています"
    )
    HOLDINGS_WATCHLIST_RUNTIME_CONFIG_FALLBACK_USED = (
        "保有判断の設定を取得できず、安全側の既定の設定で処理を続けています"
    )
    HOLDINGS_WATCHLIST_KILL_SWITCH_FETCH_FAILED = (
        "通知設定を取得できなかったため、投資判断の通知を止めた状態で処理を続けています"
    )
    # Issue #670(HF-5): この「内容」文は USER が確定した文言(#122 の USER_DECISION_RECORD
    # 2026-10-15。案2の修正版を採用。一字一句この文言)。暫定の注記は解消済み。
    # 『設定を読み込めなかった技術的な失敗で売買登録が止まっている』ことと、『ご自身で設定した
    # 一時停止ではない』ことを 1 文で伝える(利用者が意図して止めたときはこの通知は届かない)。
    # LINEの会話型UIの『売買登録』が止まる事実を述べ、投資判断(BUY/SELLの通知)の停止とは
    # 区別する。内部のreason code・例外・識別子は含めない(allowlist方式)。
    LINE_WEBHOOK_TRADING_PAUSE_CONFIG_FETCH_FAILED = (
        "売買登録の停止設定を読み込めなかったため、売買登録を停止しています。"
        "ご自身で設定した一時停止ではありません。"
    )
    CLOUDWATCH_ALARM = "システムの監視アラームが検知されました"
    OTHER = "技術的な問題を検知しました"  # 対応表に無いreason_codeの落ち先


# 内部のreason_code(IncidentSignal.error_type)→ 利用者向けの「内容」文。
# tests/unit/test_issue_501_incident_message.pyの網羅guardが、src全体をASTで走査して
# HANDLED_FAILUREの発行元のファイルを検出し(failure_classがHANDLED_FAILUREの辞書リテラル
# 〔文字列・enum参照・module定数経由〕・failure_class=のキーワード引数・
# _notify_handled_failure_safelyの呼び出しの3形。除外リストは持たない。Issue #745)、
# そのreason_codeを本辞書のkeyと突き合わせる。発行元のファイルを人が列挙する方式では
# ないため、新しいHANDLED発行元(新しいファイルを含む)を無登録のまま追加する・既存の
# 発行元を1件削除する、のいずれもテストが赤くなる(発行元のファイル集合・reason_code集合・
# 本辞書の3つを更新するまで)。検出できない形(別名のwrapper経由・後から代入する辞書・
# f-stringや文字列連結など計算して作った値など)は、#745のPR本文と、同テストの
# _handled_failure_filesのdocstringの限界の節を参照。_notify_handled_failure_safelyは
# 第2位置引数をreason_codeにする位置引数で呼ぶこと(キーワード引数での指定は同テストが
# AssertionErrorにする)。運用トレンド検知6件
# (watchlist_missed_schedule等)とCloudWatchAlarmの計7件は、現時点では
# envelopeがfailure_classをHANDLED_FAILUREに設定していないため到達しない
# 先行登録であり、同テストが別途明示的に固定している(発行元が将来HF化
# された場合はそちらのレビューで本コメント・テスト双方を更新すること)。
_REASON_CODE_TO_CONTENT: dict[str, IncidentContent] = {
    "BUY_CANDIDATES_ANALYSIS_FAILED": IncidentContent.BUY_CANDIDATES_ANALYSIS_FAILED,
    "BUY_CANDIDATES_EVALUATION_RECORD_SAVE_FAILED": (
        IncidentContent.BUY_CANDIDATES_EVALUATION_RECORD_SAVE_FAILED
    ),
    "BUY_CANDIDATES_NOTIFICATION_OUTCOME_RECORD_UPDATE_FAILED": (
        IncidentContent.BUY_CANDIDATES_NOTIFICATION_OUTCOME_RECORD_UPDATE_FAILED
    ),
    "HOLDINGS_WATCHLIST_PORTFOLIO_PRICE_FETCH_FAILED": (
        IncidentContent.HOLDINGS_WATCHLIST_PORTFOLIO_PRICE_FETCH_FAILED
    ),
    "HOLDINGS_WATCHLIST_EVALUATION_RECORD_SAVE_FAILED": (
        IncidentContent.HOLDINGS_WATCHLIST_EVALUATION_RECORD_SAVE_FAILED
    ),
    "HOLDINGS_WATCHLIST_ANALYSIS_FAILED": IncidentContent.HOLDINGS_WATCHLIST_ANALYSIS_FAILED,
    "EVALUATION_AGGREGATE_COMMIT_FAILED": IncidentContent.EVALUATION_AGGREGATE_COMMIT_FAILED,
    "EVALUATION_AUDIT_PERSIST_FAILED": IncidentContent.EVALUATION_AUDIT_PERSIST_FAILED,
    # Issue #53(発行元 = services/evaluation_fanout_service.py)。内容文は PROVISIONAL。
    "EVALUATION_FANOUT_PARTIAL_DEFERRED": IncidentContent.EVALUATION_FANOUT_PARTIAL_DEFERRED,
    "watchlist_finalizer_repository_add_failed": (
        IncidentContent.WATCHLIST_FINALIZER_REPOSITORY_ADD_FAILED
    ),
    "watchlist_finalizer_unexpected_error_count": (
        IncidentContent.WATCHLIST_FINALIZER_UNEXPECTED_ERROR_COUNT
    ),
    "reconciler_completion_recovery_invoke_failed": (
        IncidentContent.RECONCILER_COMPLETION_RECOVERY_INVOKE_FAILED
    ),
    "reconciler_trade_event_reconciliation_failed": (
        IncidentContent.RECONCILER_TRADE_EVENT_RECONCILIATION_FAILED
    ),
    "reconciler_finalize_retry_unexpected_error": (
        IncidentContent.RECONCILER_FINALIZE_RETRY_UNEXPECTED_ERROR
    ),
    "reconciler_notification_retry_unexpected_error": (
        IncidentContent.RECONCILER_NOTIFICATION_RETRY_UNEXPECTED_ERROR
    ),
    "reconciler_timeout_finalizing_unexpected_error": (
        IncidentContent.RECONCILER_TIMEOUT_FINALIZING_UNEXPECTED_ERROR
    ),
    "reconciler_maintenance_trigger_retry_unexpected_error": (
        IncidentContent.RECONCILER_MAINTENANCE_TRIGGER_RETRY_UNEXPECTED_ERROR
    ),
    "watchlist_missed_schedule": IncidentContent.WATCHLIST_MISSED_SCHEDULE,
    "watchlist_universe_load_failure_streak": (
        IncidentContent.WATCHLIST_UNIVERSE_LOAD_FAILURE_STREAK
    ),
    "watchlist_queue_backlog": IncidentContent.WATCHLIST_QUEUE_BACKLOG,
    "watchlist_deletion_zero_streak": IncidentContent.WATCHLIST_DELETION_ZERO_STREAK,
    "buy_candidates_stuck_batch": IncidentContent.BUY_CANDIDATES_STUCK_BATCH,
    "holdings_watchlist_stuck_batch": IncidentContent.HOLDINGS_WATCHLIST_STUCK_BATCH,
    # Issue #675(HF-10。発行元 = services/shareholder_benefit_registry_service.py)。
    # 内容文は PROVISIONAL(IncidentContent の該当行のコメント参照)。
    "SHAREHOLDER_BENEFIT_REGISTRY_HEALTH_CHECK_FAILED": (
        IncidentContent.SHAREHOLDER_BENEFIT_REGISTRY_HEALTH_CHECK_FAILED
    ),
    # Issue #672(HF-7。発行元 = buy_candidates_handler / holdings_watchlist_handler の
    # DecisionSnapshot保存失敗)。内容文は PROVISIONAL(IncidentContent の該当行のコメント参照)。
    "BUY_CANDIDATES_DECISION_SNAPSHOT_SAVE_FAILED": (
        IncidentContent.BUY_CANDIDATES_DECISION_SNAPSHOT_SAVE_FAILED
    ),
    "HOLDINGS_WATCHLIST_DECISION_SNAPSHOT_SAVE_FAILED": (
        IncidentContent.HOLDINGS_WATCHLIST_DECISION_SNAPSHOT_SAVE_FAILED
    ),
    # Issue #669(HF-4。発行元 = services/holding_decision_runtime_config_service.py の
    # _notify_handled_failure_safely呼び出し。モジュール定数経由)。内容文は PROVISIONAL
    # (IncidentContent の該当行のコメント参照)。
    "HOLDINGS_WATCHLIST_RUNTIME_CONFIG_STALE_CACHE_USED": (
        IncidentContent.HOLDINGS_WATCHLIST_RUNTIME_CONFIG_STALE_CACHE_USED
    ),
    "HOLDINGS_WATCHLIST_RUNTIME_CONFIG_FALLBACK_USED": (
        IncidentContent.HOLDINGS_WATCHLIST_RUNTIME_CONFIG_FALLBACK_USED
    ),
    "HOLDINGS_WATCHLIST_KILL_SWITCH_FETCH_FAILED": (
        IncidentContent.HOLDINGS_WATCHLIST_KILL_SWITCH_FETCH_FAILED
    ),
    # Issue #670(HF-5。発行元 = services/trading_pause_service.py の
    # _notify_fetch_failure_safely。モジュール定数経由)。内容文は USER が確定した文言
    # (IncidentContent の該当行のコメント参照)。
    "LINE_WEBHOOK_TRADING_PAUSE_CONFIG_FETCH_FAILED": (
        IncidentContent.LINE_WEBHOOK_TRADING_PAUSE_CONFIG_FETCH_FAILED
    ),
    "CloudWatchAlarm": IncidentContent.CLOUDWATCH_ALARM,
}


def resolve_incident_content(reason_code: object) -> IncidentContent:
    """内部のreason_code生文字列を、利用者向けの「内容」文(列挙)へ引く。

    対応表に無い値・文字列でない値は`IncidentContent.OTHER`へ落ちる
    (`resolve_incident_job()`/`resolve_incident_failure_stage()`と同じ理由:
    入力の不備によって通知自体を失わない。かつ**入力の生文字列は返り値へ
    残らない**ため、将来未知のreason_codeが追加されても、対応表を更新する
    までPUBLIC repositoryへ自由文字列が漏れることはない)。
    """
    if not isinstance(reason_code, str):
        return IncidentContent.OTHER
    return _REASON_CODE_TO_CONTENT.get(reason_code, IncidentContent.OTHER)


def _require_count(name: str, value: object) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be int or None")
    if value < 0:
        raise ValueError(f"{name} must be >= 0")


@dataclass(frozen=True)
class IncidentNotice:
    """「異常 1 通」に載せてよい情報の全て(これ以外は受け取れない)。"""

    job: IncidentJob
    occurred_at: dt.datetime  # timezone-aware(内部は UTC のままでよい。表示時に JST へ変換する)
    # Issue #29: その回に失敗した件数(payload が明示したときだけ)。本文には HANDLED_FAILURE の
    # ときだけ「件数」として出す(UNHANDLED の件数は連続日数と同じ値か、累計の回数だった)。
    failure_count: int | None = None
    consecutive_days: int | None = None
    is_ongoing: bool | None = None
    # Issue #724: HANDLED_FAILUREのときだけ「内容」行を出す(headline分岐にも使う)。
    # UNHANDLED_FAILURE(既定値)では本文は1バイトも変わらない(契約4)。
    failure_class: FailureClass = FailureClass.UNHANDLED_FAILURE
    content: IncidentContent | None = None
    # Issue #29: 同じ異常の累計の通知の回数(状態の記録の occurrence_count)と、その異常が最初に
    # 記録された日時(first_seen_at。timezone-aware)。UNHANDLED で連続日数が無いときだけ、
    # 「同じエラーの通知: N回目(初回 M/D)」として出す。初回が無いときは括弧ごと出さない。
    occurrence_count: int | None = None
    first_seen_at: dt.datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.job, IncidentJob):
            raise TypeError("job must be an IncidentJob")
        if not isinstance(self.occurred_at, dt.datetime):
            raise TypeError("occurred_at must be a datetime")
        require_timezone_aware(self.occurred_at)
        _require_count("failure_count", self.failure_count)
        _require_count("consecutive_days", self.consecutive_days)
        if self.is_ongoing is not None and not isinstance(self.is_ongoing, bool):
            raise TypeError("is_ongoing must be bool or None")
        if not isinstance(self.failure_class, FailureClass):
            raise TypeError("failure_class must be a FailureClass")
        if self.content is not None and not isinstance(self.content, IncidentContent):
            raise TypeError("content must be an IncidentContent or None")
        _require_count("occurrence_count", self.occurrence_count)
        if self.first_seen_at is not None:
            if not isinstance(self.first_seen_at, dt.datetime):
                raise TypeError("first_seen_at must be a datetime or None")
            require_timezone_aware(self.first_seen_at)


def _month_day_jst(value: dt.datetime) -> str:
    """JST の暦日の「月/日」(0 で埋めない。例 `11/4`)。年は出さない(USER 決定の文面どおり)。"""
    jst = to_jst(value)
    return f"{jst.month}/{jst.day}"


def build_incident_message(notice: IncidentNotice) -> str:
    """「異常 1 通」の本文を組み立てる(固定の文型。allowlist の項目だけ)。

    Issue #724: HANDLED_FAILUREのときだけ、恒久記録を示唆しない中立的な
    headline(`_HANDLED_HEADLINE`)を使い、「対象」の直後に「内容」行を
    追加する。UNHANDLED_FAILUREは`_HEADLINE`のまま、内容行も追加しない
    (契約4: 既存通知契約を不用意に変更しない)。

    Issue #29(USER 決定): 行の出し分け。
        HANDLED_FAILURE         「件数: N件」(その回の件数)。回数の行は出さない
        UNHANDLED・連続日数あり 「連続日数」「継続中」だけ(同じ値の「件数」を重ねない)
        UNHANDLED・連続日数なし 「同じエラーの通知: N回目(初回 M/D)」。「件数」は出さない
    """
    is_handled = notice.failure_class is FailureClass.HANDLED_FAILURE
    lines = [
        _HANDLED_HEADLINE if is_handled else _HEADLINE,
        f"対象: {notice.job.value}",
    ]
    if is_handled and notice.content is not None:
        lines.append(f"内容: {notice.content.value}")
    lines.append(f"発生時刻: {to_jst(notice.occurred_at).strftime('%H:%M')}")
    if is_handled:
        if notice.failure_count is not None:
            lines.append(f"件数: {notice.failure_count}件")
    elif notice.consecutive_days is None and notice.occurrence_count is not None:
        first_seen = (
            f"(初回 {_month_day_jst(notice.first_seen_at)})"
            if notice.first_seen_at is not None
            else ""
        )
        lines.append(f"同じエラーの通知: {notice.occurrence_count}回目{first_seen}")
    if notice.consecutive_days is not None:
        lines.append(f"連続日数: {notice.consecutive_days}日")
    if notice.is_ongoing is not None:
        lines.append(f"継続中: {'はい' if notice.is_ongoing else 'いいえ'}")
    return "\n".join(lines)
