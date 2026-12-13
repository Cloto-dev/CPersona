<!-- i18n-source: docs/faq.md@blob:68f6211878d8bf6aacdfa5b7cf7186c79eb492cb -->

# FAQ

> **対象: CPersona {{ version_line }}**。実運用のオペレーターから実際に寄せられた質問
> (匿名化済み) をもとにしています。ここには短い回答だけを置きます。正確な詳細は
> [挙動契約](behavior-contracts.md) と [運用 Runbook](operations.md)
> (どちらも英語が原文) にあります。

---

### なぜ `recall` は最良のマッチを*最後*に返すのですか？ { #why-does-recall-return-the-best-match-last }

意図して決めた契約です。結果はスコアの昇順で並び、スコアが最も高い記憶が、注入する
コンテキストの末尾、つまり LLM が最も強く注意を向ける位置 ("lost in the middle") に来ます。
hit@k を評価するときは**末尾から**数えてください。先頭から数えると数値が
反転します。`recall_with_context` は別の契約で、時系列で併合した結果を返します。
→ [契約 §1](behavior-contracts.md#1-recall-return-order-last-is-best)

### 最新の決定が古い決定より下位になり続けます。新しさを優先するにはどうすればよいですか？ { #my-newest-decisions-keep-losing-to-older-ones-how-do-i-make-recency-win }

優先する順に挙げます。

1. **見落としてはならない事実は recall に頼らない**。現行の決定は決定的に
   注入される場所 (`CLAUDE.md` / system prompt) に置き、記憶は「問われたときに
   見つかるべきもの」に使います。
2. **追記でなく上書きする**。置き換えた決定は `update_memory` で書き換えます。
   検索の対象に残っていない古い決定が上位になることはありません。
3. その上で必要なら、[事前分布](PRIOR_FUNCTION_DESIGN.md) の経過時間の重み
   `CPERSONA_PRIOR_AGE_RATE` を設定します。品質ゲートが通した行の中で新しい記憶を
   上位に配置し、古い記憶を除くことはありません。率の値を決める計測が済むまで、既定では無効です。
   2.6.0a7 からは `CPERSONA_CONFIDENCE_ENABLED=true` はランキングに時間を混ぜず、
   各行の横に `confidence` の値を返すだけです。

→ [recall に頼らないという選択](operations.md#when-not-to-rely-on-recall)

### `CPERSONA_CONFIDENCE_ENABLED=false` は「一時的に無効化された」機能ですか？ { #is-cpersona_confidence_enabledfalse-a-temporarily-disabled-feature }

いいえ。壊れているから無効なのではなく、慎重に選んだ出荷時の既定です。confidence は
ランキングの意味を変えるため、opt-in で出荷しています。本番でも使われています
(メンテナ自身のインスタンスは `rsf` + confidence on で運用)。2.6.0a7 からは、
有効にしても各行に `confidence` の値が加わるだけです。
`CPERSONA_CONFIDENCE_ORDERING=legacy` で、以前のリリースの再ソートと confidence による
ゲートに戻ります。
→ [契約 §2](behavior-contracts.md#2-confidence-scoring-overrides-the-fusion-mode)

### Markdown ファイル群の索引を CPersona と同期し続けるには？ { #how-do-i-keep-an-index-of-markdown-files-in-sync-with-cpersona }

ファイル監視も upsert も組み込まれていません。CPersona は受け身のサーバーで、
記憶の投入は常に呼び出し側が行います。サポートされるパターンは 2 つです。(A) 索引
専用の `agent_id` を割り当て、変更時に全体を再構築する方法 (最初に勧める方法です。差分の処理が
要らず、常に元のファイルと一致していることを証明できます)。(B) 呼び出し側で content-hash
の一覧を持ち、変わったチャンクを `update_memory` で更新する方法。唯一の落とし穴は、*変更
した*内容を同じ `msg_id` でもう一度 store しても、**何も知らされずに skip** され、
更新されないことです。
→ [コーパス索引パターン](importing.md#corpus-indexing-and-sync-patterns)

### 日本語 (CJK) コーパスでは何を設定すべきですか？ { #what-should-i-tune-for-a-japanese-or-other-cjk-corpus }

`CPERSONA_RECALL_MODE=rsf` を設定します。追加の設定は不要です。rsf モードは、FTS5 の
CJK のトークナイズが弱い点を補うためにあります。既定の埋め込みモデルには、クエリと記憶に
共通の固有名詞や識別子があると強く、語彙が重ならない純粋な概念の一致には
弱いという性質があります。クエリに具体的な手がかりの語を入れるのは正しい対処です。
→ [日本語 / CJK コーパス](operations.md#japanese-and-cjk-corpora)

### recall の結果が少なすぎます。効果がある設定はどれですか？ { #recall-returns-too-few-results-which-knob-actually-widens-the-gate }

`set_recall_precision(agent_id, "lenient")` です。既定の fusion mode では、実質的に
*唯一*のポリシー設定です。`CPERSONA_AUTOCUT_MIN_RESULTS` は `rsf` /
`rrf` では何もしません (autocut はランク融合のスコアでは意図的に働きません)。
fused gate 全体を無効にするのは最後の手段です。
→ [recall のチューニング](operations.md#tuning-recall)

### コーパスが `CPERSONA_MAX_MEMORIES` を超えたらどうなりますか？ { #what-happens-when-the-corpus-grows-past-cpersona_max_memories }

何も削除されず、異常も発生しません。この定数は*ベクトルの走査窓*であって、保存の上限では
ありません。窓より古い行も FTS と keyword の経路からは届き、アーカイブの運用は不要です。
意味でも届かせたいときは、`CPERSONA_VECTOR_REACH` を窓より大きく設定するか、
窓の外の席 (`CPERSONA_FAR_SEATS_ENABLED`) を有効にしてください。窓そのものを大きくするのはコストを伴う設定です。
実測では、新しい答えで NDCG@10 を 20 ポイント失い、古い答えで 5 ポイント得ました。
→ [契約 §4](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)

### `archive_episode` はどの頻度で？過去分の一括投入は害がありますか？ { #how-often-should-archive_episode-run-and-does-bulk-backfill-hurt }

想定している頻度は、セッションの終了ごとに 1 件です。

既定の設定なら、過去分を一括投入しても害はありません。問題になるのは、
エピソード境界ペナルティ (2.6.0a7 から既定で無効) を有効にしている場合だけです。
このペナルティは現在のセッションの記憶を緩やかに優先します (境界より古い記憶は下限で
半減)。境界は最新のエピソードのタイムスタンプなので、ペナルティが有効だと
**過去の会話を一括投入すると境界が投入時刻に動き、それより古いすべての記憶が
ペナルティの対象になります**。エピソードの backfill はしないか、する間は
ペナルティを無効のまま (`CPERSONA_EPISODE_PENALTY_ENABLED=false`) にしてください。
→ [契約 §3](behavior-contracts.md#3-episode-boundary-penalty)

### `lock_memory` で記憶の順位は上がりますか？ { #does-lock_memory-make-a-memory-rank-higher }

いいえ。lock は削除・編集からの保護です。ランキングには影響せず、locked でも
recall で下位になることはあります。「失われては困る」なら lock、「常にコンテキストに
あってほしい」なら決定的な注入です。

プロフィール (`update_profile`) は、いつも上位に出る経路ではありません。確実に上位に
出るのは、confidence scoring を on にして `CPERSONA_CONFIDENCE_ORDERING=legacy` に
した時だけです。既定の並べ方ではスコアを持たずに最後に並び、コーパスが埋まっていると
`limit` で切られます。行が 50 件未満のプールでは、プロフィール行はそもそも返りません。
→ [契約 §7](behavior-contracts.md#7-profile-rows-carry-no-score) /
[§9](behavior-contracts.md#9-lock_memory-protects-it-does-not-boost)

### operating context は設定が必要ですか？ { #do-i-need-to-configure-the-operating-context }

単一クライアント・単一エージェント運用なら不要です。未設定が正しい状態であって、
欠落ではありません。`operating-context.toml` は、1 つのサーバーに*複数の* MCP
クライアントを接続し、共通の運用指示と project-id レジストリを全クライアントに
配りたいオペレーターのための道具です。
→ [OPERATING_CONTEXT_DESIGN](OPERATING_CONTEXT_DESIGN.md)

### データベースを安全にバックアップするには？ { #how-do-i-back-up-the-database-safely }

サーバーの稼働中に単純に `cp` するのは不可です (WAL のため)。`sqlite3 ... ".backup ..."`
か `VACUUM INTO` を使うか、サーバーを止めて `.db` を `-wal` / `-shm` ごとコピー
してください。月次の `export_memories` JSONL を併用し、稼働中の DB は
クラウド同期フォルダの外に置きます。
→ [バックアップとリストア](operations.md#backup-and-restore)

### 埋め込みサーバーが止まったことに気づくには？ { #how-do-i-notice-the-embedding-server-died }

独自に監視する必要はありません。劣化中の recall には `advisory` フィールドが付き
(エージェントに表示させてください)、行を書いた `store` は `embedded: true|false`
を報告し、`check_health(fix=true)` が停止中に書かれた行を修復します。

ただし `embedded` だけを監視しないでください。`skipped` や `rejected` の store は
このキーを持たないため、コーパスに既にある内容を再 store しても、encoder に
ついては何も分かりません。また、`check_health` が正常なだけでは、エンドポイントが
動いている証明になりません。
→ [埋め込みサーバー停止の検知](operations.md#detecting-a-dead-embedding-server)

### CPersona にはどの SQLite が要りますか？ { #which-sqlite-does-cpersona-need }

サーバーを動かす Python が使う SQLite が 3.34 以上である必要があります。全文索引は
FTS5 の trigram トークナイザーを使い、これは SQLite 3.34 で導入されました。
`python3 -c "import sqlite3; print(sqlite3.sqlite_version)"` で確かめられます。
それより古い SQLite では、最初の起動が `no such tokenizer: trigram` で止まります。
新しい SQLite を使う Python でサーバーを動かすか、`CPERSONA_FTS_ENABLED=false` で
その索引を作らないようにしてください。その場合、記憶のキーワード検索は `LIKE`
スキャンにフォールバックし、エピソードではキーワード検索が使えません。
→ [はじめに: 前提条件](getting-started.md#prerequisites)

### 言語モデルを使わずに動くことで CPersona は弱くなりますか？ { #does-working-without-a-language-model-make-cpersona-weaker }

計測した共通ベンチマークでは弱くなっていません。OmniMemEval の
LongMemEval-S パイプラインでは、`pro` モードの CPersona 2.6.11 が 500 問中
89.60% に正答しました。同じ表には言語モデルで記憶を構築するシステムも含まれて
おり、首位のシステム (91.20%) も実行時に言語モデルを呼んでいませんでした。
CPersona が行わないのは、記憶の書き換えや事実への統合など、保存されたテキストに
対してモデルにしかできない処理です。その処理は呼び出し側エージェントが行います。
各モードが LongMemEval-S 上で開発された点をはじめ、これらの数値の限界は数値と
あわせて記載しています。
→ [主張の確認](claims.md)

### 今後、CPersona が LLM で記憶を統合・要約することはありますか？ { #will-cpersona-ever-merge-or-summarize-memories-with-an-llm }

来ません。*サーバーは生成モデルを呼ばない*ことは、変えることのない基本方針です。
モデルとの通信は embedding だけなので、記憶自体に API コストがなく、決定論的に
動きます。

今後の系列で計画されている想起側の機能も、決定論的な SQL と純関数の範囲に留まります。
生成した文ではなく出典をたどれる結果を返し、元の記憶を書き換えも置き換えもしません。
意味的な要約は従来どおり呼び出し側エージェントの役割で、その結果の保存先が
`archive_episode` です。

### 支援しないと CPersona は使えませんか？ { #do-i-have-to-sponsor-anything-to-use-cpersona }

いいえ。MIT ライセンスで、支援していない利用者に対して提供を制限することは
ありません。有料ティアも、支援者限定ビルドも無く、issue の扱いにも影響しません。
[支援について](sponsorship.md)に、支援で得られるもの・得られないものと、費用のかからない
助け方を書いています。