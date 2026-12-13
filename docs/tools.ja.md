<!-- i18n-source: docs/tools.md@blob:119874d2e9ee7247b0906474149c3717dc1e54ce -->

# ツール一覧

> **対象: CPersona {{ version_line }}**。各引数の正式な説明は、そのツール自身の MCP
> description です。クライアントがそれを読み込み、実行中のバージョンと一緒に
> 配布されます。このページは**すべてのツール**を「何に使うか」でグループ分けし、
> 名前から想像できない挙動をするツールは挙動契約へリンクします。
>
> **翻訳について**: 原文は英語版です。日本語版が古いときは英語版を参照してください。

## クライアントから見えるもの { #what-a-client-sees }

このバージョンが作るストアは、クライアントに 9 つのツールを見せます。セッションが毎回使う
6 つ (`store`、`reconstruct`、`get_contents`、`archive_episode`、`update_memory`、
`delete_memory`) と、このページのほかのすべてのツールを操作として実行する 3 つの
ゲートウェイです。

| ゲートウェイ | 実行する操作 | 例 |
| --- | --- | --- |
| `read_ops` | 読み取りだけを行う | `recall`、`list_memories`、`check_health`、`traverse` |
| `write_ops` | 設定や状態を変え、何も削除しない | `lock_memory`、`update_profile`、`pause_persistence` |
| `destructive_ops` | 記録やファイルを削除・上書きする、またはソフトウェアをインストールすることがある | `delete_agent_data`、`import_memories`、`declare_associations`、`repair_health` |

ゲートウェイを呼ぶ時は、`op` に操作名を指定し、その操作自身の引数を `args` で渡します。
たとえば `read_ops(op="check_health", args={"agent_id": "default"})` のようにします。
`read_ops(op="describe", args={"op": "recall"})` は、操作を実行せずにその完全な説明と
引数スキーマを返します。

そのまま呼ぶと読み取りだけを行い、引数を 1 つ足すと修復やインストールを行うツールが 3 つ
あります。そのため、ゲートウェイではそれぞれを 2 つに分けています。`fix=true` を付けた
`check_health` は `repair_health`、`fix=true` を付けた `deep_check` は
`repair_deep_check`、`apply=true` を付けた `check_update` は `apply_update` となり、
3 つとも `destructive_ops` の下に入ります。`read_ops` の下にある読み取り用の操作は、
その引数を拒否します。

一覧は `CPERSONA_TOOL_SURFACE` で選びます。`default` は上の 9 つのツール、`full` は
ゲートウェイなしですべてのツールをそれぞれの名前で見せます。未設定の場合はストアによって決まります。
このバージョンが作るストアは `default` になり、以前からあるストアは `full` のままです。
以前からあるストア向けに書かれた指示はツールを名前で呼び、クライアントは自分の一覧に
出ていないツールを呼べないからです。その理由で `full` になっているストアは、所有者が
この変数を設定するまで、1 日 1 回 recall の際にその旨を伝えます。クライアントは自身の
MCP エントリの環境変数にこれを設定でき、中継がサーバーへ転送するため、1 つのストアに
接続する 2 つのクライアントが別の一覧を参照することもできます。

## 日常の読み書き { #everyday-memory }

| ツール | 何をするか |
|---|---|
| `store` | 記憶を 1 件書きます。2.6.6 からは本文を `content` に入れ、ACL が書き込みを 1 つの agent にだけ許す接続では `agent_id` を省けて (使われた agent は `resolved_agent_id` で返ります)、`source` の既定は書き込んだ agent、`lock: true` を指定すると同じ呼び出し内でロックも適用されます。それ以前のバージョンの `message={content, id, source, timestamp, metadata}` の形も、その形の既定のまま受け付けます。`[Memory from …]` の印 (初期のバージョンが recall の本文に付けていたもの) は、どこにあっても取り除きます。分岐は `ok` ではなく `result` (`stored` / `skipped` / `rejected`) で行ってください ([重複排除の契約](behavior-contracts.md#5-dedup-semantics-skip-not-upsert)) |
| `recall` | 3 層ハイブリッド検索で記憶を取り出します。**末尾の要素が最良のマッチ**です ([順序の契約](behavior-contracts.md#1-recall-return-order-last-is-best))。`trace: true` を渡すと、各段が何を残し・落とし・並べ替えたかの記録も返します。参照とスコアだけで、保存された本文は含みません ([想起の記録](RECALL_PROCESS_DESIGN.md#1-the-recall-trace))。`time_cue` を渡すと、答えがいつ保存されたかを確かさつきで伝えられます。その期間で見つかった行は決まった段数まで順位が上がり、その検索が見つけて答えに入っていない記録に最大 3 行の別枠 (確かさ別に 3 / 2 / 1) が取られます。品質ゲートを通る行は変わりません ([時期の手がかり](RECALL_PROCESS_DESIGN.md#2-the-loops-basic-form)) |
| `recall_with_context` | 想起 *と同時に*、渡した会話履歴と重複排除しつつ統合します。返るのはスコア順ではなく**時系列**の統合です |
| `get_contents` | recall が返したプレビュー参照 (`mem:<id>` / `ep:<id>`) を全文に展開します ([プレビュー階層の設計](RECALL_PREVIEW_TIER_DESIGN.md))。ref でレコードの一部 (overflow tree のノードまたは文字範囲) を指定することもでき、`reconstruct` の引用をレコード全体でなく前後のノードだけに展開できます |
| `reconstruct` | recall の候補行から**想起単位**を構成します。選択・整列・役割付与であり、文章の合成はしません。`count` は上限であって充足目標や検索深度ではありません。探索の幅 (`top_k`、`max_hops`、`max_evidence`) は別に決める上限です ([出口の設計](RELIABLE_RECALL_2_6.md#7-reconstructive-recall-the-exit))。宣言された連想は、キーワード検索に使う別名の手がかり、関係した記録の束ねを足し、`mode: "full"` の時は item の内側にたどった根拠も足します ([契約](behavior-contracts.md#11-declared-associations-are-read-by-reconstruct-and-traverse-only))。2.7 からは `mode` を指定しない呼び出しには `lite` で答えます。`mode: "full"` は上限のない応答です |
| `archive_episode` | セッション要約を保存します。同時に [エピソード境界](behavior-contracts.md#3-episode-boundary-penalty) を動かします。それ以前に書かれたものが減点されるのは `CPERSONA_EPISODE_PENALTY_ENABLED` を有効にした場合だけです (既定では無効) |
| `update_memory` | 既存の記憶の内容を変更します。保存済みの事実を訂正するのはこのツールで、同じ `msg_id` での再 `store` ではありません |
| `declare_associations` | 連想記憶を後から宣言します。別名付きの entity と、主語・述語・目的語の関係を、名指した記録に結び付けます。`retract` で宣言を取り消します。`store` は同じオブジェクトを `associations` で受け取ります。そのまま保存され、`reconstruct` が読みます ([連想記憶の設計](ASSOCIATIVE_MEMORY_DESIGN.md)) |
| `organize_folders` | `CPERSONA_DECLARED_FOLDERS=true` の時だけ登録されます。project の下にフォルダを宣言し (作成・名前の変更・移動・空の時の削除)、各記憶とエピソードをそのどれか 1 つに入れます。`store` も同じフォルダを `folder` で受け取ります。フォルダは分類するだけで絞り込みません。どの検索もフォルダを読みません ([設定](configuration.md)) |
| `traverse` | 宣言された entity の近傍をグラフとして返します。中身は、別名と、その entity とそこからたどった entity に宣言された関係 (`max_hops` まで) と、各 entity に言及する記録の ref です。記録のテキストは返しません。`limit` は entity 数と entity ごとの ref 数を抑えます ([連想記憶の設計](ASSOCIATIVE_MEMORY_DESIGN.md#4-traverse)) |

## プロフィールと運用者コンテキスト { #profile-and-operator-context }

| ツール | 何をするか |
|---|---|
| `get_profile` | エージェントに蓄積されたユーザー/プロジェクトのプロフィールを読みます |
| `update_profile` | 呼び出し側が計算した要約でプロフィールを置き換えます。CPersona が代わりに書くことはありません ([LLM 非依存](architecture.md#zero-llm-dependency) を参照) |
| `get_operating_context` | 接続中の全クライアントへ配られる運用者所有の指示を読みます。MCP 越しでは読み取り専用で、編集はファイルシステム上で行います ([設計](OPERATING_CONTEXT_DESIGN.md)) |

プロフィール行は recall 応答に注入されますが
[スコアを持ちません](behavior-contracts.md#7-profile-rows-carry-no-score)。
`limit` を絞るときに、この違いが効いてきます。

## 一覧の閲覧 { #browsing }

| ツール | 何をするか |
|---|---|
| `list_memories` | 直近の記憶を新しい順に返します。検索もスコアリングもしません |
| `list_episodes` | アーカイブ済みのエピソードを新しい順に返します |
| `get_queue_status` | バックグラウンドのタスクキューの深さと再試行の状態を返します |
| `open_dashboard` | stdio のトランスポートで `CPERSONA_DASHBOARD` が on (既定) の時に登録されます。HTTP では、さらに `CPERSONA_DASHBOARD_REMOTE` が on の時だけ登録されます。stdio では、この記録先の読み取り専用の[ダッシュボード](dashboard.md)を 127.0.0.1 で開き、ユーザーに渡すアドレスを返します。ページには、このサーバー自身の検査によるデータベースの状態も出ます。HTTP では、このサーバーのページへの新しい 1 回限りのリンクを返し、呼んだクライアントが読めるエージェントの分だけを見せます |

## 保護と削除 { #protection-and-deletion }

| ツール | 何をするか |
|---|---|
| `lock_memory` | 記憶の編集と削除を拒否させます。これは**保護であってランキングの押し上げではありません** ([契約](behavior-contracts.md#9-lock_memory-protects-it-does-not-boost)) |
| `unlock_memory` | その保護を解除します |
| `delete_memory` | 記憶を 1 件削除します。所有権が強制されるのは **`agent_id` を渡した場合だけ**です。省略すると走査範囲が絞られず、ほかのエージェントの行も削除できます (ロックはどちらでも拒否) |
| `delete_episode` | エピソードを 1 件削除します。所有権の扱いは上の `delete_memory` と同じ条件付きです |
| `delete_agent_data` | 1 エージェントに属するもの**すべて**を削除します。他のツールと同様にネットワークへ露出するため、[HTTP トランスポート](configuration.md#remote-http-transport) で `CPERSONA_AUTH_TOKEN` を設定すべき十分な理由になります |

## 検索品質 { #retrieval-quality }

| ツール | 何をするか |
|---|---|
| `set_recall_precision` | 品質ゲートを調整する主な手段です。エージェントの精度設定を変え、**融合後の品質ゲート**を較正し直します。生の閾値を変える前に、まずこちらを使ってください ([調整の順序](operations.md#tuning-recall)) |
| `get_recall_precision` | そのエージェントに効いている精度設定を読みます |
| `calibrate_threshold` | **ベクトル**の閾値をコーパス自身から導出し直します。既定 (`separation`) はランダムペアの null 分布と同一セッション正例が分離する点から求め、`percentile` / `zscore` も選べます。ラベルは要りません。再埋め込みや大量インポートの後に実行してください |

## 移植と移行 { #portability-and-migration }

| ツール | 何をするか |
|---|---|
| `export_memories` | 記憶・エピソード・プロフィールと宣言された連想 (entity・別名・言及・関係) を JSONL に書き出します。スキーマのバージョンに依存しないため論理バックアップも兼ねます ([バックアップ runbook](operations.md#backup-and-restore))。JSON でない `source` や `metadata` の値はそのテキストのまま運ばれ、元どおりに復元されます |
| `import_memories` | その JSONL を読み戻し、宣言された連想を復元した記録に向け直します。冪等ですが、重複を判定する鍵は 1 つではありません。記憶は `msg_id` **と** project/channel スコープ内の同一内容で、エピソードは同一の要約で重複排除されます (エピソードは `msg_id` を持ちません)。保存できない値を含む行は拒否されて `errors` で報告され、ファイルの残りは復元されます。2.4.37 以前が書き出したエクスポートは project と channel の軸を持たないため、その行はグローバルプールに復元され、件数が `errors` で報告されます |
| `merge_memories` | あるエージェントのデータを宣言された連想ごと別のエージェントへ、原子的に、重複排除つきで移動または複製します。統合は 1 つのトランザクションで行われ、そのあいだ他の書き込みはすべて待つため、50,000 行を超えるエージェントからの統合は拒否します。それより大きいエージェントは `export_memories` と `import_memories` で移してください |
| `migrate_channel_axis` | ブリッジ種別の記憶を、それについて宣言された連想とともに具体的なチャネルへ振り直します。日常運用ではなく一度きりの修復です |

## ヘルスと保守 { #health-and-maintenance }

| ツール | 何をするか |
|---|---|
| `check_health` | 登録された検査の一覧 (レジストリ) に沿って検査します。重大度つきの検出項目を返し、`fix=true` で自動修復します。対象は、汚染、重複、FTS 整合性、埋め込み次元のずれ、スキーマオブジェクト、滞留タスク、不正データです。設計上あえて報告だけにした検査もあり、分離軸の値の点検はその 1 つです。どの綴りを正しいとするかは、修復で決めることではなく運用者の判断だからです |
| `deep_check` | 意味の面でデータ品質を検査します。対象は、匿名ソース、短すぎる内容、古いプロフィール、孤児エピソードです |
| `get_session_findings` | 同じ検出結果を、必要なときに引き出す形で受け取ります (SuperAuditor の pull 契約、[規格](SUPERAUDITOR_STANDARD.md))。設計上データベース全体が対象 (agent / project で絞りません)、読み取り専用で、`per_kind_limit` を超えた kind は `capped_kinds` に名指しされます。例外を起こした検査は呼び出し全体を失敗させず、kind `check_crashed` の finding として現れます |

`check_health` と `deep_check` は MCP の外から `python -m cpersona.checkup` として
も実行できます。CI ではこの形を使ってください。実行頻度の指針は
[運用 runbook](operations.md#maintenance-cadence) にあります。

## サーバーのバージョン { #server-version }

| ツール | 何をするか |
|---|---|
| `check_update` | サーバー自身の新しいリリースがあるか、または今動いているリリースが PyPI で**撤回 (yank) された**か。後者は、インストール済みのサーバーではほかの手段で検出できない事実です。検査はプロセスの起動ごとに 1 回走り、24 時間キャッシュされます。このツールはその判定を読み、`refresh=true` で取得し直し、`apply=true` で更新を実行します (pip とソースチェックアウトのみ) |

`recall` は同じ判定を `update` キーとして返します (セッションごとに 1 回、
伝えることがなければキー自体が付きません)。`check_health` でも `update_available`
(info) または `version_yanked` (warn) の検出項目として現れます。ACL を使う時、
pip やソースチェックアウトでインストールしたサーバーの更新コマンドはサーバーのホスト上のパスを含むので、
この 2 つがそれを示すのは、`check_update` と同じく全エージェントの読み取り権限を持つ呼び出し側だけです。
ほかの呼び出し側にはインストールの方法と空の `command` が返ります。

新しいリリースを示す答えには、そのリリースのリリースノートへのリンク `release_notes` が付き、
`message` は更新の前にそれを読むようエージェントに求めます。プラグインのインストールや置き換えといった、
更新時に利用者が手動で行う作業は、リリースノートの *When you upgrade* の節に書いてあります。
動いているサーバーはそのリリースノートより前に出たものなので、自分では伝えられません。
撤回されたリリースで、ほかに新しいものが無い時はリンクを付けません。

`recall` は同じ種類の通知をもう 1 つ運びます。`suggestion` で、セッションごとに 1 回、
ベクトルをローカルで探す想起の範囲 (source の絞り込みを含む) が走査窓の外に保存済みベクトルを
持つ記録を 1,000 件以上持ち、時間の手がかりが期間の残りを探すための粗探索の索引が無い時に付きます ([1 ビット粗探索](BINARY_COARSE_SEARCH_DESIGN.md#7-settings))。
中身は伝えるための `message` と、索引を作る `fix` の呼び出しです。作成には全エージェントへの
書き込み権限が要るので、決めるのは利用者です。

副作用として更新が行われることはありません。インストールするのは `apply=true` だけ
で、その後は**必ず再起動が必要**です。インストールを実行したプロセス自身が、
古いコードのまま動いているからです。

`apply=true` がインストールを行うのは、`CPERSONA_UPDATE_CHECK=apply` を付けて起動した
サーバーだけです。それ以外のサーバーでは何も起動せず、その設定名を示して
`applied: false` を返します。`install` にあるコマンドは人が実行するためのものです。
ツールを呼べる呼び出し側なら誰でもその引数を渡せます。また、インストールはその
サーバーの全エージェントが共有するソフトウェアを置き換えます。そのため、呼び出しで
インストールを許可するかどうかは、呼び出し側の引数ではなく運用者の設定で決まります。
どの段もサーバーの作業ディレクトリではなく利用者のホームディレクトリ (無ければ
ファイルシステムのルート) で、`PYTHONSAFEPATH=1` を付けて動きます。インストールに
pip を使う時は `python -P -m pip` として起動するので、サーバーを起動したフォルダーに
ある `pip` が動くことはありません。
git と uv は `PATH` のうち絶対パスの項目だけから探し、見つけたフルパスで起動します。
Windows の通常の探し方と違い、サーバーを起動したフォルダーを先に探すことはありません。

拒否される構成が 2 つあり、それぞれ理由があります。`uvx` では実行環境が起動引数を
キーとするキャッシュエントリなので、変更すべきは MCP クライアント側の設定です
(`uvx cpersona@latest`)。**ブランチ上にない**ソースチェックアウト (リリースタグを
チェックアウトしたクローンで、配備の仕方としては普通のものです) も同じように拒否されます。
detached `HEAD` からは `git pull` が fast-forward する先を持たないため、ツールは何も
実行する前に拒み、代わりに使うべき `git fetch --tags && git checkout <tag>` の形を
答えます。そのようなチェックアウトでは、`recall`・`check_health`・`check_update` が
示すコマンドも最初からこの形です。

`apply` は一度に 1 つしか走りません。先の `apply` がまだインストール中なら、
呼び出しが取り消されたものであっても、2 つ目は拒否されます。取り消された呼び出しは
待つのをやめるだけで、始めたインストールの段は最後まで走るからです。

`refresh=true` の取得が失敗した時は、既に分かっている判定をそのまま保ちます
(`checked_at` も動きません)。オフラインになっても、撤回されたリリースが撤回されて
いないことにはなりません。

`CPERSONA_UPDATE_CHECK=false` は、唯一の外向きリクエストを含めて機能全体を
無効にします ([何を送るか](architecture.md#transports))。

## セッション制御 { #session-controls }

| ツール | 何をするか |
|---|---|
| `pause_persistence` | TTL の間、書き込みを no-op にします。応答には `persisted: false` が付きます。id ではなくこれで分岐してください |
| `resume_persistence` | 書き込みを即座に再開します |
| `persistence_status` | 書き込みが停止中か、残り TTL はどれだけかを返します |

ベンチマークや、コーパスに残したくない使い捨ての探索に使ってください。

**影響範囲は `session_key` で決まります**。3 つのツールはいずれもそれを `scope` として
返します。停止と、それが覆うべき書き込み呼び出しに同じキーを宣言すれば、停止はその
キーだけを覆います (`scope: "session"`)。別のキーを送るセッションは、その停止で
書き込みを止められることも、停止を解除することもありません。キーは比較されるだけで検証され
ないので、分割されるのは呼び出し元ではなくキーです。同じ文字列を送る者は誰でも同じ
停止を共有します。

キーを指定しない場合、停止はキーを持たない全呼び出し元が共有するバケットに適用されます
(`scope: "process"`)。クライアントが自分のプロセスを所有する stdio では、その
バケットがセッションそのものです。streamable-HTTP の配備では 1 プロセスが全
クライアントに応じるため、キーなしの停止は、ほかのキーなしのセッションすべての書き込みを
止めます。また、それらのセッションには通知されません。

`persisted: false` の形に収まらない経路が 2 つあります。`check_health` と
`deep_check` はブロックされず `fix=false` に降格します。`migrate_channel_axis` は
dry-run を強制されて `repairs_skipped` を返し、`persisted` キー自体を持ちません。

## 分離のための引数 { #isolation-arguments }

3 つの分離軸は一様には提供されていません。`agent_id` はほとんどのツール (25 個) が受け取り、
`project_id` は 9 個、`channel` はちょうど 7 個 (`store` / `declare_associations` / `recall` /
`recall_with_context` / `reconstruct` / `traverse` / `archive_episode`) だけです。

これらは入れ子の階層ではなく独立した 3 軸であり、読み取り時に「空の値」と「省略」は
異なる意味を持ちます。[分離軸](architecture.md#isolation-axes) を参照してください。
