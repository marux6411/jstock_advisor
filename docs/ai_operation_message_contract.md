# AI 運用のメッセージ契約

**この文書の位置づけ**

開発者・管理者・利用者の間で交換されるメッセージの**形式**の正本(SSoT)である。

```
Worker の完了報告(NORMAL / FORENSIC)
BASELINE_INVARIANTS
報告の転送契約(一括コピー可能性)
Instruction の許可範囲(AUTHORIZED_PHASES)
Human Gate の提示フォーマット
確認質問の要否ポリシー
UNKNOWN の扱い
```

AI 非依存のリポジトリ運用ポリシーであり、特定の AI エージェントやセッションに
依存しない。[CLAUDE.md](../CLAUDE.md) は本文書への入口にすぎない。

本文書が定めるのは**メッセージの形式**であり、承認の要否・作業の可否そのものでは
ない。それらの正本は次のとおりで、本文書はいずれも複製しない。

```
開発 lifecycle / SSoT 書き戻し / Assignment Read Barrier /
WIP 運用 / state reconciliation        -> development_workflow.md
管理者の責務 / Human とのやり取りの境界 /
レビュー判定 / Instruction ID の採番     -> user_manager_collaboration_protocol.md
Issue の 4 軸 label                     -> issue_label_policy.md
機能領域 / 共通部品                      -> functional_domains.md
Production の運用手順                    -> operations_manual.md
```

**ルールを変更する場合は本文書を更新する。**

---

## 0. 現在の発効状態

```
NEW_CONTRACT_ACTIVE = YES
EFFECTIVE_FROM      = 2026-09-06 13:57 JST(2026-09-06T04:57:48Z)
```

```
ACTIVATION_STATE_SSOT = Issue #184 の最新の durable な activation 記録
```

発効状態は運用の中で変わりうる。**本文書のような静的な文書を、
変わりうる状態の唯一の根拠にしない。** 現在の発効状態を確認する必要がある場合は
上記を fresh に読む。上記の値は本節を改訂した時点のものである。

```
MERGE_IS_NOT_ACTIVATION = YES
```

main に入っただけでは発効しなかった。発効の手順と境界は 10節に定める。

```
★ Issue #177 の DOMAIN_WIP_RULE_V1 は別の契約である。
  こちらの発効状態は development_workflow.md 2.6.10 の
  ACTIVATION_STATE_SSOT を参照する。2 つを混同しない。
```

### 発効前後でどちらが正本か

merge から発効までの間、本文書は main に存在するが**規範ではない**。

```
BEFORE_ISSUE_184_ACTIVATION

  作業報告の形式        development_workflow.md 2.5.5 の冒頭 3 行のみが必須。
                        それ以外は従来どおりで、本文書の 2〜4節を強制しない
  Human Gate の提示形式  user_manager_collaboration_protocol.md 3.7 が正本
  Instruction の許可範囲  AUTHORIZED_PHASES を必須にしない(5.5 を適用しない)

AFTER_ISSUE_184_ACTIVATION

  作業報告の形式        本文書 2〜4節が正本
  Human Gate の提示形式  本文書 8節が正本
                        (user_manager_collaboration_protocol.md 3.7 の提示項目は
                         本文書 8節へ吸収され、並列の規範として残らない)
  Instruction の許可範囲  本文書 5節が正本
```

```
発効前に本文書の形式へ従うことは禁止しない。従わないことを違反ともしない。
発効前は「推奨」であり、発効後は「規範」である。
DUPLICATE_SSOT を避けるため、発効後は旧記述を並列の規範として扱わない。
```

---

## 1. なぜ形式を正本化するのか

形式の正本が無いと、Instruction ごとに報告項目が定義され、次の二重化が起きる。

```
Instruction 側  完了報告のフィールド一覧を毎回書き下ろす
Worker 側       ISSUE_STATE_SNAPSHOT の内容をチャット報告へほぼ丸ごと再掲する
```

実測(Issue #177 の 7 コメント)。

```
総文字数                     141,409
機械可読キーの延べ出現        659
うち毎回まったく同じ値だった   146 出現(22%)
```

毎回同じ値だった例。

```
DISCLOSURE = PUBLIC_SANITIZED  x14   RETROACTIVE_APPLICATION = NO  x13
STATE_DRIFT_DETECTED = NO      x9    PRODUCTION_CHANGED = NO       x9
CONFIG_CHANGED = NO            x7    INFRA_CHANGED = NO            x7
OTHER_ISSUES_MODIFIED = NO     x7    NEW_ISSUES_CREATED = 0        x7
```

これは運用の癖ではなく契約の欠落である。したがって「気をつけて短く書く」では
解決せず、正本を置く必要がある。

### 圧縮してよい範囲を channel で分ける

**ここを混ぜると監査可能性を壊す。**

| channel | 目的 | 圧縮 |
|---|---|---|
| C-1 開発者 -> 管理者 のチャット報告 | 次工程の判断材料 | **してよい** |
| C-2 Issue コメント / ISSUE_STATE_SNAPSHOT | durable な監査記録・SSoT | **必須項目を削らない** |
| C-3 管理者 -> 利用者 の提示 | 人間の意思決定 | **してよい**(監査情報は分離) |

```
COMPACT_REPORT != SSOT_WRITEBACK_OMISSION
```

C-2 の必須項目(development_workflow.md 6.5.3)は削らない。C-2 で削れるのは、
同じ事実を散文と snapshot で二重に書いている部分である。

---

## 2. Worker の完了報告

### 2.1 固定するのは schema であり長さではない

```
FIXED_SCHEMA_NOT_FIXED_LENGTH = YES
```

論理フィールドを固定し、各フィールドは複数行を取ってよい。行数を短くするために
フィールドを落とすことは禁止する。

### 2.2 NORMAL_REPORT の必須フィールド

```
INSTRUCTION_ID       単一行
ASSIGNEE             単一行
INSTRUCTION_STATUS   単一行(ANSWERED)
REPORT_MODE          NORMAL | FORENSIC
RESULT               DONE | BLOCKED | NO_CHANGE_NEEDED
CHANGED_STATE        複数行可。実際に変わったことだけ。無ければ NONE
MATERIAL_FINDINGS    複数行可。次工程の判断を変える発見。無ければ NONE
VALIDATION           複数行可。実施した検証と結果
BASELINE_INVARIANTS  3節の形式
DURABLE              Issue コメント / snapshot の URL。不要だった場合は NONE
READY_FOR            次工程
```

Production に関わる Instruction では、上記に加えて必須とする。

```
PRODUCTION_CHANGED   YES | NO
```

```
Production 関連以外では PRODUCTION_CHANGED を書かない(baseline に含まれる)。
Production 関連では baseline に頼らず毎回明示する。取り違えの代償が大きい。
```

post-merge / post-deploy の状態遷移を含む Instruction への報告では、
さらに次を必須とする(11節)。

```
VERIFICATION_REQUIRED   Instruction の指定を転記する。NONE の場合も書く
```

### 2.3 省略と違反の区別

```
CHANGED_STATE = NONE は有効な報告である。
「何も変わらなかった」ことは delta の 1 つであり、省略ではない。

state を変えたのに DURABLE = NONE は契約違反である。
DURABLE = NONE を使えるのは、state が変わらず writeback が不要だった場合に限る
(development_workflow.md 6.5.7)。
```

### 2.4 例

```
INSTRUCTION_ID     = JIRO-20260906-0NN
ASSIGNEE           = JIRO
INSTRUCTION_STATUS = ANSWERED

REPORT_MODE = NORMAL
RESULT      = DONE

CHANGED_STATE
  #181  status:開発中 -> status:開発済
  PR    #183 created / head 4f9c1a2
  CI    PASS(run 33979357372 / 7 of 7 / head 一致)

MATERIAL_FINDINGS   = NONE
VALIDATION          = ruff PASS / mypy PASS / targeted 15 passed
BASELINE_INVARIANTS = PR_ONLY_BASELINE:UNCHANGED

DURABLE   = https://github.com/<owner>/<repo>/issues/181#issuecomment-...
READY_FOR = REVIEWER_INDEPENDENT_REVIEW
```

---

## 3. BASELINE_INVARIANTS

### 3.1 目的

「変えていないこと」を毎回列挙する代わりに、phase ごとの既定集合を名前で指す。

```
BASELINE_INVARIANTS = DOCS_ONLY_BASELINE:UNCHANGED
```

逸脱がある場合は必ず明示する。

```
BASELINE_INVARIANTS = DOCS_ONLY_BASELINE
EXCEPTIONS          = NEW_ISSUES_CREATED = 1(#184)
```

```
禁止  baseline 名を書かずに UNCHANGED とだけ書く
      -> どの集合を指すか一意に決まらない

禁止  1 つでも逸脱しているのに UNCHANGED と書く
      -> baseline は「読み手が省略を復元できる」ことが前提であり、
         逸脱を黙ると復元が誤る
```

### 3.2 baseline 一覧

| baseline | 既定で起きないこと |
|---|---|
| `INVESTIGATION_BASELINE` | source / config / infra / tests / docs 変更、branch / commit / push / PR / merge、AWS mutation、Production 変更、他 Issue 変更、新規 Issue 作成、code WIP 取得 |
| `DESIGN_BASELINE` | INVESTIGATION_BASELINE と同じ。ただし対象 Issue への durable コメントと status label 変更は起こりうるため、それらは `CHANGED_STATE` へ書く |
| `DOCS_ONLY_BASELINE` | source / config / infra / tests / CI 変更、AWS mutation、Production 変更、merge、他 Issue 変更 |
| `CODE_IMPLEMENTATION_BASELINE` | infra / CI 変更、AWS mutation、Production 変更、merge、他 Issue 変更、PR 作成 |
| `PR_ONLY_BASELINE` | merge、AWS mutation、Production 変更、他 Issue 変更、追加の実装 |
| `POST_MERGE_BASELINE` | source / config / infra / docs 変更、branch / commit / push / PR、AWS mutation、Production 変更、他 Issue 変更、Issue close |
| `PRODUCTION_READ_ONLY_BASELINE` | あらゆる mutation(DynamoDB write / Lambda invoke / ChangeSet / deploy)、source 変更、秘密値の読み取り |
| `PRODUCTION_CHANGE_BASELINE` | 承認された exact ChangeSet 以外の変更、scope 外リソースへの操作、source 変更 |

```
DESIGN_BASELINE の注意

  「調査だけ」と「Issue の status を進める」は別である。
  Phase A で status を進める場合、それは baseline の逸脱ではなく
  CHANGED_STATE に書くべき成果である。
  ここを baseline へ入れると「変わったのに UNCHANGED」になる。
```

### 3.3 phase enum との関係

```
BASELINE_PHASE_MAPPING = MANY_TO_ONE
```

baseline と 5節の phase を 1 対 1 に対応させない。複数の phase が同じ baseline を
指してよい。

```
ISSUE_BOOTSTRAP / INVESTIGATE / DESIGN / STATE_RECONCILE
  -> いずれも「repo を変えない」という同じ性質で足りる

CHANGESET_CREATE / CHANGESET_EXECUTE
  -> phase としては別だが、baseline(何が起きないか)は共通
```

無理に揃えると、揃えるためだけの baseline が増えて曖昧さが戻る。両者は別の
列挙として保守する。

---

## 4. FORENSIC への昇格

### 4.1 昇格条件

次のいずれか 1 つでも該当したら compact を禁止する。

```
STATE_DRIFT                  SSoT と実体が食い違った
CI_FAILURE                   required check が失敗した
MERGE_CONFLICT               conflict が発生した
FILE_OVERLAP                 他 WIP と変更ファイルが重なった
DOMAIN_LOCK_CONFLICT         必要な領域が他者に保持されていた
UNKNOWN_STATE                判断に必要な事実が確定できなかった
SSOT_MISMATCH                Issue / label / snapshot / 実体が矛盾した
SECURITY_SENSITIVE_FINDING   秘密値・権限・PII に関わる発見
PRODUCTION_EXCEPTION         Production で想定外が起きた
UNEXPECTED_MUTATION          意図しない変更が発生した
PARTIAL_COMPLETION           指示の一部だけを完了した
INSTRUCTION_DEVIATION        指示と異なる判断をした
BASELINE_INVARIANT_EXCEPTION baseline から逸脱した
SCOPE_EXPANSION              宣言外の領域・共通部品を触る必要が生じた
EXTERNAL_STATE_CHANGE_DURING_WORK  作業中に main が進む等、外部状態が変わった
HUMAN_GATE_PRECONDITION_INVALIDATED  exact SHA / exact ChangeSet 承認の前提が失効した
```

```
REPORT_MODE = FORENSIC
```

### 4.2 FORENSIC で必ず出すもの

```
何が起きたか      観測した事実(推測と分離する)
いつ・どこで      timestamp / SHA / run id / path
どう判断したか    採った選択肢と、採らなかった選択肢
何が未確定か      UNKNOWN として残っているもの
影響範囲          他の Issue / 作業者 / Production への波及
必要な人間の判断  あるなら明示
生の証拠          ログ・diff・出力(省略しない)
```

```
「短くするため証拠を捨てる」設計は禁止する。
compact 化の対象は「毎回同じで既知の事実」だけであり、
異常時にしか出ない事実は一切圧縮しない。
```

### 4.3 mode の決定権

```
REPORT_MODE_OWNER = WORKER
```

異常が起きたかどうかは作業をした側にしか分からない。したがって Instruction は
5節の AUTHORIZED_PHASES を指定できるが、`REPORT_MODE` を指定できない。

```
Instruction が NORMAL 固定を強制することを禁止する。
```

```
判断に迷ったら FORENSIC を選ぶ。

REPORT_MODE_UNKNOWN -> FORENSIC(FAIL_VERBOSE)
```

---

## 5. Instruction の許可範囲(AUTHORIZED_PHASES)

### 5.1 禁止列挙から許可列挙へ

禁止事項を列挙する方式は、列挙漏れが「書いていないから許可」と誤読されうる。

```
AUTHORIZED_PHASES_REQUIRED = YES
UNLISTED_PHASE             = NOT_AUTHORIZED
```

### 5.2 phase enum

```
ISSUE_BOOTSTRAP        Issue の作成・本文・label の初期整備
INVESTIGATE            read-only 調査
DESIGN                 設計・提案(実装を伴わない)
IMPLEMENT              source / config / infra / docs / tests の変更と commit
PR_AND_CI              PR 作成と CI 確認
POST_MERGE             merge 後の状態同期
PRODUCTION_READ_ONLY   Production の read-only 観測
CHANGESET_CREATE       ChangeSet の作成
CHANGESET_EXECUTE      ChangeSet の実行
PRODUCTION_VERIFY      Production 検証
STATE_RECONCILE        SSoT の突合と書き戻し
```

`IMPLEMENT` を対象種別で分割しない。1 つの実装が source と docs にまたがることが
多く、phase を増やすと Instruction が再び長くなる。範囲の限定は 5.3 の補助 permission で
行う。

### 5.3 補助 permission

```
MERGE_ALLOWED       = YES | NO   既定 NO
ISSUE_CLOSE_ALLOWED = YES | NO   既定 NO
NEW_ISSUE_ALLOWED   = YES | NO   既定 NO
DOCS_SCOPE          = <許可する docs path のリスト>
```

```
例  AUTHORIZED_PHASES = INVESTIGATE, DESIGN
    AUTHORIZED_PHASES = IMPLEMENT, PR_AND_CI
                        MERGE_ALLOWED = NO
```

```
補助 permission は Human Gate を override しない。
MERGE_ALLOWED = YES であっても、merge には
user_manager_collaboration_protocol.md 2節・2.6節の承認の根拠と条件が別途必要である。
MERGE_ALLOWED = YES は、2.6節が定める実行者を変えない。
```

### 5.4 Human Gate との関係

```
AUTHORIZED_PHASES != HUMAN_GATE_APPROVAL
```

```
phase   「その種類の作業をしてよい」
gate    「この具体的な対象に対して実行してよい」

例  AUTHORIZED_PHASES = CHANGESET_CREATE
    -> ChangeSet を作る種類の作業は許可されている
    -> しかし exact ChangeSet の CREATE 承認は別途必要
    -> EXECUTE は別 phase かつ別 gate

どちらか一方だけでは実行できない。
```

phase enum と Human Gate の種別は**別の列挙として保守する**。名前が似ていても
1 対 1 に対応させない(`CHANGESET_CREATE` phase があっても、承認は exact ARN 単位)。

```
AUTHORIZED_PHASES != STATE_WRITE_PERMISSION_AUTOMATIC_GRANT
```

phase が許可されていても、development_workflow.md 6.5 の state 書き戻し義務は
消えない。

### 5.5 未記載の Instruction

```
AUTHORIZED_PHASES_MISSING
  -> INSTRUCTION_INVALID
  -> STOP
  -> 指示元へ再指示を要求する(調査も開始しない)
```

暗黙の既定を置かない。既定を置くと、記載漏れが「その範囲は許可された」という
既成事実になり、fail-closed のつもりで fail-open を作ることになる。

### 5.6 移行互換

```
PRE_ACTIVATION_RELAYED_INSTRUCTION -> GRANDFATHERED
```

本文書の発効(10節)時点で既に作業者へ渡っている Instruction は、発行時点の
契約のまま完了してよい。新しい契約を既存 Instruction へ遡及適用しない。

---

## 6. 報告の転送契約

作業 AI の報告は、**人間が手作業で 管理者 へ転送する**ことを前提とする。内容が
正しくても、届いた時点で欠落すれば次工程の根拠にならない。

```
REPORT_IS_HUMAN_RELAYED = YES
```

```
規則

  報告全体を 1 回の操作で一括コピーできる構造にする
  1 つの外側コードブロックへ収められる形にする
  内部にコードフェンスが必要なら、外側のフェンスを長くする
    (内側が ``` なら外側は ```` にする)
  報告の一部を外側ブロックの外へ分散させない
  development_workflow.md 2.5.5 が定める冒頭 3 行は維持する
```

```
この契約は 管理者 -> 開発者 の指示文の出力形式
(user_manager_collaboration_protocol.md 4.5)と対になるものであり、
同節が明示的に対象外としていた「開発者 -> 管理者 の報告」側を定める。
```

---

## 7. メッセージの対応付けと直列化

作業者ごとの Instruction 直列化は、人間による転送の安全性と回答の対応付けを
守るための統制である。**規則そのものの正本は
[development_workflow.md](development_workflow.md) 2.5節**であり、本文書へ複製しない。

本文書が定めるのは、それがメッセージ形式へどう現れるかである。

```
報告の冒頭 3 行(INSTRUCTION_ID / ASSIGNEE / INSTRUCTION_STATUS)は、
管理者 が PENDING を解消して次の Instruction を発行できるようにするための
対応付け情報である。省略・改変しない。

1 指示 1 回答を守る。複数の指示の結果を 1 つの回答へ混在させない。
```

```
PER_WORKER_INSTRUCTION_SERIALIZATION != PER_WORKER_CODE_WIP_MODEL
```

両者は直交する。詳細は development_workflow.md 2.5.3 を参照する。

---

## 8. Human Gate の提示フォーマット

### 8.1 固定 4 節 + 監査情報の分離

```
Human Gate — <GATE_TYPE> / <対象>

承認対象
  <何を承認するのか。1〜2 行>

承認すると起きること
  <承認直後に実行されること。箇条書き>

この承認では起きないこと
  <よく取り違えられる隣接操作を明示的に否定する>

推奨と理由
  <承認 | 保留 | 却下>
  <理由。判断の根拠となった事実>

---
AUDIT_INFO
  <SHA / run id / ARN / URL 等>
```

```
「起きないこと」を必須節にする理由

  本プロジェクトで繰り返し問題になったのは
  「merge したから Production も出たと思った」
  「ChangeSet を作ったから実行されると思った」
  という隣接操作の取り違えである。
  肯定形だけの提示では防げないため、否定形を固定節にする。
```

```
各節へ書くもの(MERGE_GATE の場合)

  推奨と理由
    REVIEW_VERDICT と REVIEW_KIND を本文側に併記する
      (種別を書かないと、提示だけを読んだときにどちらの結論か分からない)
    MERGE_READY の値をこの節に含める
      (MERGE / HOLD 等の別項目を作らない)
    残課題の有無と、それが今回の merge を止めるかどうかを理由に含める

  承認すると起きること / この承認では起きないこと
    本番への影響(deploy されるか / されないか)をこの 2 節で表す
    他の Issue への影響もこの 2 節で表す
      (本番影響・他 Issue 影響のための独立した項目を作らない)

  AUDIT_INFO
    INDEPENDENT_REVIEW_SNAPSHOT  独立レビューの snapshot comment の URL
    REVIEW_INPUT_EVIDENCE        BASE / HEAD / MERGE_BASE / DIFF_HASH / CI_RUN_ID
    独立レビューを行った場合、この 2 つを省略しない
```

```
この形式を Markdown の表へ固定しない。
通常の回答として読みやすく提示できればよく、項目が揃っていることが要件である。
```

merge 可否の**判断の中身**(何を判断するか)は
user_manager_collaboration_protocol.md 3.7節が正本である。
利用者向けの**説明の水準**(分かりやすさ)は
user_manager_collaboration_protocol.md 1.6節が正本である。

### 8.2 適用する gate 種別

| GATE_TYPE | 「承認対象」節へ必ず書く識別子 | AUDIT_INFO へ分離してよいもの |
|---|---|---|
| `DESIGN_GATE` | 対象 Issue と Phase | 参照 URL |
| `MERGE_GATE` | **PR 番号 + exact PR head SHA** | base SHA / CI run / review URL / 独立レビューの snapshot URL / review 入力の identity |
| `PRODUCTION_CHANGESET_CREATE_GATE` | **対象 stack + release 対象の exact SHA + CREATE する scope** | build 情報 / 参照 URL |
| `PRODUCTION_CHANGESET_EXECUTE_GATE` | **exact ChangeSet ARN** | stack event / diff の参照 URL |
| `ROLLBACK_GATE` | **巻き戻し対象と、戻し先の exact 識別子** | 経緯 / 参照 URL |
| `RELEASE_BLOCKER_REMOVAL_GATE` | 対象 Issue と label | 検証証拠の参照 URL |
| `ACTIVATION_GATE` | 発効する contract と対象 Issue | merge SHA / main CI run |

```
exact 承認では識別子が承認対象そのものである。
これを AUDIT_INFO へ追いやると「何を承認したか」が本文から消える。
承認の有効範囲の正本は user_manager_collaboration_protocol.md 2節であり、
本節はその提示のしかたを定める。
```

#### MERGE_GATE は review した exact head に紐づく

```
承認対象
  PR #<番号> / head <exact SHA> を main へ merge すること
```

merge の承認がレビューした exact head に紐づき、head が変われば失効すること
そのものは [user_manager_collaboration_protocol.md](user_manager_collaboration_protocol.md)
3.7節(および 2節の「承認はその操作・その対象に限る」)が正本である。本節は
**それを提示へ反映するために head SHA を承認対象へ書く**ことだけを定める。

PR 番号だけの承認は、レビューしていない内容を含みうるため提示として成立しない。

#### CREATE と EXECUTE では識別子が異なる

```
CREATE_APPROVAL != EXECUTE_APPROVAL
```

**CREATE の前に ChangeSet ARN は存在しない。** したがって CREATE Gate で
exact ARN を要求することはできない。CREATE 時点で一意に定まるもので承認対象を
特定する。

```
PRODUCTION_CHANGESET_CREATE_GATE の承認対象

  対象 stack
  release 対象の exact SHA(build 済み artifact の由来)
  CREATE する scope(どの変更を含めるか)
  その他、CREATE の内容を一意にする既知の識別子
```

```
CREATE 承認 -> ChangeSet を作成 -> ARN を取得
            -> read-only で内容を確認
            -> PRODUCTION_CHANGESET_EXECUTE_GATE(別の承認)
```

```
PRODUCTION_CHANGESET_EXECUTE_GATE の承認対象

  EXACT_CHANGESET_ARN(必須)
```

```
ChangeSet を作り直すと ARN が変わる。
その時点で以前の EXECUTE 承認は失効する。
これは user_manager_collaboration_protocol.md 2節
「ChangeSet の execute 承認は exact ARN のみ有効。再作成した時点で失効する」
と同じ意味であり、本節はその提示のしかたを定めるだけである。
```

### 8.3 承認単位を統合しない

```
APPROVAL_UNIT_CONSOLIDATION = NO
```

利用者向けの概念分類(Design 系 / Merge 系 / Production 系)と、実際の承認単位は
別物として扱う。**本文書は提示の形式を定めるだけであり、承認単位を 1 つも
統合・緩和しない。** 承認単位の正本は
[user_manager_collaboration_protocol.md](user_manager_collaboration_protocol.md) 2節である。

```
例  ChangeSet の CREATE と EXECUTE を「Production Gate 1 回」にまとめない。
    まとめると「作って内容を確認してから実行する」という安全弁が消える。
```

### 8.4 例

```
Human Gate — MERGE_GATE / PR #183

承認対象
  PR #183 / head 4f9c1a2... を main へ merge すること

承認すると起きること
  - main への merge
  - main CI の実行と確認
  - Issue #181 の post-merge state reconciliation
  - #181 の code WIP 解放(main CI PASS と head 一致の確認後)

この承認では起きないこと
  - Production deploy
  - ChangeSet の CREATE / EXECUTE
  - Issue #181 の close
  - 新ルールの発効(別途 activation 承認が必要)

推奨と理由
  承認
  REVIEW_VERDICT = PASS(REVIEW_KIND = INDEPENDENT_REVIEW)/ MERGE_READY = YES
  exact diff レビュー PASS / PR CI 7 of 7 green / 変更は docs のみ /
  残課題は命名の軽微なズレのみで、今回の merge は止めない

---
AUDIT_INFO
  PR base  9bbc2ac...
  CI run   33979357372(event=pull_request / head 一致)
  review   <レビュー結果の URL>
  独立レビューの snapshot  <3.14節の snapshot comment の URL>
  review 入力の identity   BASE <base> / HEAD <head> / MERGE_BASE <mb> /
                           DIFF_HASH <hash> / CI_RUN_ID <run>
```

---

### 8.5 承認・判断の記録 field

Human Gate の提示に対して**利用者が判断を下した事実**を Issue へ残すときの書式。
**本項は形式だけを定める。** 承認の要否は
[user_manager_collaboration_protocol.md](user_manager_collaboration_protocol.md) 2節と
[development_workflow.md](development_workflow.md) 10節が正本である。

```
FIELD        DECIDED_BY
MEANING      その判断を下した主体。判断の内容に責任を持つ者
REQUIRED_WHEN
             利用者が方針・設計・優先度・分類などの判断を下したとき
AUTHORITY_SEMANTICS
             判断の帰属を示す。操作の許可を意味しない

FIELD        APPROVED_BY
MEANING      その操作の実施を許可した主体
REQUIRED_WHEN
             Human Gate に該当する操作を実施するとき
AUTHORITY_SEMANTICS
             exact な対象に対する操作の許可を示す。
             承認はその操作・その対象に限り、別の文脈へ拡張しない

FIELD        RECORDED_BY
MEANING      その記録を GitHub へ書いた主体
REQUIRED_WHEN
             常に
AUTHORITY_SEMANTICS
             権限を一切示さない。記録の作成者を示すだけである。
             DECIDED_BY と異なる場合がある

FIELD        DECIDED_AT
MEANING      判断または承認が行われた時刻
REQUIRED_WHEN
             常に
AUTHORITY_SEMANTICS
             実測値であること。推測・概数を書かない
```

#### 両方を必須にしない

```
方針・設計・分類の判断      DECIDED_BY のみ。APPROVED_BY は書かない
Human Gate の操作許可       APPROVED_BY のみ。DECIDED_BY は書かない
判断と許可が同時に起きた場合 両方書く。ただし対象が異なることを明記する
```

両方を常に必須にすると、同じ事実が 2 つの field へ重複し、どちらが操作の許可で
どちらが判断の帰属なのかが読み取れなくなる。

#### 本人性を保証しない

```
`DECIDED_BY = USER` という文字列は、利用者本人であることを機械的に保証しない。
```

すべてのセッションが同一の GitHub identity で投稿する。管理者も同じ文字列を
書ける。この field が示すのは**誰の判断として記録されたか**であって
**誰が書いたか**ではない。本人性の保証は Issue #332 の論点であり、本項では
解決しない。

---

### 8.6 承認要求(APPROVAL_REQUEST)と受領証(RECEIPT)の機械可読形式

Human Gate の承認が「誰の直接の操作か・何に対する承認か・いつ有効か」を検査できるよう、
**承認要求**と**受領証**の書式を固定する(Issue #332 Unit 1)。8.1〜8.5 の提示形式・記録 field を
置き換えない。**本項は形式だけを定める。** 承認が有効である条件・状態遷移・TTL・binding は
[user_manager_collaboration_protocol.md](user_manager_collaboration_protocol.md) 2.7節が正本であり、
本項は複製しない。

```
本項の要求は、発効するまで強制されない。
  発効状態の正本 = user_manager_collaboration_protocol.md 2.7節の
                   HUMAN_GATE_AUTHENTICITY_ACTIVATION_STATE_SSOT(Issue #332 の最新の durable な activation 記録)
  発効前は 8.1〜8.5 に従い、旧運用を継続する。新旧を途中で混在させない。
```

固定するのは schema(固定キー・固定値集合)であり長さではない。ISSUE_STATE_SNAPSHOT と同じ発想で、
機械が読める形にする。

#### 8.6.1 APPROVAL_REQUEST

承認を求める側(実行者または管理者)が、Human Gate の提示と同時に Issue または PR へ書く。

```
APPROVAL_REQUEST
REQUEST_ID     = <8.6.3 の形式>
GATE_TYPE      = <8.6.4 の値集合のいずれか>
SCOPE          = <何を承認するか。8.2 の「承認対象」節へ書く識別子と同じ範囲>
EXECUTOR       = <実行者の役割識別子。user_manager_collaboration_protocol.md 1節>
TARGET_IDENTITY = <対象の exact な識別子。8.2 の gate 種別ごとの識別子(PR 番号 / ARN / resource 識別子 等)>
TARGET_VERSION = <変化しうる版。protocol 2.7節の binding(HEAD SHA / TEMPLATE_HASH / STATE_ID 等)>
ISSUE_OR_PR    = <対象の Issue または PR>
REQUESTED_AT   = <依頼の時刻。時刻の権威は GitHub の created_at であり、本欄は参考値>
VALID_UNTIL    = <有効期限。protocol 2.7節の gate 別の TTL(標準)に基づく>
APPROVAL_USE   = <SINGLE_ATTEMPT | BOUNDED_RETRY>
```

```
APPROVAL_USE
  SINGLE_ATTEMPT   1 回の attempt で承認を消費する(protocol 2.7節の retry 方針が「1 回の attempt で消費」の gate)
  BOUNDED_RETRY    同一 target・同一 parameters・同一 version に限り、上限回数まで retry できる
                   (retry 方針が条件付きで retry 可の gate。上限回数を SCOPE に併記する)
```

#### 8.6.2 RECEIPT(受領証)

**USER の直接の操作(USER_DIRECT_TURN)を受けた実行者が、同一ターンで**、Issue または PR へ書く。
RECEIPT は**編集しない**(事後編集の検出のため、created_at と updated_at の一致を検査する)。

```
APPROVAL_RECEIPT
REQUEST_ID       = <対応する APPROVAL_REQUEST の REQUEST_ID>
APPROVAL_DECISION = <APPROVE | HOLD | REJECT>
RECEIPT_CHANNEL  = <DIRECT_INPUT | EXECUTOR_ISSUED_CONFIRMATION>
APPROVAL_SUMMARY = <承認内容の要約。PUBLIC_SANITIZED。正確な識別子は TARGET_IDENTITY / TARGET_VERSION に置く>
TARGET_IDENTITY  = <承認を受けた時点の対象の exact な識別子>
TARGET_VERSION   = <承認を受けた時点の版>
RECEIVED_AT      = <受領の時刻。時刻の権威は GitHub の created_at であり、本欄は参考値>
RECEIPT_STATE    = <APPROVED | NOT_APPROVED(APPROVAL_DECISION に従う。下記)>
```

```
RECEIPT_CHANNEL
  DIRECT_INPUT                     実行者のセッションへの、USER 本人の直接入力
  EXECUTOR_ISSUED_CONFIRMATION     実行者自身が発行した確認(確認ダイアログ等)への、USER 本人の回答
  ※ 他の AI セッションからの転送・管理者による要約・system reminder・background task の通知・
    context compaction 後の要約に残った記載は、いずれも USER_DIRECT_TURN ではない(protocol 2.7節)。
    これらを RECEIPT_CHANNEL として書いてはならない。

APPROVAL_DECISION
  APPROVE   承認する      HOLD   保留する      REJECT   却下する
  (8.1 の「推奨と理由」の 承認 | 保留 | 却下 に対応する。APPROVE 以外の RECEIPT は承認として扱わない)

RECEIPT_STATE(APPROVAL_DECISION と必ず一致させる)
  APPROVAL_DECISION = APPROVE          ->  RECEIPT_STATE = APPROVED
  APPROVAL_DECISION = HOLD / REJECT    ->  RECEIPT_STATE = NOT_APPROVED
  上記以外の組合せ(たとえば APPROVAL_DECISION = REJECT かつ RECEIPT_STATE = APPROVED)は、
  内部矛盾であり、**その RECEIPT は無効である**(fail-close。承認として読まない)。
  RECEIPT_STATE = APPROVED の RECEIPT だけが、承認として protocol 2.7節の状態遷移
  (REQUESTED -> APPROVED)の入力になりうる。NOT_APPROVED の RECEIPT は状態遷移を進めない
  (承認されなかったという記録であり、その gate は新しい APPROVAL_REQUEST からやり直す)。
  RECEIPT 作成後の状態遷移(EXECUTING / CONSUMED / EXPIRED / REVOKED / INVALIDATED_BY_TARGET_CHANGE。
  遷移の定義は protocol 2.7節)は、RECEIPT を編集せず、同じ REQUEST_ID を持つ追記の記録として残す
  (RECEIPT の編集は無効の根拠になるため)。
```

#### 8.6.3 REQUEST_ID

```
単純な連番は使わない。
STATE_ID(development_workflow.md 6.5節)と同様の、衝突耐性のある形式とする。

形式の例    <UTC 時刻(マイクロ秒まで)>-<ACTOR>-<NONCE>
```

同一の REQUEST_ID を別の gate へ再利用しない。再実行は新しい APPROVAL_REQUEST(新しい REQUEST_ID)からやり直す。

#### 8.6.4 GATE_TYPE の値集合

```
8.2 の gate 種別の識別子
  DESIGN_GATE / MERGE_GATE / PRODUCTION_CHANGESET_CREATE_GATE / PRODUCTION_CHANGESET_EXECUTE_GATE /
  ROLLBACK_GATE / RELEASE_BLOCKER_REMOVAL_GATE / ACTIVATION_GATE

protocol 2.7節の TTL・binding・retry の表に行がある gate のうち、8.2 に識別子が無いもの
  IAM_CHANGE_GATE(IAM 変更)/ DESTRUCTIVE_DELETE_GATE(破壊的削除)/
  PRODUCTION_LAMBDA_INVOKE_GATE(Production Lambda invoke)/ ISSUE_CLOSE_GATE(Issue close)
```

```
protocol 2.7節の表に TTL・binding・retry の行が無い gate(DESIGN_GATE / ROLLBACK_GATE /
RELEASE_BLOCKER_REMOVAL_GATE / ACTIVATION_GATE)を、新方式の対象へ含める時期と条件は
未決定である(protocol 2.7節)。本項はその決定を補わない。
```

#### 8.6.5 例(識別子は架空の値。実在の識別子・個人情報を書かない)

```
APPROVAL_REQUEST
REQUEST_ID      = 20260101T000000000000Z-DEVELOPER_A-0a1b2c3d
GATE_TYPE       = ISSUE_CLOSE_GATE
SCOPE           = Issue #9999 を close する
EXECUTOR        = DEVELOPER
TARGET_IDENTITY = Issue #9999
TARGET_VERSION  = STATE_ID 20260101T000000000000Z-DEVELOPER_A-EXAMPLE
ISSUE_OR_PR     = Issue #9999
REQUESTED_AT    = 2026-01-01T00:00:00Z
VALID_UNTIL     = 2026-01-02T00:00:00Z
APPROVAL_USE    = SINGLE_ATTEMPT

APPROVAL_RECEIPT
REQUEST_ID        = 20260101T000000000000Z-DEVELOPER_A-0a1b2c3d
APPROVAL_DECISION = APPROVE
RECEIPT_CHANNEL   = DIRECT_INPUT
APPROVAL_SUMMARY  = Issue #9999 の close を承認
TARGET_IDENTITY   = Issue #9999
TARGET_VERSION    = STATE_ID 20260101T000000000000Z-DEVELOPER_A-EXAMPLE
RECEIVED_AT       = 2026-01-01T00:05:00Z
RECEIPT_STATE     = APPROVED
```

#### 8.6.6 本項が定めないもの

```
・承認が有効である条件・状態遷移・TTL・binding・retry     -> protocol 2.7節
・read-only の preflight checker の実装                  -> 別の変更(Issue #332 Unit 1-B)。発効前は未使用
・hook への統合 / 日次の監査 workflow                      -> 別 Issue(Issue #332 の Unit 2 / Unit 3)
・本人性の完全な保証                                       -> 保証しない(protocol 2.7節の残余リスク)
```

## 9. 確認質問の要否

### 9.1 判定

```
質問しない(既存の判断から一意に決まる)

  Q-1  現行 policy が唯一の答えを定めている
  Q-2  同じ scope について人間が既に明示承認している
  Q-3  分類等が機械的に一意に決まる
  Q-4  実装の詳細であり、利用者から見た挙動・trade-off を変えない
```

```
質問する(推測で埋めてはいけない)

  Q-5  合理的な仕様選択肢が複数あり、既存方針から一意に決まらない
  Q-6  不可逆・高リスクな操作
  Q-7  Human Gate の対象
  Q-8  Production の mutation
  Q-9  policy 同士が衝突している
  Q-10 SSoT が曖昧・矛盾している
  Q-11 調査しても解消しない unknown を埋めなければ進めない
  Q-12 利用者・業務への影響や trade-off が既存判断から決まらない
```

```
FEWER_QUESTIONS != GUESSING
FEWER_QUESTIONS != HUMAN_GATE_BYPASS
```

### 9.2 UNKNOWN の扱い

```
GUESS = FORBIDDEN
```

```
順序

  1  調査して確定できるか        -> 調査する(質問より先)
  2  SSoT から解決できるか        -> 解決する
  3  なお曖昧で、進行に必須       -> 質問する
  4  なお曖昧で、進行に不要       -> UNKNOWN のまま明示して進む
```

```
4 が重要である。「分からないから全部聞く」も「分からないから決め打つ」も
避ける。進行に不要な UNKNOWN は UNKNOWN と書いて残してよい。

判断そのものが UNKNOWN に依存する場合は fail closed とし、
4節の UNKNOWN_STATE として FORENSIC で報告する。
```

### 9.3 質問の形式

```
Q     <決めるべきこと>
A案   <内容> / 影響
B案   <内容> / 影響
推奨  <どちらか> / 理由
```

```
「どうしますか」だけの質問を禁止する。
判断材料を作るのは質問する側の責務である。
```

---

## 10. 発効の境界(本文書に固有)

```
ACTIVATION_STATE      = 発効済み(2026-09-06 13:57 JST)
ACTIVATION_STATE_SSOT = Issue #184 の最新の durable な activation 記録
```

本文書の発効は、次をすべて終えたのち**人間の明示的な承認**をもって行われた。
同じ手順は、将来本文書を改訂して再発効する場合にも適用する。

```
docs review -> PR -> CI -> 人間の merge 承認 -> merge -> main CI
-> 周知 -> 人間の activation 承認
-> domain WIP 集約 read model の tracking Issue 作成と初期化
-> 発効
```

```
MERGE_IS_NOT_ACTIVATION = YES
RETROACTIVE_APPLICATION = NO
```

発効時点で既に作業者へ渡っている Instruction と進行中の作業は、完了まで
発行時点の契約で扱う(5.6)。

```
本節は本文書の migration contract であり、
将来のすべての governance 変更へ適用される一般規則ではない。
一般化が必要になった場合は、その時点で別途 Human 判断を得る。
```

### 周知する項目

```
1  本文書の所在と、それが正本とする範囲
2  NORMAL_REPORT の必須フィールド(2節)
3  BASELINE_INVARIANTS の書き方と baseline 一覧(3節)
4  FORENSIC 昇格の 16 条件と、mode の決定権が作業者にあること(4節)
5  AUTHORIZED_PHASES の enum と、未記載時は STOP すること(5節)
6  報告の転送契約(6節)
7  Human Gate の固定 4 節(8節)
8  確認質問の要否と UNKNOWN の扱い(9節)
9  発効日時と、遡及適用しないこと
```

## 11. post-merge / post-deploy の VERIFICATION_REQUIRED

```
VERIFICATION_REQUIRED_ON_POST_MERGE  = YES
VERIFICATION_REQUIRED_ON_POST_DEPLOY = YES
```

merge 後・deploy 後の状態遷移を含む Instruction には、次を**必須**とする。

```
VERIFICATION_REQUIRED = <観測すべき事象 | NONE>
```

書式は 1 行または箇条書き。**空欄は許さない。**

```
例  VERIFICATION_REQUIRED = 翌営業日 08:00 の判定記録で、
                            レンジが売買判断に使える銘柄の比率が改善していること
例  VERIFICATION_REQUIRED = NONE(.github と docs のみ。Production へ反映されない)
```

`NONE` と書けるのは、待つべき事象が**無いことを確認した**ときだけである。
分からない場合は名指しできるまで調べる。

```
★ この項目は Progress Status の判定に直結する。

  NONE なら issue_label_policy.md 7.4節により status:デプロイ済 を経由しない。
  指示側がこの 1 行を書く時点で「待ち先が無い」ことに気付ける
  (Issue #36 は待ち先の無い status:デプロイ済 のまま 4 日間見落とされ、
   Issue #209 は指示文が誤って status:マージ済 を指定していた)。
```

報告側は、指示の指定を**転記する**(`NONE` の場合も書く)。2節の
`NORMAL_REPORT` 必須フィールドに加えて必須とする。指示側が名指しした観測対象と、
報告側が到達した status を突き合わせられるようにするためである。

```
Instruction に VERIFICATION_REQUIRED が無い場合は、その旨を報告して確認する。
欠落は 2.3節の「違反」であり「省略」ではない。
```

```
★ 本節が定めるのは形式だけである。

  何を verification とするかの内容の正本は issue_label_policy.md 7.4節と
  各 Issue の Acceptance criteria であり、本文書へ複製しない。
```

---
## 変更履歴

| 日付 | 変更概要 |
|---|---|
| 2026-09-06 | 新規作成(Issue #184)。作業 AI・ChatGPT・人間の間のメッセージ形式に正本が無く、Instruction ごとに報告項目が定義されていたため、「Instruction 側が毎回フィールドを書き下ろす」「Worker 側が ISSUE_STATE_SNAPSHOT をチャット報告へ再掲する」という二重化が構造的に発生していた(Issue #177 の 7 コメント 141,409 文字のうち、機械可読キー 659 出現中 146 出現が毎回同一値)。(1)圧縮してよい範囲を channel で分け、durable な snapshot の必須項目は削らないことを明記した(`COMPACT_REPORT != SSOT_WRITEBACK_OMISSION`)。(2)Worker の完了報告を `FIXED_SCHEMA_NOT_FIXED_LENGTH` として 11 の論理フィールドで固定し、Production 関連 Instruction のみ `PRODUCTION_CHANGED` を追加必須とした。`CHANGED_STATE = NONE` は有効な報告だが、state を変えたのに `DURABLE = NONE` は契約違反とした。(3)`BASELINE_INVARIANTS` を導入し、8 つの baseline を定義した。baseline 名の省略と、逸脱があるのに `UNCHANGED` と書くことを禁止した。phase enum とは `MANY_TO_ONE` とし、無理に 1 対 1 へ揃えない。(4)FORENSIC 昇格条件を 16 定め、`REPORT_MODE_OWNER = WORKER`(Instruction は NORMAL を強制できない)、迷ったら FORENSIC(FAIL_VERBOSE)とした。**短くするために証拠を捨てる設計を禁止**している。(5)`AUTHORIZED_PHASES`(11 phase + 補助 permission)を定め、`UNLISTED_PHASE = NOT_AUTHORIZED` / 未記載は `INSTRUCTION_INVALID` として STOP することとした。暗黙の既定を置くと記載漏れが既成事実になるためである。`AUTHORIZED_PHASES != HUMAN_GATE_APPROVAL` および `!= STATE_WRITE_PERMISSION_AUTOMATIC_GRANT` を明記した。(6)報告が人間により手作業で転送される前提を正本化し、一括コピー可能性を要求した(chatgpt_collaboration_protocol.md 4.5 が明示的に対象外としていた側)。(7)Human Gate の提示を固定 4 節 + AUDIT_INFO 分離とし、exact 承認では識別子を承認対象の本文へ残すこととした。**`APPROVAL_UNIT_CONSOLIDATION = NO` であり承認単位は 1 つも統合・緩和していない。** (8)確認質問の要否(Q-1〜Q-12)と UNKNOWN の扱い(調査 -> SSoT -> 質問 -> 明示保留)を定め、`GUESS = FORBIDDEN` とした。**本文書は形式の正本であり、承認の要否・作業の可否・WIP・label の規則はいずれも他文書が正本で、複製していない。** 作成時点で `NEW_CONTRACT_ACTIVE = NO` であり、merge だけでは発効しない。判定ロジック・通知内容・保存データ形式・Production 挙動はいずれも変更していない |
| 2026-09-06 | 発効状態を現況へ同期し、役割名を製品非依存へ改めた(Issue #190)。0節と 10節の `NEW_CONTRACT_ACTIVE = NO` を発効済み(2026-09-06 13:57 JST)へ更新し、`ACTIVATION_STATE_SSOT = Issue #184 の最新の durable な activation 記録` を明記した。**静的な文書を、変わりうる発効状態の唯一の根拠にしない**方式(#185 が development_workflow.md 2.6 節へ適用したもの)を踏襲している。あわせて channel 名を役割ベースへ改め(`C-1 開発者 -> 管理者` / `C-3 管理者 -> 利用者`)、`READY_FOR` の例を `MANAGER_PR_REVIEW` へ、参照先ファイル名を user_manager_collaboration_protocol.md へ更新した。**報告 schema・FORENSIC 16 条件・BASELINE_INVARIANTS・AUTHORIZED_PHASES・Human Gate の提示形式・確認質問ポリシーはいずれも変更していない。** 変更履歴の過去エントリも書き換えていない。コード・Production 挙動の変更なし |
| 2026-09-07 | post-merge / post-deploy の Instruction と報告へ `VERIFICATION_REQUIRED = <項目 | NONE>` を必須項目として追加した(11節を新設 / 2.2節へ条件付き必須を追記。Issue #220)。指示側がこの 1 行を書く時点で「待つべき事象が無い」ことに気付けるようにするためであり、#36(待ち先の無い status:デプロイ済 が 4 日滞留)と #209(指示文が誤って status:マージ済 を指定していた)の両方に効く。**Instruction 側の必須項目を定める文書は本書である**(development_workflow.md 2.5節は回答の冒頭 3 行のみを定め、Instruction の必須項目を列挙していない。user_manager_collaboration_protocol.md 4.5節は出力形式の規定である)ため本書へ置き、他文書へは複製しない。★ **新設は 11節とし、既存の節番号を繰り下げていない**。他文書から本書の 4節 / 8節 / 10節への参照が実在するため(development_workflow.md と user_manager_collaboration_protocol.md の計 4 箇所)、途中への挿入はそれらの参照を無効にする。何を verification とするかの内容の正本は issue_label_policy.md 7.4節と各 Issue の Acceptance criteria である。**既存の NORMAL_REPORT 必須フィールド・BASELINE_INVARIANTS・FORENSIC の昇格条件・AUTHORIZED_PHASES・報告の転送契約・Human Gate の提示フォーマット・確認質問の要否・発効の境界はいずれも変更していない。** docs のみの変更であり、コード・Production 挙動の変更なし |
| 2026-09-12 | 8節へ 8.5「承認・判断の記録 field」を新設した(Issue #337)。`DECIDED_BY` / `APPROVED_BY` / `RECORDED_BY` / `DECIDED_AT` は運用で 100 件以上の Issue に使われていたが docs 全体で定義が 0 件であり、書式も意味差も各自の判断になっていた。MEANING / REQUIRED_WHEN / AUTHORITY_SEMANTICS を定め、★ **判断の帰属(`DECIDED_BY`)と操作の許可(`APPROVED_BY`)を区別**した。★ **両方を常に必須にしない**(同じ事実が 2 つの field へ重複し、どちらが操作の許可か読み取れなくなるため)。★ **`DECIDED_BY = USER` は利用者本人であることを機械的に保証しない**ことを明記した(全セッションが同一の GitHub identity で投稿する。本人性の保証は Issue #332 の論点であり本項では解決しない)。★ **本項は形式だけを定める。承認の要否は user_manager_collaboration_protocol.md 2節と development_workflow.md 10節が正本であり複製していない。** **2.2 の NORMAL_REPORT 必須 11 field・3節の BASELINE_INVARIANTS・4節の FORENSIC 昇格条件・5節の AUTHORIZED_PHASES・6節の転送契約・8.1〜8.4 の提示フォーマットと `APPROVAL_UNIT_CONSOLIDATION = NO`・11節の VERIFICATION_REQUIRED はいずれも変更していない。** docs のみの変更であり、コード・Production 挙動の変更なし |
| 2026-09-13 | 8節へ **merge 判断の提示項目を実体として受け入れた**(Issue #345)。0節は発効後の正本を本文書 8節と宣言していたが、**user_manager_collaboration_protocol.md 3.7節の 11 項目が本文書へ移っておらず**、宣言と実体が食い違っていた。8.1節の固定 4 節はそのままに、**各節へ書くもの(MERGE_GATE の場合)**を追加し、「推奨と理由」へ `REVIEW_VERDICT` と `REVIEW_KIND` の併記・`MERGE_READY` の値・残課題が merge を止めるかどうかを含めること、「承認すると起きること」「この承認では起きないこと」で**本番への影響と他 Issue への影響を表す**こと(そのための独立した項目を作らない)、AUDIT_INFO へ `INDEPENDENT_REVIEW_SNAPSHOT` と `REVIEW_INPUT_EVIDENCE` を置き**独立レビューを行った場合に省略しない**ことを明記した。あわせて 3.7節から移した注記(**この形式を Markdown の表へ固定しない**。項目が揃っていることが要件である)と、**merge 可否の判断の中身は protocol 3.7節が正本である**という 1 行の pointer を置いた。8.2節の `MERGE_GATE` 行の「AUDIT_INFO へ分離してよいもの」へ独立レビューの snapshot URL と review 入力の identity を加えた(**「承認対象」列の PR 番号 + exact PR head SHA は変更していない**)。8.4節の既存の `MERGE_GATE` の例へ同じ項目を追記した(例を増やしていない)。**固定 4 節の構成・「起きないこと」を必須とする理由・8.3節の `APPROVAL_UNIT_CONSOLIDATION = NO`・8.5節の記録 field・他の gate 種別の行・2.2節の報告 schema・3節・4節・5節・6節・11節はいずれも変更していない。**見出し(anchor)を 1 つも変えていないため `policy_registry.yaml` の既存 entry は有効なままである。docs のみの変更であり、コード・Production 挙動の変更なし |
| 2026-09-13 | 8.1節へ **利用者向けの説明の水準を指す参照 1 行**を追加した(Issue #357)。8節は承認時に何を必ず提示するかを定めるが、**その提示を利用者が理解できる形にするための規則**(user_manager_collaboration_protocol.md 1.6節)への入口が無かった。**説明ルールの本文は複製していない**(二重管理しない。利用者判断)。1 行の pointer のみであり、**固定 4 節・gate 種別の表・例・8.3節・8.5節・見出し(anchor)はいずれも変更していない。** docs のみの変更であり、コード・Production 挙動の変更なし |
| 2026-09-19 | 8.6節「承認要求(APPROVAL_REQUEST)と受領証(RECEIPT)の機械可読形式」を新設した(Issue #332 Unit 1-A)。承認が「誰の直接の操作か・何に対する承認か・いつ有効か」を検査できるよう、APPROVAL_REQUEST(REQUEST_ID / GATE_TYPE / SCOPE / EXECUTOR / TARGET_IDENTITY / TARGET_VERSION / ISSUE_OR_PR / REQUESTED_AT / VALID_UNTIL / APPROVAL_USE)と RECEIPT(REQUEST_ID / APPROVAL_DECISION / RECEIPT_CHANNEL / APPROVAL_SUMMARY / TARGET_IDENTITY / TARGET_VERSION / RECEIVED_AT / RECEIPT_STATE)の固定キー・固定値集合、REQUEST_ID の生成方式(単純連番を使わず、STATE_ID と同様の衝突耐性のある形式)、GATE_TYPE の値集合、架空値の例を定めた。RECEIPT は編集しない(事後編集の検出のため)。RECEIPT_STATE は APPROVAL_DECISION と一致させ(APPROVE のみ APPROVED、HOLD / REJECT は NOT_APPROVED)、食い違う RECEIPT は無効とする。以後の状態遷移は RECEIPT を編集せず追記の記録として残す。**本節は形式だけを定め、承認が有効である条件・状態遷移・TTL・binding は user_manager_collaboration_protocol.md 2.7節が正本である。** **本改訂は発効しない**(発効状態の正本は `HUMAN_GATE_AUTHENTICITY_ACTIVATION_STATE_SSOT` = Issue #332 の最新の durable な activation 記録。発効前は 8.1〜8.5 に従い、旧運用を継続する)。**8.1〜8.5 の提示形式・記録 field・8.5 の「本人性を保証しない」の記述はいずれも変更していない**(本人性は 8.6節でも保証しない)。protocol 2.7節の表に行が無い gate の新方式への含め方は未決定であり、AI が補っていない。設計の根拠は Issue #332 の v3 最終版(issuecomment-5737842742。DECIDED_BY = USER、MANAGER 経由のチャット指示として記録)。docs のみの変更であり、コード・Production 挙動の変更なし |
| 2026-10-20 | 完了報告の例の `READY_FOR = MANAGER_PR_REVIEW` を `READY_FOR = REVIEWER_INDEPENDENT_REVIEW` へ改めた(Issue #363)。MANAGER / REVIEWER の分離(#353)の後、PR 作成後の次工程は REVIEWER の独立レビューであり、MANAGER はその trigger を引く役割のため(`READY_FOR` は例示の欄で、語彙を固定する規則ではない)。2026-09-06 の変更履歴の旧表現は historical record として変更していない。**新しい規則は足していない**。docs のみの変更であり、コード・Production 挙動の変更なし |
| 2026-11-30 | 5.3節の `MERGE_ALLOWED` と承認の関係を、user_manager_collaboration_protocol.md 2.6節(merge の実行者の正本)に合わせた(Issue #5。USER 決定 2026-11-29・2026-11-30)。8節の提示形式・8.6節・10節は変更していない。docs のみの変更であり、コード・Production 挙動の変更なし |
