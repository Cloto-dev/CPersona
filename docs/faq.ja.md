<!-- i18n-source: docs/faq.md@blob:74a89eab6d49e83e57f0f8b6ca1c071e5059a17f -->

# FAQ { #faq }

> **対象: CPersona {{ version_line }}**。本番運用者から実際に寄せられた質問 (匿名化済み) をもとに作成しています。ここでの回答は簡潔にまとめています。正式な詳細は [挙動契約](behavior-contracts.md) と [運用 Runbook](operations.md) にあります。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

---

### なぜ `recall` は最良の一致を*末尾*に返すのですか？ { #why-does-recall-return-the-best-match-last }

これは意図的な契約です。結果はスコアの昇順に並べられるため、最も強い記憶が注入されたコンテキストの末尾に配置されます。ここは LLM が最も強く注意を向ける位置です ("lost in the middle")。hit@k を評価する場合は末尾から数えてください。先頭から計測すると数値が反転します。`recall_with_context` は異なり、時系列にマージした結果を返します。
→ [挙動契約 §1](behavior-contracts.md#1-recall-return-order-last-is-best)

### 最新の決定が古い決定に負け続けます。新しいものを優先させるにはどうすればよいですか？ { #my-newest-decisions-keep-losing-to-older-ones-how-do-i-make-recency-win }

優先順位は次のとおりです。

1. **見落としてはならない事実については recall に依存しないでください。** 現在の決定は決定論的に注入される場所 (`CLAUDE.md` またはシステムプロンプト) に配置し、記憶は*常に発火*しなければならないものではなく、*問い合わせを受けた*内容のために使用してください。
2. **追記ではなく上書きしてください。** 置き換えられた決定を `update_memory` で更新してください。すでに存在しない古い決定が勝つことはありません。
3. そのうえで、任意で [事前分布](PRIOR_FUNCTION_DESIGN.md) の経過時間重みである `CPERSONA_PRIOR_AGE_RATE` を設定します。これにより、古い記憶を削除することは決してなく、品質ゲートを通過した行の中で新しい記憶をより上位に並べることができます。係数を決定するための計測が完了するまで、既定はオフです。2.6.0a7 以降、`CPERSONA_CONFIDENCE_ENABLED=true` は順位付けに時間を織り込まなくなりました。各行の横に `confidence` 値を返すのみです。

→ [recall に頼らないという選択](operations.md#when-not-to-rely-on-recall)

### `CPERSONA_CONFIDENCE_ENABLED=false` は「一時的に無効化された」機能ですか？ { #is-cpersona_confidence_enabledfalse-a-temporarily-disabled-feature }

いいえ。何かが壊れているために無効化されているフラグではなく、保守的な出荷時の既定値です。confidence は順位付けのセマンティクスを変えるため、オプトインで出荷されています。本番環境で使用されています。メンテナ自身のインスタンスでも、confidence をオンにして `rsf` を運用しています。2.6.0a7 以降、有効化しても各行に `confidence` 値を追加するのみです。以前のリリースにおける再ソートと confidence ゲートは、`CPERSONA_CONFIDENCE_ORDERING=legacy` で復元できます。
→ [挙動契約 §2](behavior-contracts.md#2-confidence-scoring-overrides-the-fusion-mode)

### Markdown ファイルの索引を CPersona と同期し続けるにはどうすればよいですか？ { #how-do-i-keep-an-index-of-markdown-files-in-sync-with-cpersona }

組み込みのファイルウォッチャーも upsert もありません。CPersona は受動的なサーバーであり、取り込みは呼び出し側が主導します。サポートされるパターンは 2 つあります。(A) 索引専用の `agent_id` を用意し、変更時に丸ごと再構築する方式。同期していることが証明可能であり、差分ロジックも不要であるため、まずこちらを推奨します。(B) 呼び出し側でコンテンツハッシュの台帳を管理し、変更されたチャンクに対して `update_memory` を使う方式。落とし穴が 1 つあります。同じ `msg_id` で*変更された*内容を再保存すると、更新されずに**スキップ**され、何も通知されません。
→ [コーパス索引と同期のパターン](importing.md#corpus-indexing-and-sync-patterns)

### 日本語 (またはその他の CJK) コーパス向けに何をチューニングすべきですか？ { #what-should-i-tune-for-a-japanese-or-other-cjk-corpus }

`CPERSONA_RECALL_MODE=rsf` を設定してください。必要なのはそれだけです。rsf モードは、主に FTS5 の弱い CJK トークン化を補うために存在します。既定の埋め込みモデルは、クエリと記憶が固有名詞または識別子のアンカーを共有している場合に強く、純粋な概念の一致では弱い傾向を想定してください。具体的なアンカー語を含めてクエリを表現するのが適切な適応策です。
→ [日本語 / CJK コーパス](operations.md#japanese-and-cjk-corpora)

### recall の返却件数が少なすぎます。ゲートを広げる設定はどれですか？ { #recall-returns-too-few-results-which-knob-actually-widens-the-gate }

`set_recall_precision(agent_id, "lenient")` です。既定の融合モードでは、実質的にこれが*唯一*のポリシー設定です。`CPERSONA_AUTOCUT_MIN_RESULTS` は `rsf` または `rrf` では何も行いません。autocut はランク融合スコアに対して意図的に作用しないためです。融合ゲートを完全に無効化するのは最終手段です。
→ [recall のチューニング](operations.md#tuning-recall)

### コーパスが `CPERSONA_MAX_MEMORIES` を超えて増えるとどうなりますか？ { #what-happens-when-the-corpus-grows-past-cpersona_max_memories }

何も削除されず、何も壊れません。この定数は保存上限ではなく、*ベクトルスキャンウィンドウ*です。ウィンドウより古い行も FTS およびキーワードチャネル経由で到達可能であり、アーカイブ処理は不要です。意味でも到達できるようにするには、`CPERSONA_VECTOR_REACH` をウィンドウより大きく設定するか、far seats (`CPERSONA_FAR_SEATS_ENABLED`) を有効にします。ウィンドウ自体を拡大する設定にはコストが伴います。実測では、古い回答で 5 ポイント得る代償として、最近の回答で NDCG@10 が 20 ポイント低下しました。
→ [挙動契約 §4](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)

### `archive_episode` はどの頻度で実行すべきですか？一括バックフィルに悪影響はありますか？ { #how-often-should-archive_episode-run-and-does-bulk-backfill-hurt }

想定される実行頻度は、1 セッションにつき 1 エピソード、セッション終了時です。

既定の設定では、バックフィルは無害です。問題になるのは、エピソード境界ペナルティ (2.6.0a7 以降、既定でオフ) を有効にしている場合のみです。このペナルティは、古い記憶を下限で半減させることで現在のセッションの記憶を緩やかに優先します。境界は最新エピソードのタイムスタンプになるため、ペナルティを有効にしていると、**過去の会話を一括インポートした際に境界がインポート時刻へ移動し、それより古いものすべてにペナルティがかかります**。エピソードのバックフィルを行わないか、実行中はペナルティをオフ (`CPERSONA_EPISODE_PENALTY_ENABLED=false`) のままにしてください。
→ [挙動契約 §3](behavior-contracts.md#3-episode-boundary-penalty)

### `lock_memory` を使うと記憶の順位が上がりますか？ { #does-lock_memory-make-a-memory-rank-higher }

いいえ。ロックは削除および編集から保護する機能です。順位付けには影響せず、ロックされた記憶でも recall で負けることがあります。「決して失われてはならない」→ ロック。「常にコンテキストに含まれていなければならない」→ 決定論的な注入。プロファイル (`update_profile`) も、そのようなチャネルではありません。
→ [挙動契約 §9](behavior-contracts.md#9-lock_memory-protects-it-does-not-boost) /
[§7](behavior-contracts.md#7-profile-rows-carry-no-score)

### 運用コンテキストを設定する必要がありますか？ { #do-i-need-to-configure-the-operating-context }

単一クライアント・単一エージェント構成では不要です。未設定のままにしておくのが正しい状態であり、設定漏れではありません。`operating-context.toml` は、1 台のサーバーに対して*複数*の MCP クライアントを運用し、共通の運用指示と project-id レジストリをすべてのクライアントに配布したい運用者のために存在します。
→ [サーバー供給の運用コンテキスト](OPERATING_CONTEXT_DESIGN.md)

### データベースを安全にバックアップするにはどうすればよいですか？ { #how-do-i-back-up-the-database-safely }

WAL を使用しているため、サーバー稼働中の単純な `cp` では安全にバックアップできません。`sqlite3 ... ".backup ..."` または `VACUUM INTO` を使用するか、サーバーを停止してから `.db` ファイルを `-wal` および `-shm` ファイルとあわせてコピーしてください。それを補完する形で、月に一度 `export_memories` による JSONL 出力を行ってください。稼働中のデータベースはクラウド同期フォルダの外に配置してください。
→ [バックアップとリストア](operations.md#backup-and-restore)

### 埋め込みサーバーが停止したことに気づくにはどうすればよいですか？ { #how-do-i-notice-the-embedding-server-died }

自分で検知する必要はありません。縮退した recall には `advisory` フィールドが付与されます (エージェントにこれを表示するよう指示してください)。行を書き込む `store` は `embedded: true|false` を報告し、`check_health(fix=true)` は停止中に書き込まれた行を修復します。
→ [埋め込みサーバー停止の検知](operations.md#detecting-a-dead-embedding-server)

### CPersona にはどのバージョンの SQLite が必要ですか？ { #which-sqlite-does-cpersona-need }

サーバーを実行する Python にリンクされた SQLite 3.34 以上が必要です。全文索引は 3.34 で初めて導入された FTS5 の trigram トークナイザを使用します。`python3 -c "import sqlite3; print(sqlite3.sqlite_version)"` で確認してください。これより古い SQLite では、初回起動時に `no such tokenizer: trigram` で停止します。より新しい SQLite でビルドされた Python 上でサーバーを実行するか、`CPERSONA_FTS_ENABLED=false` を設定してその索引をスキップしてください。スキップした場合、記憶に対するキーワード検索は `LIKE` スキャンにフォールバックし、エピソードに対してはキーワード検索が行われなくなります。
→ [はじめに: 前提条件](getting-started.md#prerequisites)

### 言語モデルなしで動作することで CPersona は弱くなりますか？ { #does-working-without-a-language-model-make-cpersona-weaker }

計測が行われた共通ベンチマーク上では、弱くなりません。OmniMemEval の LongMemEval-S パイプラインにおいて、`pro` モードの CPersona 2.6.11 は 500 問中 89.60% に正答しました。同じ表には言語モデルを使って記憶を構築するシステムも含まれており、その最上位のシステム (91.20%) も実行中に言語モデル呼び出しを行っていません。CPersona が省いているのは、記憶の書き換えや事実への統合など、保存されたテキストに対してモデルにしか行えない処理です。これらは呼び出し側のエージェントが行います。これらのモードが LongMemEval-S 上で開発されたという事実をはじめ、数値の限界もあわせて記載しています。
→ [主張の確認](claims.md)

### CPersona が LLM を使って記憶を統合・要約することは今後ありますか？ { #will-cpersona-ever-merge-or-summarize-memories-with-an-llm }

いいえ。*サーバーは生成モデルを決して呼び出さない*というのは、中核となる不変条件です。モデルへの通信は埋め込み呼び出しのみであるため、記憶自体には API コストが追加されず、決定論的に保たれます。

今後の系で予定されている検索側の機能は、決定論的な SQL と純粋関数の処理の範囲内にとどまり、生成テキストではなく参照追跡可能な結果を返し、元となる記憶を変更または置換することは決してありません。意味的な要約は引き続き呼び出し側のエージェントの役割であり、その結果の格納先が `archive_episode` です。

### CPersona を使うためにスポンサーになる必要はありますか？ { #do-i-have-to-sponsor-anything-to-use-cpersona }

いいえ。MIT ライセンスで提供されており、スポンサーになっていない人に対して制限されるものは何もありません。有料プランやスポンサー限定ビルドはなく、issue のトリアージにも影響しません。[支援について](sponsorship.md) では、支援によって得られるものと得られないものを説明し、費用をかけずに協力する方法を一覧にしています。
