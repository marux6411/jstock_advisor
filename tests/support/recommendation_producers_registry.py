"""`Recommendation(...)` の本番の生成箇所の registry(旧#418 の G1。旧#275 層 3 の (a))。

## なぜこの registry が要るか

旧#366 の PR-0(`tests/unit/test_issue_366_recommendation_factory_parity.py`)は、src の
`Recommendation(...)` の構築箇所が渡す keyword 引数の積集合(ALWAYS)を、`build_recommendation`
(tests/factories.py)が追随しているかを固定している。ただし、その検査は構築箇所の『増減』を
検出しない(件数も箇所の同一性も assert していない)。**渡す field の少ない構築箇所が 1 つ増えると
ALWAYS が静かに縮み、縮んだ field は factory の parity の保護から外れる**(旧#806 自身の限界)。

この registry は、本番の生成箇所を (file, 外側の関数名) と『その関数内の生成の件数』で明示し、
tests/unit/test_issue_418_recommendation_producers_registry.py が src の AST から導いた集合と
**完全一致**を assert する。生成箇所を増やす・減らす・関数名を変える変更は、この registry の変更
(= 理由の記録とレビュー)を伴わなければならない。

## key の設計

* key = (src からの相対 path〔posix〕, 外側の関数名)。**行番号は使わない**(行の移動で壊れない)
* value = (その関数内の `Recommendation(...)` の呼び出しの件数, 1 行の注記)。件数を持つのは、同じ
  関数内に 2 つ目の生成が入っても key の集合が変わらないため(旧リポジトリでの
  設計レビュー〔旧コメント …6316996583〕の SHOULD-1)
* 注記は『なぜその箇所が生成するか』と『factory の parity との関係』を 1 行で。理由のない行は落ちる

## 限界(正直に)

* `Recommendation(...)` の直接の呼び出し(`x.Recommendation(...)` を含む)だけを見る。次の書き方での
  生成は検出しない(旧#806 と同じ): 別名の import(`Recommendation as X`)、変数への代入や引数での
  受け渡しを経た呼び出し、`partial`、`getattr`、`model_construct`、`cls(...)`、`type(x)(...)`、
  継承した class の呼び出し。登録時(2026-11-30、main 3a8cbf9d)の src に該当は無いことを走査で
  確かめた。以後に増えても、この検査では検出しない
* 保存済みデータの復元(`model_validate_json`、store への class の受け渡し)と、生成済みの推奨の複製
  (`model_copy`)は、新しい推奨の生成ではないため対象外とする。どちらも現在の src にある
* 同じ名前の関数が同じ file に 2 つあると、件数が合算される(増減は検出する)
* 値の『意味』(渡す field の中身)は検証しない。それは 旧#806 の領分(field 名の有無)と層 3
"""

from __future__ import annotations

#: (src からの相対 path, 外側の関数名) -> (関数内の生成の件数, 注記)
PRODUCERS: dict[tuple[str, str], tuple[int, str]] = {
    (
        "lambda_handlers/holdings_watchlist_handler.py",
        "evaluate_household_concentration_and_notify",
    ): (
        1,
        "世帯の集中度の通知用の Recommendation。渡す keyword が 5 箇所で最も少なく、"
        "ALWAYS を最も大きく狭める(狭めるのはこの箇所だけではない。BUY の行を参照)",
    ),
    ("services/buy_signal_service.py", "analyze"): (
        1,
        "BUY 判定。保有に関する 4 項目(owner・holding_id・"
        "average_purchase_price_at_recommendation・shares_at_recommendation)を渡さず、"
        "ALWAYS をその 4 項目分狭める",
    ),
    (
        "services/holding_decision_notification_builder.py",
        "build_holding_decision_recommendation",
    ): (
        1,
        "保有判断(新方式)の通知。この箇所を除いても ALWAYS は変わらない(狭めていない)",
    ),
    ("services/profit_taking_service.py", "analyze"): (
        1,
        "利確判定。この箇所を除いても ALWAYS は変わらない(狭めていない)",
    ),
    ("services/sell_signal_service.py", "analyze"): (
        1,
        "旧 SELL 判定。この箇所を除いても ALWAYS は変わらない(狭めていない)",
    ),
}
