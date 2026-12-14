<!-- i18n-source: docs/architecture.md@blob:aa67b7498c323aadd5f875bf8942fc75b6bd1f20 -->

# アーキテクチャ

> **対象: CPersona {{ version_line }}**。このページでは、各部品がどう組み合わさって動くのか、なぜ
> そうなっているのかを説明します。呼び出し側から見える保証は
> [挙動契約](behavior-contracts.md) に置き、ここでは繰り返さずリンクします。
>
> **翻訳について**: 原文は英語版です。日本語版が古いときは英語版を参照してください。

## 構成要素 { #the-pieces }

```mermaid
flowchart TB
    host["MCP ホスト<br>Claude Desktop / Claude Code"]
    subgraph cp["cpersona (server.py)"]
        tools["MCP ツール<br>store · recall · archive_episode · …"]
        db[("SQLite データベース<br>memories — 本文 + 埋め込み<br>episodes — セッション要約<br>profiles — 属性<br>memories_fts / episodes_fts — FTS5<br>pending_memory_tasks — キュー")]
        tools --> db
    end
    embed["埋め込みサーバー<br>bge-m3 ONNX, 1024 次元"]
    host -- "MCP (JSON-RPC)" --> tools
    tools -. "HTTP — 任意であり、唯一のネットワーク境界" .-> embed
```

この形から出てくる帰結が 2 つあります。

- **埋め込みサーバーが唯一の外部依存です**。これは任意で、HTTP 越しに接続します。つまり、ネットワーク境界で使えなくなりうる唯一の部分でもあります。そのため、劣化には [専用の検知の仕組み](operations.md#detecting-a-dead-embedding-server) があり、エラーが出ないまま答えが劣化する形で現れるのではありません。
- **それ以外はほぼファイル 1 つです**。監視すべきデーモンも、用意すべき
  サービスもありません。コーパスはコピーできる `.db` です。ただし小さなファイルが
  3 つデータベースの*外*にあり、ホストを移すときに忘れやすいのはこれらです。
  較正 sidecar `<CPERSONA_DB_PATH>.calibration.json` (エージェント別の閾値と
  ゲート状態)、運用者の `~/.cpersona/operating-context.toml`、使っているなら ACL ファイルです。`.db` だけを復元すると記憶はすべて戻りますが、調整は
  気づかないうちに失われます。[バックアップと復元](operations.md#backup-and-restore)
  を参照してください。

## ストレージ { #storage }

ストレージは WAL モードの SQLite データベース 1 つ (`CPERSONA_DB_PATH`) です。現在の **schema v21** で、起動時に自動で前方へマイグレーションされます。データ用テーブルは
`memories` / `episodes` / `profiles` / `pending_memory_tasks` の 4 つです。加えて
記録用の `schema_version` テーブルと、トリガーで同期される FTS5 仮想テーブルが
2 つあります。5 つ目のテーブル `record_nodes` は長い記憶とエピソードの本文への
オフセットだけを持ちます ([overflow tree](OVERFLOW_TREE_DESIGN.md))。記録が削除
されるか本文が変わると、トリガーがその記録のノードを削除します。さらに 4 つのテーブル (`entities` / `entity_aliases` / `entity_mentions` / `relations`) が、[連想記憶](ASSOCIATIVE_MEMORY_DESIGN.md) の宣言されたグラフを持ちます。entity や
記録が削除されると、それに依存していた別名・言及・関係をトリガーがすべて取り除くので、
グラフの中に消えた行を指すものは残りません。さらに 2 つのテーブル (`folders` / `folder_members`) が、エージェントが project の下に宣言したフォルダと、分類した各記録が入っている 1 つのフォルダを持ちます (`CPERSONA_DECLARED_FOLDERS`、既定 off)。どの検索もこの 2 つを読まず、記録を削除するとトリガーがその所属も取り除きます。さらに 1 つ、`record_blocks` は
同じ記録を節に相当する範囲へ分け、各範囲の符号量子化ベクトルを持ちます
([Block による到達](BLOCK_REACH_DESIGN.md))。2.6.0 から既定で on で、そのトリガーは
本文が変われば Block を削除し、記録が retag されれば分離軸の写しを更新します。その隣で
`record_block_vectors` が各 Block について次元ごとに 1 バイトを保持し、主キーで読み出して
Block のアームの Hamming パスが最上位に並べたものを再順位付けします。`record_blocks` の
トリガーが、Block と一緒にその Block のベクトルを削除します。小さな 2 つのテーブル
`block_log_clock` と `record_block_changes` は、どの記録の Block が変わったかの記録で、
Block の索引ファイル (`CPERSONA_BLOCK_INDEX`、既定は on) を使っている間だけトリガーが
付けます。想起はその記録を SQLite から、それ以外の記録の Block をファイルから読みます
([約束 §3](BLOCK_CANDIDATES_CONTRACT.md#3-decisions))。`vector_log_clock` と
`record_vector_changes` は、ベクトル索引ファイルのための同じ種類の記録です。そのファイルが
1 つでもある間、`memories` と `episodes` のトリガーが、ベクトル・軸・時刻が変更された行と削除された行を記録し、クエリはその行を SQLite から読みます
([連続索引 §5](CONTIGUOUS_INDEX_DESIGN.md#5-freshness-the-watermark))。

FTS5 索引は **trigram** トークナイザを使います。これが、CPersona が日本語や
その他の分かち書きしない文字体系で機能する理由です。単語境界ベースの
トークナイザは日本語の一文を巨大な 1 トークンとして索引してしまいますが、
trigram は語の始まりがどこであれ部分文字列でマッチします。識別子やエラー文字列
(ベクトル検索がよく取り逃すもの) でキーワードチャネルが役立つのも同じ理由です。

WAL は稼働中に `-wal` サイドカーを持ちます。そのため**動作中のデータベースを単純な `cp` でコピーすると、チェックポイントをまたいで破損したコピーができることがあります**。安全な方法は
[バックアップ runbook](operations.md#backup-and-restore) にあります。

## 検索 { #retrieval }

融合段に入る **retriever は 3 本**で、ベクトル検索、memories に対する FTS5、episodes に対する FTS5 です。

| Retriever | 方式 | 得意なもの |
|---|---|---|
| Vector | 保存済み埋め込みのコサイン類似度 | 意味 (言い換え、同義語、「X についてのあれ」) |
| FTS5 (memories) | SQLite 全文検索、trigram トークナイザ | 完全な語 (名前、識別子、エラー文字列、CJK の部分文字列) |
| FTS5 (episodes) | 同じ方式を、エピソードの要約とキーワードに使う | ある話題がどのセッションで話されたかを見つける |

**キーワード (`LIKE`) は 4 本目の retriever ではありません**。memories
チャネルの内側にフォールバックとして置かれ、FTS が無効か `MATCH` が 0 行の
ときにだけ走ります。FTS memories と並んで融合に入ることはなく、その代わりを
務めます。

1 つのクエリが求めうるキーワード検索の仕事量には上限があります。クエリは
呼び出し側が決めるもので、すべての recall の字句のアームが 1 本の接続を
共有するからです。全文検索の式はクエリの先頭 1,024 文字から作り、その語を
多くても 256 個まで OR でつなぎます (CJK で 258 文字の問い、または異なる
256 語)。それより後ろの語では照合しません。`LIKE` のフォールバックが照合する
語は 256 文字までで、それより長いクエリはこのフォールバックでは照合しません。

**Block のアームも 4 本目の retriever ではありません**。理由は逆で、どこにも候補を渡さないからです。`CPERSONA_BLOCK_RETRIEVAL_ENABLED` が on の配備では、
レコードを節に分けた Block をクエリに対して順位付けし、到達したものを品質
gate の**後**の予約へ渡します。これは、自分の全文ベクトルでは戻ってこられないレコードのために確保された、固定された少数の別枠です
([Block による到達](BLOCK_REACH_DESIGN.md))。ここで見つかったものが上の 3 本と
融合されることはなく、ここで出たスコアが gate に届くこともなく、埋める別枠は
gate が埋めた位置への追加です。設定が off の場合 (2.6.0 から既定は on) は走りません。

`rrf` モードでのパイプラインは次のとおりです。

```mermaid
flowchart LR
    q(["クエリ"])
    v["ベクトル検索<br>コサイン類似度"]
    fm["FTS5 (memories)<br>keyword LIKE フォールバック"]
    fe["FTS5 (episodes)"]
    fuse["融合<br>rrf · rsf · cascade"]
    gate["品質ゲート<br>較正済みしきい値"]
    lim["limit で打ち切り"]
    rev["反転<br>最後の要素が最良一致"]
    q --> v
    q --> fm
    q --> fe
    v --> fuse
    fm --> fuse
    fe --> fuse
    fuse --> gate
    gate --> lim
    lim --> rev
```

4 つの段階は、それぞれ重要です。どれも呼び出し側から見える結果に影響するからです。

1. **融合** (`CPERSONA_RECALL_MODE`)。`rrf` は順位のみで融合します。頑健で
   スケール非依存ですが、スコアの大きさを捨てます。`rsf` は各チャネルの生スコアを
   クエリ単位で正規化して加算するため、bm25 の大きさが融合後も残ります。その
   大きさは [日本語コーパス](operations.md#japanese-and-cjk-corpora) における
   識別の手がかりで、そこで `rsf` を推奨する理由です。`cascade` は
   チャネルを順に埋める方式で、レガシーです。
2. **品質ゲート**が、返却に十分な品質を満たしているかどうかを判定します。閾値は
   `calibrate_threshold` がコーパス自身から導出し、変更する設定は
   `set_recall_precision` です。全候補がゲートを下回った場合、応答は**空**で
   返ります。例外は confidence による並べ替えの下 (confidence on かつ
   `CPERSONA_CONFIDENCE_ORDERING=legacy`) で、そのときだけゲート未満の字句マッチが
   [`gate_fallback`](behavior-contracts.md#8-gate_fallback-responses-are-low-confidence)
   の印つきで返ります。この印は confidence on かつ
   `CPERSONA_CONFIDENCE_ORDERING=legacy` でない限り到達しないため、それ以外の
   構成では現れません。
3. **confidence スコアリング** (`CPERSONA_CONFIDENCE_ENABLED`、既定は無効) は、
   各行の横に `confidence` の値を返します。2.6.0a7 からは結果の順序もゲートも
   決めません。時間が順序に入る場所は [事前分布](PRIOR_FUNCTION_DESIGN.md) の
   経過時間の重みで、ゲートが通したものの順序だけを入れ替えます。
   `CPERSONA_CONFIDENCE_ORDERING=legacy` で、以前の confidence による並べ直しと
   confidence のゲートに戻ります
   ([契約 §2](behavior-contracts.md#2-confidence-scoring-overrides-the-fusion-mode))。
   confidence はコサイン類似度・動的な時間減衰・解決済みかどうか・想起回数を
   混ぜた量です。したがって**マッチの強さではありません**。完全一致の行が
   言い換えの行より下に来ることは、この尺度では正当に起こりえます。
4. **最後の反転**。結果は `limit` で切られてから反転されるので、応答は
   悪い順から良い順に並び、**末尾の要素が最良のマッチ**になります
   ([契約 §1](behavior-contracts.md#1-recall-return-order-last-is-best))。
   これは意図的です。LLM は文脈の末尾に最も強く注意を向けるため、最良の記憶を
   注入点のいちばん近くに置いています。

`reconstruct` は同じ検索を実行し、行ではなく記録を引用した項目を返します。
[記憶からの回答](reconstruct.md) で説明しています。

融合の前後に、結果を左右する境界が 2 つあります。`CPERSONA_MAX_MEMORIES` は
ベクトル検索の
[走査ウィンドウ](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)
であって保存件数の上限ではなく、融合が受け取る候補を制限します。
[エピソード境界ペナルティ](behavior-contracts.md#3-episode-boundary-penalty)
は、有効にした場合 (2.6.0a7 から既定で無効)、反対側で働き、直近の
`archive_episode` より古い記憶の*融合済み*スコアに、ゲートの前で係数を掛けます。

## 走査ウィンドウの外への到達 { #reaching-past-the-scan-window }

ベクトル検索が順位付けするのは、新しい方から `CPERSONA_MAX_MEMORIES` 件の
記録だけです。それより古い記録もストアに残り、キーワード検索で到達できます。
また、意味や時刻で到達するための仕組みが 4 つあります。時間の手がかり以外は有効にするか
必要な索引を構築するまで無効のままです。

| 仕組み | 働き | 有効化の方法 |
| --- | --- | --- |
| Reach | ウィンドウと `CPERSONA_VECTOR_REACH` の間にある記録を 2 つ目のリストとして順位付けし、融合への投票を `CPERSONA_VECTOR_FAR_LIMIT` 行までに打ち切る | `CPERSONA_VECTOR_REACH` をウィンドウより大きく設定 |
| 粗探索の索引 | ウィンドウより古い記録ごとに 1 ビットの符号を保持して先に検索し、上位 256 件の候補を正確に再順位付けする | `python -m cpersona.vector_index build` で構築 (自動では構築されない) |
| Far seats | ウィンドウと Reach の両方の外で粗探索の索引が見つけた最良の記録のために、結果の中に 2 枠を確保する | `CPERSONA_FAR_SEATS_ENABLED=true`、かつ粗探索の索引があること |
| 時間の手がかり | `recall` や `reconstruct` の `time_cue` は指定された期間も検索する。その期間の行は最大 3・2・1 順位だけ繰り上がり (それぞれ `sure`・`likely`・`vague` に対応)、その期間にはあって回答にはない記録のために同じ数だけの枠が確保される。ウィンドウの外では粗探索の索引があればそれを通して検索する | リクエストで時期を指定したときに使われる |

時間の手がかりが行を取り除いたり、スコアを付け直したりすることはありません。
指定期間に記録が何もないときは 1 度だけ期間を広げます。期間の開始が直近 24 時間以内の
場合は、今日だけを指すことになるため無視します。ウィンドウの外にベクトルを持つ記録が
1,000 件以上あり、粗探索の索引がないスコープで recall を実行すると、セッションごとに 1 回だけ
その旨と構築コマンドを知らせます。

設計記録は [ベクトル走査窓の「到達範囲」と「新しさの優遇」](SCAN_WINDOW_REACH_DESIGN.md)・
[到達範囲・新しさ・far の票](REACH_AND_RECENCY_PLAN.md)・
[1 ビット粗探索](BINARY_COARSE_SEARCH_DESIGN.md)・
[想起のプロセス v0](RECALL_PROCESS_DESIGN.md) (時間の手がかり)・
[連続配置埋め込み索引](CONTIGUOUS_INDEX_DESIGN.md) にあります。

## 3 つの記憶タイプ { #the-three-memory-types }

- **宣言的記憶** (`store` / `recall`): 個別の事実・決定・ルール。日常で使う単位です。
- **エピソード記憶** (`archive_episode`): セッションの要約。宣言的記憶と並んで
  検索対象になります。1 件アーカイブするたびにエピソード境界も動きます。境界
  ペナルティを有効にした場合 (既定では無効)、この境界より前に書かれたものの
  スコアを下げ、古いコーパスが今日の答えより上位に来ないようにします。
- **プロフィール** (`update_profile`): ユーザーやプロジェクトについて蓄積された
  属性。**スコープ内の行数 (記憶 + エピソードの合計 = ゲートが管轄するプール) が
  50 以上の場合に**限って recall 応答へ付加されます (それ未満ではゲートが
  落とします)。プレビュー切り詰めの対象外で、かつ
  [スコアを持ちません](behavior-contracts.md#7-profile-rows-carry-no-score)。
  そのため既定構成では末尾に並び、`limit` で切られることがあります (問いが空の一覧では
  切られず、最後の 1 枠を保ちます)。

## 宣言された連想 { #declared-associations }

エージェントは `declare_associations` または `store` の `associations` 引数を
使って、記憶が何についてのものかを宣言できます。宣言できるのは、それぞれに別名を持つ
entity と、entity 間の関係 (`subject`・`predicate`・`object`) です。サーバーは
宣言を保存するだけで、自分で推論することはありません。名前は正規化 (NFKC、大文字小文字の
折り畳み、連続する空白の圧縮) だけを行います。そのため `CPersona` と `cpersona` は
1 つの entity になり、それ以外の統合は起きません。宣言は記憶と同じ分離軸に従います。

`recall` は宣言を読みません。`reconstruct` は次の 3 通りの方法で宣言を使います。
entity の別名でキーワード検索を広げ、宣言された関係を共有する記録を 1 つの項目へまとめ、
`mode: "full"` では entity 間の関係を最大 `max_hops` (上限 5) までたどって項目内の
根拠を追加します。この探索は根拠を追加するだけで、項目を追加したり順序を入れ替えたりする
ことはありません。`traverse` は 1 つの entity の周囲にある関係を返します。既定は
1 ホップ・20 行で、上限は 5 ホップ・100 行です。どの探索も 256 個を超える entity や
1,024 件を超える関係はたどりません。

設計記録は [連想記憶](ASSOCIATIVE_MEMORY_DESIGN.md)、契約は
[§11](behavior-contracts.md#11-declared-associations-are-read-by-reconstruct-and-traverse-only)
にあります。

## 分離軸 { #isolation-axes }

行は 3 つの軸で分離されます。軸は入れ子ではなく合成されます。読み取りの意味は
**意図して統一していません**。軸ごとに答えている問いが違うからです。

| 軸 | 省略 (`None`) | 空 (`''`) | 値 `X` |
|---|---|---|---|
| `agent_id` | フィルタなし (意図したエージェント横断の走査) | `''` に完全一致 | `X` に完全一致。エージェント間で行を共有しません |
| `project_id` | フィルタなし | グローバルプールのみ | `X` **に加えて**グローバルプール |
| `channel` | フィルタなし | フィルタなし | `X` に加えてチャネル無指定の行 |

この非対称性こそが要点です。

`agent_id` は和を取らないハードな分離です。エージェント間で行を共有しません。
そして `''` の束縛は範囲を広げるのではなく**狭めます**。軸を決めずに述語を
組み立てた内部コードは、空エージェントのバケットを指すのであって、他エージェントの
行に届くことはありません。このバケットは「どの書き込みも生まない値」ではなく
実在の宛先です。`store` は空の `agent_id` を受け付けます。ツールスキーマの
*required* は「キーが存在すること」であって「空でないこと」ではないからです。

**軸の省略はその逆で、意図したエージェント横断の走査です**。一覧系ツールはそう
解釈します。`agent_id` を渡さない `list_memories` 呼び出しは、データベース内の
全エージェントの行を返します。

`project_id` はグローバルプールと和を取るので、共有文脈を各プロジェクトに
複製せずに全プロジェクトへ届けられます。`channel` は「未設定 = すべて」として
扱うため、ブリッジにチャネルを足しても、それ以前に書かれた記憶が隠れることは
ありません。

## LLM 非依存 { #zero-llm-dependency }

CPersona は生成モデルを呼びません。要約も抽出も書き換えも判定もしません。それらは
すべて呼び出し側のエージェントが行い、結果を CPersona に渡します。
`archive_episode` は呼び出し側が計算した要約を受け取り、`update_profile` は呼び出し側が計算したプロフィールを受け取ります。

これは意図して選んだトレードオフです。エージェント側のロジックを少し多く書く代わりに、記憶は
**API コストも、隠れたレイテンシも、非決定性も持ち込みません**。同時に、CPersona の
答えは再現できます。同じコーパスと同じクエリは同じ行を返します。これが
[ベンチマーク](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/README.md)
を測定可能にしている条件でもあります。

## バックグラウンドタスクキュー { #background-task-queue }

`pending_memory_tasks` は DB に永続化された作業キューです。起動時にワーカーが
キューの中身を処理し、固定間隔 (`CPERSONA_TASK_RETRY_DELAY`) で再試行します。メモリ上
ではなくデータベースにあるため、クラッシュや再起動でも作業は失われず再開されます。

**ここに投入される仕事は 3 種類あります**。`store`・
`archive_episode`・`update_memory` が埋め込み窓を超える本文を書くと、応答に
`nodes: {"status": "queued"}` が付き、`build_nodes` タスクが記録を分割して区間ごとに
埋め込みます ([overflow tree](OVERFLOW_TREE_DESIGN.md))。書き込み自体はこれを待ちません。
キューが無効 (`CPERSONA_TASK_QUEUE_ENABLED=false`) か、埋め込みサーバーがトークン数を
報告できない場合は何も投入されず、長い記録は先頭から引用されます。

2 つ目は `build_blocks` で、`CPERSONA_BLOCK_BUILD_ENABLED` が on の配備でだけ走ります
([Block による到達](BLOCK_REACH_DESIGN.md))。長い記録だけでなく**すべての記録**に対して
投入されます。短い記録も節には分かれるからで、分割が 1 Block にしかならない場合はタスク自身が処理を見送ります。設定が off の場合 (2.6.0 から既定は on) は何も投入されず、埋め込み呼び出しも
発生しません。

同じ設定は起動時にもう 1 つタスクを積みます。`backfill_blocks` は、構築を on にした時点で
すでに保存されていた記録を sweep します。sweep は同時に 1 つだけ存在します。レコード数・
文字数・埋め込み呼び出し数・経過時間のいずれかの上限で止まり、自分の継続をキューへ積むので、
コーパスは上限つきの実行を何度か繰り返して構築され、再起動しても最初からではなく前回が止まった
あたりから再開します。

3 つ目は `block_index_build` で、`CPERSONA_BLOCK_INDEX` が off の配備では走りません。
Block のアームが SQLite の代わりに読む Block の索引ファイルを書きます
([約束 §3](BLOCK_CANDIDATES_CONTRACT.md#3-decisions))。ファイルが無い・使えない・変更記録から
遅れすぎている時に、起動時と、Block の構築や sweep の後に積まれ、同時に 1 つだけ存在します。
想起がこれを積むことはありません。ファイルが作り直されるまで、想起は SQLite を読み、同じ答えを
返します。

このキューはもともとサーバー側でエピソードの要約を生成するためにありましたが、その機能は
v2.4.10 より前に削除されました。`archive_episode` は今も事前計算された要約を要求して
行を直接書き、プロフィール更新も同期的です。古いバージョンが残した行も正しく処理を終えます。

`get_queue_status` は深さと再試行を報告します。深さは長い書き込みの直後に一時的に
増え、ノードが構築されると 0 に戻ります。深さが下がらない場合は構築が失敗して
再試行を繰り返しており、多くは埋め込みサーバーに到達できないことが原因です。Block の構築が
on の配備では、コーパスが覆われるまで sweep タスクが 1 つキューに載り続けるので、そこでの
深さ 1 は異常の兆候ではなく、backfill が動いていることを示します。

## トランスポート { #transports }

既定は **stdio** で、MCP クライアントが `cpersona` を起動します。2.7 からは
そのプロセスがクライアントのメッセージをストアの
[ローカルサービス](local-service.md) へ中継します。ローカルサービスは同一マシン上で
そのストアに 1 つだけ存在するサーバープロセスで、そのストアの全クライアントが共有
します。`CPERSONA_TRANSPORT=streamable-http` は代わりに HTTP で他のマシンの
クライアントへ提供します。この場合、サーバーは認証設定を要求します。
`CPERSONA_AUTH_TOKEN` を設定するか、ACL ファイルを構成するか、
`CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` で「認証なしでよい」と明示するかです。
v2.5.3 はこの拒否を**無条件**にしました。それ以前のバージョンは bind アドレスから
判断していましたが、それは到達可能性の境界ではありません。要件およびクライアント別
ACL は [HTTP 経由での CPersona の利用](http.md) で扱います。

stdio で開く**待ち受けポート**はローカルサービスのものだけです。ローカルサービスは
`127.0.0.1` にバインドし、所有者しか読めない自身のトークンを含み、かつ `Host`
ヘッダーにループバックアドレスを指定したリクエストにだけ応答します。そのため、
Web ページからは到達できません。2.7 の pre-release にまだ残っている非推奨の
`open_dashboard` ツールは、待ち受けポートをもう 1 つ追加します。このツールを
呼び出すと、`127.0.0.1` の別の空きポートで読み取り専用のダッシュボードが起動
します。ダッシュボードは起動ごとに生成されるトークンで保護され、その待ち受けは
サービスが停止するまで動作し続けます。`CPERSONA_DASHBOARD=false` でこのツールを
取り除けます。ただしサーバーは完全なオフラインではありません。既定ではプロセス
起動ごとに 1 回だけ*外向き*の接続を `pypi.org` に対して行い、このプロジェクトの
公開パッケージインデックスを要求して応答を読みます。新しいリリースの存在や、
今動いているリリースが撤回されたことを伝えられるのは、この経路があるからです。

このデプロイに関する情報は何も送りません。識別子もコーパスも設定も送らず、
リクエストは `pip install` が行うものと同じで、User-Agent は httpx の既定値です。
保存するのはデータベースの隣に置く小さな JSON ファイル (`update-check.json`) だけ
で、判定内容と取得時刻を持ちます。そのため、24 時間以内に再起動してもリクエストは
1 回も発生しません。

`CPERSONA_UPDATE_CHECK=false` で全体を無効にできます。取得もファイルも通知も
ありません。明示的な [`check_update(apply=true)`](tools.md#server-version) なしに
何かがインストールされることはありません。また、その呼び出しは
`CPERSONA_UPDATE_CHECK=apply` で起動したサーバーでだけインストールを実行します。