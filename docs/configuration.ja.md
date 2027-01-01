<!-- i18n-source: docs/configuration.md@blob:a5291d29224756ce278249bc881edac753512808 -->

# 設定リファレンス { #configuration }

> **対象: CPersona {{ version_line }}**。すべての設定は適切な既定値を持つ環境変数です。
> このページは正規のリファレンスであり、サーバーが読み込むすべての `CPERSONA_*` 変数を記載しています。
> README にはクイックスタート用のサブセットのみを記載しています。
> オン / オフの設定では、大文字・小文字を区別せず `true`、`1`、`yes`、または `on` と、
> `false`、`0`、`no`、または `off` を受け付けます。空の値は未設定として扱われ、
> それ以外の値を指定した場合は、ドキュメントに記載された既定値を維持し、警告をログに出力します
> (ただし、`CPERSONA_UPDATE_CHECK` はそのような値で無効になり、さらに `apply` という値も受け付けます。
> また、`CPERSONA_ALLOW_UNAUTHENTICATED_HTTP` は `true` という語のみによって有効になります)。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

## コア設定 { #core-settings }

| 変数 | 既定値 | 説明 |
|------|--------|------|
| `CPERSONA_DB_PATH` | `data/cpersona.db` | クライアントの作業ディレクトリからの相対パスで指定する SQLite データベースのパスです。セッション間で 1 つの記憶を維持するには、絶対パスを設定します |
| `CPERSONA_EMBEDDING_MODE` | *(未設定)* | 埋め込みモードです。`http` (ローカルの埋め込みサーバー)、`api` (OpenAI 互換エンドポイント。`CPERSONA_EMBEDDING_API_URL` の既定値は OpenAI のエンドポイントであるため、このモードではリクエストごとに課金されます)、または `none` を指定します。モードも URL も設定されていない場合、ユーザーがモデルと `cembedding` パッケージをインストールしていれば、CPersona は [独自のローカル埋め込みサービス](embedding-server.md) を実行します。`none` を明示的に記述すると、埋め込みはオフのままになります |
| `CPERSONA_EMBEDDING_URL` | *(未設定)* | 埋め込みサーバーの URL です (例: `http://127.0.0.1:8401/embed`)。モードと併せて指定した場合にのみ使用されます。モードなしで URL のみを指定した場合、埋め込みはオフのままになります |
| `CPERSONA_EMBEDDING_API_URL` | `https://api.openai.com/v1/embeddings` | `api` モードが POST するエンドポイントです。任意の OpenAI 互換の埋め込みエンドポイントを指定できます |
| `CPERSONA_EMBEDDING_API_KEY` | *(未設定)* | モードが指定するサーバーへ bearer トークンとして送信するキーです。`api` モードではエンドポイントに、`http` モードでは[キーを要求する埋め込みサーバー](embedding-server.md#another-machine)に送信します。`http` モードで有効なのはこの名前だけで、汎用名の `EMBEDDING_API_KEY` は使用されません |
| `CPERSONA_EMBEDDING_API_KEY_FILE` | *(未設定)* | 設定と環境変数にキーそのものを書かずに済むよう、`CPERSONA_EMBEDDING_API_KEY` に設定するキーを入れたファイルのパスを指定します。対象は `http` モードと `api` モードの両方で、`CPERSONA_EMBEDDING_API_KEY` とこの設定の両方を指定した場合はこのファイルを優先します。指定できるのはシンボリックリンクではない通常のファイルで、所有者だけが読み取り可能 (macOS と Linux では `0600`) である必要があります。ファイルはサーバーを起動するときに 1 回だけ読み込まれるため、キーを変更したあとはサーバーの再起動が必要であり、ファイルを読み取れない場合や使用できるキーがファイルにない場合はサーバーは起動しません。 |
| `CPERSONA_EMBEDDING_MODEL` | `text-embedding-3-small` | `api` モードが要求するモデルです。`http` モードではモデル名を送信せず (バックエンドが選択します)、この値は保存されたデータに対するラベルとしてのみ扱われ、バックエンドがフィンガープリントを返さない場合に使用されます (`CPERSONA_EMBEDDING_MODEL_MODE` を参照してください) |
| `CPERSONA_EMBEDDING_TIMEOUT_SECS` | `30` | 1 回の埋め込みリクエストに許容される秒数です |
| `CPERSONA_EMBEDDING_CACHE_SIZE` | `256` | メモリ上に保持するクエリ埋め込みの件数です。同じクエリテキストが繰り返された際に再度埋め込みを行わないようにします。単一テキストのリクエストのみがキャッシュされます。負の値は `0` (キャッシュなし) として扱われます |
| `CPERSONA_EMBEDDING_CACHE_TTL` | `300` | キャッシュされたクエリ埋め込みが使用可能な秒数です |
| `CPERSONA_EMBEDDING_MODEL_MODE` | `warn` | 現在のモデルとは異なるモデルのラベルが付いた保存済みベクトルに対する扱いです。すべてのベクトルには、それを生成した対象を示すラベルが書き込まれます。これはバックエンドが `GET /capabilities` から返すフィンガープリント (CEmbedding 0.9.0 以上)、それがなければ `api` トランスポートが送信するモデルまたは設定した名前、それもなければラベルなしです。ラベルの比較は、現在の識別情報 (報告されたフィンガープリント、または `api` トランスポートのモデル) がある場合にのみ行われます。`warn` は別のモデルが書き込んだベクトルを `check_health` (`embedding_model`) で報告し、recall の返却内容には一切影響しません。`reject` はそれらのベクトルとクエリの比較を停止するため、該当する行はキーワードのみで検索され、ベクトルの票なしでスコア付けされます。`off` は報告を行いません。2.6.3 より前に保存されたベクトルにはラベルが付いておらず、カウントされることはありません |
| `CPERSONA_VECTOR_SEARCH_MODE` | `local` | ベクトル検索の実行方式です (`local` はプロセス内のコサイン計算、`remote` はリモートへのオフロード)。`remote` は `CPERSONA_EMBEDDING_URL` と同じ場所のルートにある `/index`、`/search`、`/remove`、および `/purge` へ、そのクエリ文字列付きでリクエストを送信するため、URL の末尾は `/embed` である必要があります。それ以外の URL の場合、リモート呼び出しは一切行われず、その旨の警告が 1 回出力されます |
| `CPERSONA_STORE_BLOB` | `true` | `remote` モード時に、各埋め込みをデータベースの行にも保持するかどうかを指定します (ローカル検索では常に保持します)。`false` にするとベクトルはリモート索引にのみ置かれます。この場合、`/search` の障害時には recall はキーワードチャネルのみで動作し、データベースのバックアップにはベクトルが含まれません ([バックアップとリストア](operations.md#backup-and-restore)) |
| `CPERSONA_REMOTE_SEARCH_TIMEOUT_SECS` | `5.0` | recall がローカル検索へフォールバックするまでに、リモートの `/search` 呼び出しに許容される秒数です |
| `CPERSONA_REMOTE_INDEX_TIMEOUT_SECS` | `10.0` | 書き込み時にリモートの `/index` への送信に許容される秒数です。送信が失敗しても書き込み自体は失敗しません |
| `CPERSONA_FTS_ENABLED` | `true` | 起動時に全文 (キーワード) 索引を作成します。`false` にすると、索引を持たないデータベースには索引が作成されないままとなり、recall でキーワードチャネルを使用できません。`true` に戻すと、次回起動時に索引が作成され、保存済みの行からデータが投入されます。既に存在する索引を削除することはありません |
| `CPERSONA_LOGICAL_DIRECTORY` | `false` | 2.6 系における試験的機能です。`true` にすると `list_memories` が `path` を受け取れるようになり、レコードの読み取り専用フォルダビューを 1 階層分返します (エージェント、プロジェクト、チャネル、および各レコード時刻の UTC 年・月の順で、フォルダごとの記憶とエピソードの件数、ならびに月フォルダ内の参照を含みます)。何も保存・移動・絞り込みされず、recall の動作も変わりません。`false` の場合、ツールの定義および応答は従来のままになります |
| `CPERSONA_DECLARED_FOLDERS` | `false` | `true` にすると、エージェントがプロジェクト配下にフォルダを宣言し、各記憶やエピソードをいずれかのフォルダに振り分けられるようになります。`store` は `folder` を受け取り、`organize_folders` ツールでフォルダの作成・名前変更・移動・削除、およびレコードの振り分けと振り分け解除を行えます。`view: "folders"` を指定した `list_memories` は `path` ([agent, project, folder, ...]) でそれらを開き、`include_folders: true` を指定した `recall` と `reconstruct` は各レコードのフォルダを返します (応答の切り詰め後に、モードの上限外として追加されます (`folder_tokens`))。フォルダは分類のためのものであり、絞り込みを行うことはありません。どの検索もフォルダを読み取らず、レコード自体は書き換えないため、ロックされたレコードも振り分け可能です。`check_health` には `folder_unfiled` (info) と `folder_integrity` が追加されます。`false` の場合、すべてのツール定義および応答は従来のままになります。2 つのテーブルはいずれの場合も存在し、空のままになります |
| `CPERSONA_TOOL_SURFACE` | 未設定 | `tools/list` が表示するツールを制御します。`default` では 6 つのツール (`store`、`reconstruct`、`get_contents`、`archive_episode`、`update_memory`、`delete_memory`) と、それ以外のすべてのツールを同名の操作として実行する 3 つのゲートウェイ (`read_ops`、`write_ops`、`destructive_ops`) が表示されます (`read_ops(op="list_memories", args={...})`)。ゲートウェイは各操作が実行できる処理ごとに分かれているため、破壊的な呼び出しの前に確認を求めるホストでも、読み取りの前には確認が求められません。`read_ops(op="describe", args={"op": "<name>"})` は操作の完全な説明と引数を返します。`full` はすべてのツールを固有の名前で表示し、ゲートウェイは表示しません。未設定の場合、ストアの所有者がそのストアに対して選択した一覧が適用されます ([`/api/v1/tool-surface`](LOCAL_SERVICE_DESIGN.md#the-stores-tool-list))。選択がない場合、このバージョンで新規作成されたストアには `default` が適用され、既に利用されていたストアは `full` を維持します (既存のストア向けに書かれた指示はツールを名前で呼び出しており、クライアントは一覧に表示されるツールのみをモデルに呼び出させるためです)。そのようなストアでは、1 日 1 回 recall の応答に切り替え可能である旨の `suggestion` が含まれます。いずれかの値を設定するか、ストアに対してどちらかを選択すると、この提案の付与は停止します。クライアントは接続時に一覧を読み込むため、変更は次の接続に反映されます。HTTP サーバーはストアに対する新しい選択を次回起動時に読み込みます。クライアントは自身の MCP エントリの `env` にこれを設定し、中継が各リクエストとともに送信するため、1 つのストアを使う 2 つのクライアントで異なる値を取ることができます。値を送信しないクライアントには、サーバー自身の設定値が適用されます。既定の一覧では、`check_health`、`deep_check`、および `check_update` は読み取りのみを行い、`fix` と `apply` を拒否します。修復やインストールを行う形式は、`destructive_ops` 配下の `repair_health`、`repair_deep_check`、および `apply_update` です |
| `CPERSONA_DASHBOARD` | `true` | このサーバーが提供するデータベース向けの読み取り専用 [ダッシュボード](dashboard.md) をエージェントが開き、そのアドレスを人に伝えるための `open_dashboard` ツールを登録します。既定では stdio トランスポートで登録されます。HTTP 経由ではページがサーバー自身のループバック上で開かれてしまい人が到達できないため、HTTP では `CPERSONA_DASHBOARD_REMOTE` が有効な場合にのみツールが登録されます。`false` にするとツール定義が削除されます。`cpersona dashboard --db <path>` はどちらの設定でも動作します |
| `CPERSONA_DASHBOARD_REMOTE` | `false` | `true` にすると、HTTP トランスポートの `/dashboard/` 配下で [ダッシュボード](dashboard.md) を提供します。認証済みクライアントに `open_dashboard` が返すワンタイムリンク、または `cpersona dashboard --remote` が stdio プロキシの設定を使用して要求するワンタイムリンクから開き、そのクライアントが読み取り権限を持つエージェントのみを表示します。ID プロバイダーでサインインするクライアントは、アクセステーブルに `dashboard_sign_in` セクションがある場合 ([ACL 設定](ACL_DESIGN.md#4-configuration))、代わりにページ上でサインインして開きます。同じ設定により、bearer トークンを持つ呼び出し元に対して、同じアクセス範囲で `/api/v1/` 配下の [読み取り API](LOCAL_SERVICE_DESIGN.md#the-read-api) も提供されます。ダッシュボードには `CPERSONA_DASHBOARD_PUBLIC_URL` が必要ですが、読み取り API には不要です。使用可能なアドレスがない場合、サーバーはダッシュボードを提供せず、起動時にその理由をログに出力しますが、そのまま起動します (2.7.0b1)。`CPERSONA_DASHBOARD` が有効 (既定値) のままである必要があります。stdio では効果がありません |
| `CPERSONA_HTTP_WRITE_ROUTE` | `false` | `true` に設定すると、bearer トークンを持つ呼び出し元に対して、HTTP トランスポート経由で [書き込みルート](LOCAL_SERVICE_DESIGN.md#the-write-route) (`POST /api/v1/batch`) と [読み取り API](LOCAL_SERVICE_DESIGN.md#the-read-api) を併せて提供します (`cpersona import --write --remote` は書き込んだ行を読み取ります)。各操作は、同じ呼び出し元から MCP エンドポイントが受け取るツール呼び出しと同一です。1 回のリクエストに最大 100 件を含められます。`CPERSONA_DASHBOARD_REMOTE` とは独立しており、`CPERSONA_DASHBOARD_REMOTE` を有効にしてもこのルートは開かれません。stdio では効果がありません。ローカルサービスには常にこのルートがあります |
| `CPERSONA_DASHBOARD_SESSION_KEY` | *(未設定)* | リモートダッシュボードのセッション Cookie の署名に使用するシークレットです。未設定の場合、初回使用時にサーバーがストアの隣にファイル (`<name>-dashboard.key`、所有者のみアクセス可能) を作成します。この値を変更するか、そのファイルを削除すると、すべてのセッションが終了します |
| `CPERSONA_DASHBOARD_PUBLIC_URL` | *(未設定)* | 人がこのサーバーに到達するためのアドレスで、リモートダッシュボードのリンクの先頭に使われます (例: `https://memory.example.com`)。ダッシュボードのセッション Cookie には Secure 属性が付くため、https にするか、サーバーが待ち受けるループバックアドレスとポート (`CPERSONA_HTTP_HOST`、`CPERSONA_HTTP_PORT`) を直接記述した平文 http にする必要があります。`127.0.0.1` (既定値) または `0.0.0.0` で待ち受ける場合は `http://127.0.0.1:<port>`、`::1` または `::` で待ち受ける場合は `http://[::1]:<port>` です。`localhost`、もう一方のループバックアドレス、または別のポートは指定できません。ブラウザは `localhost` を ::1 と 127.0.0.1 の両方で名前解決するため、サーバーが使用していないアドレスまたはポートで別アカウントのプログラムが待ち受けてサーバーへ中継し、リンクとセッションを読み取る可能性があります。平文 http はブラウザがサーバー自身のソケットに到達する場合にのみ動作します。コンテナの公開ポートや別のポートへの転送を経由する場合は、https を使用してください。ユーザー名やバックスラッシュを含むアドレスも拒否されます。ブラウザが別のホストとして解釈するためです。平文 http では、セッションは Cookie ではなく、ページがそのタブ用に保持するトークンになります。Cookie の場合、ブラウザがそれをマシン上のすべてのプログラムに送信してしまうためです |
| `CPERSONA_DASHBOARD_STORES_PATH` | `~/.cpersona/` 内の `stores.json` | 各サーバーが起動時に開いたデータベースを書き出す一覧ファイルです。これにより、ターミナルやショートカットから実行された `cpersona dashboard` が最後に使われたデータベースを開きます。[ローカルサービス](LOCAL_SERVICE_DESIGN.md) は、実行時に使用するストアの設定 (API キーを含む) もここに書き出すため、稼働中のサービスが見つからない場合、ダッシュボードはその設定でサービスを起動します。パス、時刻、およびそれらの設定が含まれ、所有者のみアクセス可能です。設定は、このユーザーのプライベートファイルから、かつストアの設定名の下にあるもののみが読み戻されます。そのファイルではない一覧を指定した場合、ダッシュボードは理由を表示して停止します。`~` は展開されます |
| `CPERSONA_DASHBOARD_STORES` | `true` | `false` にすると、各サーバーが開いたデータベースやローカルサービスの設定を上記の一覧に書き出さないようにします。既に存在する一覧は引き続き読み込まれるため、`--db` なしの `cpersona dashboard` は一覧に記載されたストアを開き、記載がない場合は `--db` の指定を求めます。設定が記載されていない場合、稼働中のサービスが見つからないダッシュボードはデータベースファイルを直接読み込み、[`cpersona TOOL`](cli.md#calling-a-tool) はそのストアのサービスが稼働している間のみ動作します |
| `CPERSONA_RECALL_LOG` | 未設定 | recall を記録するかどうかです。未設定の場合はストアが決定します。所有者がローカルサービス ([`/api/v1/recalls`](LOCAL_SERVICE_DESIGN.md#recording-recalls)) 経由でそのストア用に選択した内容が使われ、選択がない場合は記録しません。`true` と `false` はその選択より優先されます。記録する場合は、各 `recall` および `reconstruct` 呼び出しのトレース (参照、順位、スコア、理由を含み、保存済みテキストは決して含みません) を、時刻・スコープ・クエリ・返却した参照とともに、ストアの隣のファイル (`<db>.recall-log.db`、所有者のみアクセス可能) に圧縮して保持します。他のどこにも保存されない各クエリのテキストが保持されます。所有者は、ローカルサービス経由で[保存済みの recall の削除](LOCAL_SERVICE_DESIGN.md#recording-recalls)ができます。永続化を一時停止したセッションでは何も書き込まれず、呼び出し元が受け取る応答も変わりません。12,000 行のストアでの計測では、これを有効にすると recall の所要時間が約 5 分の 1 長くなりました。同じファイルには、この設定にかかわらず書き込みの履歴も保持されます ([保持する内容](LOCAL_SERVICE_DESIGN.md#the-history-of-recalls-and-writes)) |
| `CPERSONA_RECALL_LOG_SIZE` | `200` | recall ログに保持する最新の呼び出し件数です (1 以上)。新しい行が書き込まれると、古い行は削除されます。保持件数が上限に達した後は、削除したクエリをファイルに残さないよう、記録した recall に応答した後に、毎回ファイル全体が書き直されます。この値が大きいほど、書き直しの所要時間は長くなります。同じファイルにある書き込みの履歴には、これとは別に 5,000 行の固定の上限があります |
| `CPERSONA_FOLDER_MAX_DEPTH` | `6` | プロジェクト配下に配置できるフォルダの階層数です (1 〜 16)。この値を下げても、より深い階層のフォルダは読み取り可能なままですが、上限を超える新規フォルダ作成と振り分けは拒否され、`folder_integrity` が上限を超えたフォルダを列挙します |
| `CPERSONA_RECALL_MODE` | `rrf` | recall の融合戦略です (`rrf`、`rsf`、または `cascade`)。詳細は後述します |
| `CPERSONA_RECALL_PREVIEW_CHARS` | `500` | プレビュー階層における、recall ツールが返すコンテンツの最大文字数です。`full_content=true` は応答あたり 200,000 文字の予算内で全文を返します (bug-211)。この予算を超えると、関連度の高い行から優先して全文を維持しつつ (bug-214)、残りの行はプレビュー階層へ縮退し、応答に `full_content_budget_chars` が含まれます。残りは `get_contents` が独自の 40,000 文字の予算内で取得します。`0` を指定すると、プレビュー階層と、そこへ縮退する予算 (`full_content=true` および一覧ツールの予算) が無効になります。無効化された階層へ縮退するとコンテンツが黙って欠落するため、切り詰めを無効にするとそこでも予算による縮退が無効になります。`get_contents` はいずれの場合も 40,000 文字の予算を維持します。切り詰めは行わず、予算を超えた未返却の参照は `deferred` として返されます。未設定の場合、`CPERSONA_RECONSTRUCT_DEFAULT_BUDGET` と `CPERSONA_RECONSTRUCT_MAX_BUDGET` はこのサイズの抜粋 1 件を収められるように引き上げられます |
| `CPERSONA_RECALL_EXCERPT_CHARS` | `800` | プレビューによって切り詰められた際に、recall の行がプレビューの横に付帯するクエリ関連の抜粋の文字数です。レコードのうち一致した部分を順位順にこの文字数まで収集し、本文順に表示します ([recall プレビュー階層: 抜粋 (excerpt、2.6)](RECALL_PREVIEW_TIER_DESIGN.md#excerpt-26))。全文が表示される行 (その応答の予算内に収まったすべての `full_content=true` 行を含む) には付帯しません。予算によりプレビューへ切り戻された `full_content=true` 行には付帯します。`0` で無効になり、プレビュー階層が無効な場合は常にオフになります |
| `CPERSONA_RRF_K` | `60` | RRF の平滑化パラメータです |
| `CPERSONA_RECALL_LIBRARY_MAX_LIMIT` | `10000` | ライブラリ層における `limit` と Recall Depth の上限です。recall ツールのスキーマでは `limit` の上限が 100 であるため、この値は全順位ベンチマークなどライブラリ自体の呼び出し元を制限します。この上限によって引き下げられた `limit` は警告としてログに出力されます |
| `CPERSONA_MAX_CONTENT_LENGTH` | `16000` | 保存される記憶またはエピソード 1 件あたりの最大文字数です。これを超える書き込みは切り詰められます。`check_health(fix=true)` も上限を超える既存の行を切り詰めるため、この値を下げると既に保存済みのデータも短縮されます。2.5.4a2 で `2000` から引き上げられました。埋め込みウィンドウを超える部分のテキストも、保存された行の全文を索引化するキーワードチャネル経由で検索可能です |
| `CPERSONA_MAX_METADATA_LENGTH` | `8000` | 書き込み時の `source` および `metadata` それぞれについて、シリアライズ後の JSON としての最大文字数です。JSON ドキュメントの一部は JSON ドキュメントではないため、これを超える場合は切り詰めず書き込みを拒否します |
| `CPERSONA_MAX_PROFILE_LENGTH` | `2000` | プロファイル行 1 件あたりの最大文字数で、記憶とは別に上限が設定されます。プロファイルはプレビューによる切り詰めが行われないため、この上限のみが長さを制限します。*すべての*応答に注入されるわけではありません。品質ゲートはプールが 50 行未満の間はプロファイル行を除外し、スコア付きの結果だけで `limit` が満たされる場合は `limit` によって切り捨てられます ([挙動契約: 7. プロファイル行はスコアを持たない](behavior-contracts.md#7-profile-rows-carry-no-score)) |
| `CPERSONA_CONFIDENCE_ENABLED` | `false` | 返却される各行に `confidence` 値を含めます。2.6.0a7 以降、`CPERSONA_CONFIDENCE_ORDERING=legacy` を指定しない限り、結果の並べ替えにも品質ゲートの判定基準にも使用されません ([挙動契約: 2. confidence は各行の横に返され、順位は決めない](behavior-contracts.md#2-confidence-scoring-overrides-the-fusion-mode)) |
| `CPERSONA_CONFIDENCE_ORDERING` | `fusion` | `fusion`: confidence は各行の横に返されるだけで他の処理には影響しません。`legacy`: 2.6.0a7 より前の挙動であり、confidence が有効な場合、結果が confidence スコアで再ソートされ、品質ゲートもそれを基準とするため、`CPERSONA_RECALL_MODE` が返却順を決定しなくなります |
| `CPERSONA_AUTO_CALIBRATE` | `false` | 起動時に自動較正を実行します |
| `CPERSONA_BLOCK_BUILD_ENABLED` | `true` | 各レコードに対して節サイズの Block を構築し、Block ごとに符号量子化ベクトルを 1 つ保存します ([Block による到達](BLOCK_REACH_DESIGN.md))。2.6.0 以降、既定で有効です。有効な間は、上限付きのバックフィルにより保存済みのレコードに対しても Block が構築されます。`false` の場合、埋め込み呼び出しも行もキュー処理も一切発生せず (「構築するが読まない」ではありません)、読み取り側が明示的に設定されていない限り、下記の読み取り設定も同時にオフになります |
| `CPERSONA_BLOCK_INDEX` | `true` | Block のアームの行を SQLite ではなくデータベースの隣のファイルから読み込み、同じ結果を返します ([Block の候補生成の約束: 3. 決定](BLOCK_CANDIDATES_CONTRACT.md#3-decisions)、[索引ファイル: Block の索引ファイル](index-files.md#the-block-index-file))。事前登録された実行ですべての結果を変えずに recall が高速化されたことを受け、2.6.7 以降、既定で有効です ([測定結果](https://github.com/Cloto-dev/CPersona/blob/master/benchmarks/measurements/results-recall-latency-block-index-file.md))。有効な場合、サーバーは Block が変更されたレコードのログを保持し、キューが起動時および Block 書き込み後にファイルを構築します。recall は変更されたレコードを SQLite から、それ以外のすべてのレコードをファイルから読み込み、ファイルでは厳密に回答できない状態については従来どおり SQLite を読み込みます。無効な場合、サーバーは起動時にそのログを停止し、ログへの書き込みを行いません。`CPERSONA_BLOCK_RETRIEVAL_ENABLED` が必要です。タスクキューを使わない場合は `python -m cpersona.block_index build` でファイルを構築します |
| `CPERSONA_BLOCK_RETRIEVAL_ENABLED` | `CPERSONA_BLOCK_BUILD_ENABLED` に従う | recall 時に Block 索引を読み込みます ([Block による到達](BLOCK_REACH_DESIGN.md))。対象は Block のアームおよび `reconstruct` が返す引用であり、主張は一致した Block から、それを支配する連続した文脈とともに引用されるか、不完全として報告されます。これにより到達したレコードは**予約**枠で採用されます。これは品質ゲートの後にそれらのために確保される固定の少数枠であり、それらの枠については品質ゲートに照会されず、他の枠に対する品質ゲートも変更されません。そのため、応答には要求された `limit` を最大その枠数だけ**超えて**行が含まれ、前リリースで返されていたすべての行も引き続き返されます。`CPERSONA_BLOCK_BUILD_ENABLED=true` が必要です。何も書き込まれない索引を読み込む設定は静かな無処理ではなく起動時エラーになります。ベクトル検索がリモートの場合は効果がありません (このアームはローカル検索が埋め込んだクエリベクトルに対して順位付けを行いますが、リモート検索ではクエリベクトルを生成しないためです) |
| `CPERSONA_TASK_QUEUE_ENABLED` | `true` | バックグラウンドタスクキューです (DB に永続化され、クラッシュから復旧可能) |
| `CPERSONA_TASK_MAX_RETRIES` | `3` | バックグラウンドタスクの試行回数です。この回数だけ失敗するとタスクは破棄されます |
| `CPERSONA_TASK_RETRY_DELAY` | `30` | 失敗したタスクを再試行するまでにキューが待機する秒数です。他の処理が待機している場合、失敗した索引構築または Block 構築はその処理を妨げないよう、代わりにキューの末尾へ回されます |
| `CPERSONA_SCOPE_STATS_CACHE` | `true` | recall が読み込むスコープごとの集計値 (品質ゲートのプール件数、および confidence 有効時のコーパス時間範囲) をキャッシュします。このプロセス自身の書き込みによって正確に無効化されます。`false` にすると recall のたびに再計算します |
| `CPERSONA_SCOPE_STATS_TTL_SECONDS` | `60.0` | 同じデータベースファイルに対して別プロセスが行った書き込みの後、キャッシュされた集計値が生存できる最大秒数です。アクティブな別の書き込み元がある共有ファイルではこの値を下げてください。`0` を指定すると再利用が無効になります |
| `CPERSONA_RECENT_RECALL_PENALTY` | `0.7` | 最近想起された記憶に対するペナルティです |
| `CPERSONA_RECENT_RECALL_WINDOW_MIN` | `5` | 最近の recall ペナルティのウィンドウ (分) です |
| `CPERSONA_MAX_MEMORIES` | `10000` | ベクトル検索の**スキャンウィンドウ**です (保存件数の上限ではありません)。順位付け対象となる最新の行数を指定し、新しさの事前分布としても機能します。より古いレコードに意味で到達するには、この値を広げるのではなく `CPERSONA_VECTOR_REACH` または far seats を設定してください。計測では、10,000 から 200,000 へ広げるとウィンドウ外の回答で NDCG@10 が 5 ポイント向上する代償として、ウィンドウ内の回答で 20 ポイント低下しました ([挙動契約: 4. ベクトルスキャンウィンドウ (`CPERSONA_MAX_MEMORIES`)](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories))。1 未満の値はウィンドウにならないため、`10000` にフォールバックして警告をログに出力します |
| `CPERSONA_VECTOR_SCAN_CHUNK_ROWS` | `512` | 索引ファイルではなくデータベースを読み込むベクトルスキャンが一度に取得する行数です。これはスキャンの速度ではなくメモリ使用量を制限するものであり、小さい値にするとスコアの最下位ビットが変動する場合があるため、既定値のままにしてください |
| `CPERSONA_VECTOR_REACH` | `0` | ベクトル検索がスキャンウィンドウを超えて参照できる範囲 (行数) です。**効果を得るには `CPERSONA_MAX_MEMORIES` を超える値である必要があります**。それ以下 (および既定値 `0`) では遠方リストが存在せず、追加処理は一切実行されません。それを超える場合、2 つの数値の間にある行が**第 2 のリスト**として順位付けされ、第 1 のリストと並行して融合されるため、ウィンドウは新しさの事前分布として機能し続けつつ到達範囲を独立して拡張できます。ローカルのベクトル検索および `rrf` / `rsf` 融合モードのみが対象です ([挙動契約: 4. ベクトルスキャンウィンドウ (`CPERSONA_MAX_MEMORIES`)](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)) |
| `CPERSONA_VECTOR_FAR_LIMIT` | `0` | 上記の第 2 のリストから融合へ渡す行数です。`0` (既定値) は**応答の `limit` と同じ値**を意味し、この設定がない場合とまったく同じ第 2 のリストになります。正の値を指定すると `min(limit, N)` 行に切り詰められます。候補件数を制限するだけで行のスコア算出には一切影響しないため、残る行は全長のリストの上位と一致します。`CPERSONA_VECTOR_REACH` が `CPERSONA_MAX_MEMORIES` を超えていない場合は無関係であり、第 1 のリスト自体の切り詰めは `limit` のままです ([挙動契約: 4. ベクトルスキャンウィンドウ (`CPERSONA_MAX_MEMORIES`)](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)) |
| `CPERSONA_FAR_SEATS_ENABLED` | `false` | far seats です ([1 ビット粗探索: 5. ウィンドウの外の席](BINARY_COARSE_SEARCH_DESIGN.md#5-far-seats))。1 ビット粗探索によって意味で発見された**スキャンウィンドウ外の**レコードのために、Block の予約枠の後に確保される 2 つの枠です。探索は `CPERSONA_MAX_MEMORIES` と `CPERSONA_VECTOR_REACH` の終端から開始され、上位候補は保存済みベクトルのコサイン類似度で再順位付けされたうえで、ベクトルアームの類似度下限を満たすもののみが残ります。Block の予約枠と同様に、この枠は既存の行を押し出しません。これらがない場合に recall が返していたすべての行が同じ順序で返され、応答には `limit` を最大 2 行**超えて**行が含まれます。この枠に入った行は `match_reason.signal` = `far` を報告し、そのレコードの recall 回数には加算されません。`python -m cpersona.vector_index build` が連続索引の隣に書き出す粗探索の索引は検索コストを下げるだけで結果を変えることは決してなく、これがない場合は代わりに保存済みベクトルが読み込まれます。無効な場合、この探索は実行されません。ベクトル検索がリモートの場合は効果がなく、エピソードは検索対象外です |
| `CPERSONA_CUE_COARSE_ENABLED` | 未設定 (`auto`) | time cue の残りです ([1 ビット粗探索: 6. time cue の残り](BINARY_COARSE_SEARCH_DESIGN.md#6-the-cue-arms-remainder))。time cue のベクトル側は、その期間のレコードのうち直近に保存された最大 `CPERSONA_MAX_MEMORIES` 件を順位付けします。検索される場合、**その期間の残り**は far seats が使用する 1 ビット粗探索にかけられ、保存済みベクトルのコサイン類似度で再順位付けされ、同じ類似度下限が適用されたうえで、上限付きリストとコサイン類似度でマージされます。3 つのモードがあります ([7. 設定](BINARY_COARSE_SEARCH_DESIGN.md#7-settings))。未設定、空、または `auto` (2.6.4 以降の既定値): 回答可能な粗探索の索引経由でのみ検索します。索引がない場合は検索されず、`false` と同じ recall 結果となり、応答の `time_cue.remainder` がその期間全体は検索されなかった旨を示します。`true`: 索引経由で検索し、索引がない場合はウィンドウ外のすべての保存済みベクトルを読み込みます。同じレコードが得られますが、コストはストアの規模に応じて増加します。`false` またはその他の値: 探索は実行されません。上限以下のレコードしか含まない期間では、どのモードでも同じ結果になります。これは time cue が発見できるレコードを変えるだけであり、行の移動方法、枠の埋め方、期間の広げ方は変えません。ベクトル検索がリモートの場合は効果がなく、エピソードは検索対象外です |
| `CPERSONA_RECALL_DEPTH_FLOOR` | `0` | Recall Depth です。`limit` で要求された件数にかかわらず、各検索アームが融合へ渡す最小候補件数を指定します。深さは `max(limit, this)` となり、`CPERSONA_RECALL_LIBRARY_MAX_LIMIT` で上限が抑えられます。`0` では `limit` と等しくなり、2.5 系と同じ連動動作となるため、この値を設定するまで順位付けは一切変わりません。`limit` を超える場合、応答に `depth` が含まれ、5 行の応答がアームあたり 5 件を超える候補から順位付けされたことを呼び出し元が確認できます。融合モードのみが対象です。`cascade` は段階的に `limit` 枠を埋めるため、深くするリストを持ちません ([Reliable Recall (2.6 系): 4. 深さは件数ではない](RELIABLE_RECALL_2_6.md#4-depth-is-not-count)) |
| `CPERSONA_RECALL_PROPAGATION_SEAT` | `false` | propagation seat です。`recall` の応答の後に 1 枠を確保し、同じクエリを Recall Depth 100 で 2 回目の順位付けを行った結果から、そのより深い順位での位置と応答の先頭行への近さによって最適と判定された行を入れます。既存の行を押し出さないため、`recall` は `limit` より 1 行多く返すことができ、その行には `match_reason.signal: "propagation"` が付きます。適用される各 recall に 2 回目の順位付けパスが追加されます。`recall` のみ (`recall_with_context` や `reconstruct` は対象外)、融合モードのみが対象であり、空のクエリには適用されません ([Reliable Recall (2.6 系): 関連の別枠 (propagation seat)](RELIABLE_RECALL_2_6.md#the-propagation-seat)) |
| `CPERSONA_RECALL_CUE_TIME_LIMIT_MS` | `1000` | time cue の 1 回の見直し (`time_cue` 付きの `recall` / `reconstruct`) の時間制限です。time cue の期間に該当がない場合、recall の所要時間が既にこのミリ秒数に達していない限り、期間を 1 回広げて再検索します。上限による停止は recall トレースに残されます ([想起のプロセス v0: 2.5 1 回の見直し](RECALL_PROCESS_DESIGN.md#25-one-revision)) |
| `CPERSONA_AUTOCUT_ENABLED` | `true` | autocut を有効にします。結果リストを最大のスコア差の箇所で切り詰めます。発火できるかどうかは融合モードに依存します (`CPERSONA_AUTOCUT_MIN_RESULTS` を参照してください) |
| `CPERSONA_AUTOCUT_MIN_GAP_RATIO` | `0.15` | autocut が区切りとみなす最小のスコア差を、最高スコアに対する比率で指定します。これに到達する差がない場合、リスト全体が維持されます |
| `CPERSONA_AUTOCUT_MIN_RESULTS` | `3` | この件数未満の結果セットは autocut の対象になりません。autocut は類似度スケールのシグナル (confidence 順 `CPERSONA_CONFIDENCE_ORDERING=legacy`、または `cascade` が生成する均質な生コサインのリスト) に対して発火し、`rsf` / `rrf` では意図的に動作しないため ([挙動契約: 6. autocut は類似度スケールのシグナルでしか発火しない](behavior-contracts.md#6-autocut-fires-only-on-similarity-scale-signals))、この設定が機能するかどうかは融合モードによって決まります |
| `CPERSONA_FUSED_GATE_ENABLED` | `true` | 融合後の品質ゲートを有効にします。これを無効化するのは最終手段です。無効にするとフィルタリングはプールサイズによるヒューリスティックにフォールバックし、粒度は粗くなりますが弱い一致は引き続き除外されます。失われるのは、このコーパスに対して計測された動作点です |
| `CPERSONA_DEGRADED_ADVISORY` | `true` | 選択した埋め込みバックエンドが利用できない間の recall の応答と、バックエンドのないストアの最初の recall の応答に `advisory` を添付します ([運用 Runbook: 埋め込みサーバー停止の検知](operations.md#detecting-a-dead-embedding-server)) |
| `CPERSONA_DEGRADED_ADVISORY_THRESHOLD` | `2` | 埋め込みのリクエストが何回連続で失敗したら、recall の応答の `advisory` で知らせるかを指定します。最小値は `1` で、`1` の場合は自身のリクエストが失敗した recall にその場で通知し、値を大きくすると通知までの失敗の回数が増えます。この設定は、欠けているベクトルの補完とヘルスチェックには関係せず、どちらも 2 回の失敗で停止します。 |
| `CPERSONA_UPDATE_CHECK` | `true` | プロセス起動ごとに 1 回 pypi.org を確認し、このサーバーの新しいリリースまたは取り下げられたリリースがあれば `recall` / `check_health` / `check_update` を通じて報告します ([送信内容: トランスポート](architecture.md#transports))。`false` はこの機能を完全に無効化します (リクエストなし、キャッシュファイルなし、通知なし)。`apply` は機能を有効にし、[`check_update(apply=true)`](tools.md#server-version) がインストールを実行できる唯一の値です。`true` の場合、その呼び出しは何も起動せず、人が実行すべきコマンドを提示します。これら 3 つ以外の値を指定した場合、他のオン / オフ設定のように既定値を使うのではなく、警告を出力して機能を無効化します。未設定の場合、別のプログラムが管理するインストールではオフになります (後述の `cpersona-managed-by` ファイル)。どの値を設定しても、更新が自動で行われることはありません |
| `CPERSONA_UPDATE_CHECK_INTERVAL_SECONDS` | `86400` | データベースの隣の `update-check.json` にキャッシュされた判定結果が使用可能な秒数です。この期間内の再起動ではリクエストを行いません |
| `CPERSONA_EPISODE_PENALTY_ENABLED` | `false` | エピソード境界ペナルティを有効にします ([挙動契約: 3. エピソード境界ペナルティ](behavior-contracts.md#3-episode-boundary-penalty)) |
| `CPERSONA_EPISODE_DECAY_RATE` | `0.01` | 境界より前の 1 時間あたりのペナルティ減衰率です |
| `CPERSONA_EPISODE_DECAY_FLOOR` | `0.5` | ペナルティの下限です (古い記憶は最大でも半減まで) |
| `CPERSONA_PRIOR_FAR_WEIGHT` | `1.0` | 両方の融合における遠方リストからの票の重みです (`0` 〜 `1`) ([一本化した事前分布: 2. 事前分布](PRIOR_FUNCTION_DESIGN.md#2-the-prior))。`CPERSONA_VECTOR_REACH` がウィンドウを超える値に設定されている場合にのみ意味を持ちます。`1` は割り引きなしの遠方票となり、`0` は両方の融合から遠方リストを除外するため、ウィンドウとリーチの間の領域はスキャンされません。far seats の位置は移動せず、引き続きリーチの終端から開始されます。far seats を有効にしたままリーチをオフにするには、`CPERSONA_VECTOR_REACH` を `0` に設定します |
| `CPERSONA_PRIOR_AGE_RATE` | `0` | 経過時間の重み `max(floor, 1 / (1 + age_hours × rate))` の減衰率です。品質ゲートを通過した行の順序を並べ替えるだけであり、行を採用したり除外したりすることはありません。`0` で無効になり、`deep` recall には適用されません |
| `CPERSONA_PRIOR_AGE_FLOOR` | `0.3` | 経過時間の重みの下限です |
| `CPERSONA_PRIOR_AGE_ANCHOR` | `newest` | 経過時間の基準点です。recall のスコープ内で最新の記憶 (`newest`。休止中のストアでも最後に使用されたときと同じ順位付けになります) または現在時刻 (`now`) を指定します |

汎用エイリアス `EMBEDDING_MODE` / `EMBEDDING_HTTP_URL` / `EMBEDDING_MODEL`
/ `EMBEDDING_API_URL` / `EMBEDDING_API_KEY` も受け付けられます。両方が設定されている場合は
`CPERSONA_` 接頭辞付きの形式が優先されます。プロバイダのキーが埋め込みサーバーに送信されないように、
`http` モードでは `EMBEDDING_API_KEY` を使用しません。
マーケットプレイスカタログおよびクイックスタートでは汎用名が使用されています。

**CPersona をパッケージングする場合**、サーバーを起動する前に、自身のプログラムが構築・更新する環境のルート (Python の `sys.prefix`) に `cpersona-managed-by` というテキストファイルを作成します。1 行目には利用者に知られているプログラム名を UTF-8 かつ 80 文字以内で記述します。これにより、CPersona は `CPERSONA_UPDATE_CHECK` が設定されていない限り更新確認のリクエストを行いません。また、インストールコマンドを表示せず、`check_update(apply=true)` でもインストールを実行せず、更新を行うプログラムとしてその名前を示します。1 行目を名前として使用できないファイルであっても、同様に有効として扱われます。設定ではなくファイルにしているのは、1 つのストアを使うクライアントがすべて同じ設定で動作しなければならないためです。そのプログラムだけが設定する環境変数では、利用者の他のクライアントが利用できなくなります。

1 つのストアを使うクライアントは [1 つのサーバー](local-service.md) を共有します。ここで返される応答は、クライアント自身の環境ではなく、そのサーバーが起動された環境を示します。このファイルを持たないインストールからサーバーが起動された場合、アプリ側のクライアントにはそのインストールの更新確認とコマンドが表示されます。アプリからサーバーが起動された場合、利用者の他のクライアントにはアプリ経由で更新するよう案内されます。

## reconstruct の件数 { #reconstruction-count }

`reconstruct` の各呼び出しで `count` を指定します。`count` が制限するのは **組み立てられた recall 項目** であり、保存されている行や検索の深さではありません。件数の設定も呼び出し引数もない場合、上限は **10** (設定された最大値がそれより低い場合はその最大値) です。

| 変数 | 既定 | 説明 |
|----------|---------|-------------|
| `CPERSONA_RECONSTRUCT_DEFAULT_COUNT` | `10`、または `CPERSONA_RECONSTRUCT_MAX_COUNT` の方が低い場合はその値 | 呼び出し元が `count` を省略したときに使用される上限です。2.6.0 以降では 10 (推奨構成の測定に用いた件数) であり、最大値を超える値を明示的に設定すると起動エラーになります。 |
| `CPERSONA_RECONSTRUCT_FORCED_COUNT` | *(未設定)* | すべての呼び出しで呼び出し元の件数と既定値を上書きします。依然として上限であり、決して件数を埋める目標ではありません。 |
| `CPERSONA_RECONSTRUCT_MAX_COUNT` | `10` | 絶対上限です。これを超える要求はクランプされ、報告されます。`mode: "pro"` では上限は少なくとも 15 (Pro 独自のウィンドウであり、その上限は代わりにペイロードをトークン数で制限します) になります。強制件数は引き続き適用されます。これは実験的な上限であり、実証的に最適な件数ではありません。 |
| `CPERSONA_RECONSTRUCT_ADJACENCY_SECONDS` | `60` | 同じプロジェクトおよびチャネルの同じソースからの候補を 1 つの項目にバンドルするために、時間的に何秒以内である必要があるかを指定します。バーストは最初の行から計測されるため、短い間隔が連続しても数時間の会話が結合されることはありません。`0` を指定すると、このバンドルは無効になります。 |
| `CPERSONA_RECONSTRUCT_QUOTE_CHARS` | `800` | 項目の先頭引用です。そのレコードの一致した部分をこの文字数までランキング順に詰め、テキスト順に表示します (recall の抜粋と同じ詰め方です)。この文字数以下のレコードは全体が引用されます。`0` の場合は、2.6 より前と同様に、代わりに支配的な単一のパッセージをプレビュー層で切り詰めて引用します。 |
| `CPERSONA_RECONSTRUCT_FULL_QUOTES` | `5` | 先頭から何件の項目に上記の完全な先頭引用サイズを適用するかを指定します。2.6.4 以降。 |
| `CPERSONA_RECONSTRUCT_TAIL_QUOTE_CHARS` | `400` | それ以降のすべての項目の先頭引用サイズです。未設定のままの場合、`CPERSONA_RECONSTRUCT_QUOTE_CHARS` の方が低ければその値に合わせて引き下げられます。明示的に設定する値は 0 より大きく、`CPERSONA_RECONSTRUCT_QUOTE_CHARS` 以下でなければならず、そうでなければ起動時にサーバーが停止します。それと同じ値にすると、2.6.4 より前と同様にすべての項目が同じサイズで引用されます。2.6.4 以降。 |
| `CPERSONA_RECONSTRUCT_SEQUENCE` | `items` | `mode: "full"` で予算が切り出すペイロードの並び順です。この設定の値にかかわらず、`lite` と `pro` は `whole` を切り出します。`items` はすべての先頭引用を項目順に並べ、続けて各項目の抜粋を順に並べます。`evidence` は各項目の先頭レコードの全パッセージをレコードをまたいで 1 つの順序に並べ、それを切り出します。項目の先頭引用は、その切り出しに含まれた自身のレコードのパッセージをテキスト順に表示したものになり、パッセージが 1 つも収まらなかった項目は返されません ([証拠の配分](EVIDENCE_ALLOCATION_DESIGN.md))。`whole` は長さによる下限枠の後ろに同じ順序を置きます。まず引用サイズ (`CPERSONA_RECONSTRUCT_QUOTE_CHARS`) 以下のすべての先頭レコードを項目順に全体そのまま置き、その後にそれより長いレコードのパッセージを evidence の順序で並べます。予算を増やしても、パッセージが取り除かれることは決してありません。`CPERSONA_RECONSTRUCT_QUOTE_CHARS` が 0 より大きい場合にのみ参照されます。実験的機能です。2.6.5a1 以降 (`whole` は 2.6.5a3 以降)。 |
| `CPERSONA_RECONSTRUCT_DEFAULT_BUDGET` | `4000` | `mode: "full"` で呼び出し元が `budget` を省略したときの、引用テキストの文字数によるペイロード予算です (`lite` は 2,800 文字を使用し、`pro` は自身の上限に収まる限り使用します)。ウィンドウの先頭引用サイズの合計の方が大きい場合は、その合計値になります。未設定のままの場合、プレビュー層の抜粋 1 件分まで引き上げられ、`CPERSONA_RECONSTRUCT_MAX_BUDGET` の方が低ければその値に合わせて引き下げられます。件数と予算のスイープによって選定されるまでの暫定値です。 |
| `CPERSONA_RECONSTRUCT_FORCED_BUDGET` | *(未設定)* | すべての呼び出しで呼び出し元の予算と既定値を上書きします。 |
| `CPERSONA_RECONSTRUCT_MAX_BUDGET` | `20000` | 予算の絶対上限です。これを超える要求はクランプされ、報告されます。未設定のままの場合、`CPERSONA_RECALL_PREVIEW_CHARS` の方が大きいときはプレビュー層の抜粋 1 件分まで引き上げられます。これを超える既定値または強制値、あるいはプレビュー層の抜粋 1 件分未満の任意の値を設定すると、起動時にサーバーが停止します。 |
| `CPERSONA_RECONSTRUCT_TOP_K` | `20` | 呼び出しで `top_k` を省略したときに、`reconstruct` 配下の recall がバンドル処理に渡す候補数です。設計上 `count` とは独立しており、`CPERSONA_RECALL_LIBRARY_MAX_LIMIT` で上限が制限されます。 |
| `CPERSONA_RECONSTRUCT_MAX_HOPS` | `2` | 呼び出しで `max_hops` を省略したときに、`mode: "full"` (関係ホップをたどる唯一のモード) で探索がたどる関係ホップ数です。5 を超える値は 5 に引き下げられ、応答にその旨が記載されます。 |
| `CPERSONA_RECONSTRUCT_MAX_EVIDENCE` | `40` | 呼び出しで `max_evidence` を省略したときに項目ごとに保持される行数です。100 を超える値は 100 に引き下げられ、応答にその旨が記載されます。 |

優先順位は `forced ?? requested ?? default` であり、最大値で上限が制限されます。最大値を超える既定値または強制値は起動エラーになります。`count=5` で有効な項目が 2 件しか生成されない場合、`effective_count=5`、`returned_count=2`、および `shortfall_reason` とともに 2 件を返します。`requested_count` と `count_policy` はサーバーが件数をクランプまたは強制した場合にのみ追加されます。要求どおりに受け入れられた件数は改めて記載されません。ウィンドウを埋めるために項目を重複させたり、クラスタを分割したり、選定を緩和したりしません。件数を強制してもこの規則は変わりません。バンドル処理は決定論的な出所キーを使用しており、任意のテキスト間の意味的な等価性を確立するものではありません。

## 較正と品質ゲート { #calibration-and-the-quality-gate }

`calibrate_threshold` は保存されているベクトルを測定し、ベクトルアームのコサイン下限と融合後の品質ゲート (`CPERSONA_FUSED_GATE_ENABLED`) の 2 つを設定します。起動時の較正と `set_recall_precision` は、何も指定しない呼び出しと同じ既定値を使用します。

| 変数 | 既定 | 説明 |
|----------|---------|-------------|
| `CPERSONA_VECTOR_MIN_SIMILARITY` | `0.3` | 独自の較正済みしきい値を持たないエージェントに対するベクトルアームのコサイン下限です。`agent_id` なしの較正で置き換えられます。 |
| `CPERSONA_RRF_THRESHOLD_FACTOR` | `0.5` | `rrf` と `rsf` では、融合とゲートがその後に判定するため、ベクトルアームは下限にこの値を掛けた値までの行を通過させます。`cascade` は下限そのものを使用します。 |
| `CPERSONA_CALIBRATE_SAMPLE_SIZE` | `200` | 呼び出しで `sample_size` を指定しないときにサンプリングされる記憶の数です。`CPERSONA_CALIBRATE_MAX_SAMPLE` で上限が制限されます。 |
| `CPERSONA_CALIBRATE_METHOD` | `separation` | 呼び出しで `method` を指定しないときのベクトル下限の設定方法です。`separation` はランダムなペアと時間的に近接して保存された記憶を最もよく分離するコサイン値を選び、`percentile` はランダムなペアの類似度の分位数を、`zscore` はそれらの平均に標準偏差の `CPERSONA_CALIBRATE_Z_FACTOR` 倍を加えた値を取ります。 |
| `CPERSONA_CALIBRATE_PERCENTILE` | `0.95` | 呼び出しで指定がないときに `percentile` が使用する分位数です。1 を超える値はパーセントとして解釈され、(0, 100] の範囲外の値は警告を出して `0.95` にフォールバックします。 |
| `CPERSONA_CALIBRATE_Z_FACTOR` | `1.0` | 呼び出しで指定がないときに `zscore` が使用する `z` の値です。±10 の範囲にクランプされます。 |
| `CPERSONA_CALIBRATE_FLOOR` | `0.05` | ベクトル下限とゲートの双方で、較正が設定できる最小値です。 |
| `CPERSONA_CALIBRATE_TEMPORAL_WINDOW_MIN` | `30` | `separation` およびゲートにおいて、2 つの記憶が関連しているとみなされる時間差 (分) です。そのようなペアが 10 組未満の場合、ベクトル較正は代わりにサンプリングされた各記憶の最近傍を使用します。 |
| `CPERSONA_CALIBRATE_ON_MODEL_CHANGE` | `true` | 保存されている較正を使用できない場合 (較正が存在しない、コーパスの埋め込み次元が変更された、またはスコアリングバージョンが変更された場合)、起動時に再較正を行います。`CPERSONA_RECALL_MODE` の変更、または信頼度で recall の順序を決めるかどうかの変更 (信頼度が有効な状態での `CPERSONA_CONFIDENCE_ORDERING=legacy`) は、recall ゲートが比較するスコアが変わるため、スコアリングの変更とみなされます。この設定と `CPERSONA_AUTO_CALIBRATE` の両方が無効な場合、古い較正は適用されず、`calibrate_threshold` が実行されるまで `deep_check` がその状態を報告します。 |
| `CPERSONA_RECALL_PRECISION` | `balanced` | 較正済み曲線上でゲートを置く位置です。`strict` (無関係な行が少なく、取りこぼしが多い)、`balanced`、`lenient` (取りこぼしが少なく、無関係な行が多い) があり、特異度の重みはそれぞれ 2.0、1.0、0.5 です。`set_recall_precision` でエージェントごとに上書きできます。 |
| `CPERSONA_FUSED_GATE_BETA` | `CPERSONA_RECALL_PRECISION` に従う | 名前付きレベルを置き換える生の特異度の重みです。 |
| `CPERSONA_FUSED_GATE_SAMPLE_QUERIES` | `40` | 1 回のゲート較正の抽出で疑似クエリとして使用する保存済み記憶の数です。それぞれ 1 回の recall を実行します。 |
| `CPERSONA_FUSED_GATE_CALIBRATION_DRAWS` | `5` | ゲート較正 1 回あたりの独立した抽出回数です。適用されるゲートはそれらの中央値であるため、1 回の較正では「抽出回数 × サンプルクエリ数」回の recall を実行します。 |

## 信頼度スコア { #confidence-score }

`CPERSONA_CONFIDENCE_ENABLED=true` の場合、返される各行に `confidence` 値が付与されます。`CPERSONA_CONFIDENCE_ORDERING=legacy` では、この値が結果の並び順を決め、品質ゲートの基準にもなります。これらの設定はその値だけを決めるものであり、それ以外には影響しません。

スコアは `sqrt(c × t) × r × p` であり、コサイン値を持たない行では `sqrt(t) × r × p` です。`c` は下記の下限と上限の間で再スケーリングされたコサイン値、`t` は時間減衰、`r` は解決済み係数、`p` は直近 recall ペナルティ (`CPERSONA_RECENT_RECALL_WINDOW_MIN` 以内の場合の `CPERSONA_RECENT_RECALL_PENALTY`) です。`deep=true` では `t`、`r`、`p` が 1 に設定されます。

| 変数 | 既定 | 説明 |
|----------|---------|-------------|
| `CPERSONA_COSINE_FLOOR` | `0.2` | `c = 0` に対応付けられるコサイン値です。これより低い値も 0 になります。 |
| `CPERSONA_COSINE_CEIL` | `0.75` | `c = 1` に対応付けられるコサイン値です。これより高い値も 1 になります。 |
| `CPERSONA_DECAY_RATE` | `0.005` | `t = 1 / (1 + age_hours × rate)` であり、減衰下限を下回ることは決してありません。`CPERSONA_REFERENCE_HOURS` を超える期間にわたるコーパスでは、この率が「期間 / 基準時間」で割られるため、数か月にわたるストアは 1 週間にわたるストアよりも緩やかに減衰します。 |
| `CPERSONA_DECAY_FLOOR` | `0.3` | 一度も recall されていない行における `t` の最小値です。 |
| `CPERSONA_DECAY_CEIL` | `0.5` | recall によってその下限を引き上げられる最大値です。 |
| `CPERSONA_RECALL_BOOST` | `0.02` | recall によって下限が引き上げられる幅です。`ln(1 + recall_count) × this` で計算され、最後の recall からの経過時間とともに減衰します。 |
| `CPERSONA_BOOST_DECAY_RATE` | `0.002` | その減衰です。引き上げ幅に `1 / (1 + hours_since_last_recall × rate)` を掛けます。 |
| `CPERSONA_REFERENCE_HOURS` | `168` | 減衰率が設定値どおりに適用されるコーパス期間です。 |
| `CPERSONA_MIN_TIME_RANGE_HOURS` | `24` | 減衰率のスケーリングが前提とする最短のコーパス期間です。 |
| `CPERSONA_RESOLVED_DECAY_FACTOR` | `0.3` | 解決済みとしてアーカイブされたエピソードの `r` の値です。それ以外のすべての行では `r = 1` になります。 |

## コーパス規模の上限 { #corpus-scale-caps }

これらはコーパスに応じて増大する処理 (索引の保守、健全性の修復、較正のサンプリング) に上限を設けます。

いずれも絶対的な行数であり、およそ 10,000 行のコーパスに合わせて設定されており、その規模では全体を対象としていました。150,000 行のコーパスに対しては、同じ数値でもサンプリングとなります。上限が作用してもエラーは決して発生せず、より小さな結果が返されます。症状が出るのを待つのではなく、意図的に引き上げてください。

| 変数 | 既定 | 説明 |
|----------|---------|-------------|
| `CPERSONA_VECTOR_INDEX_MAX_EXCLUDED_IDS` | `10000` | ベクトル索引が *穴* として指定できる行数です。これには、ファイル内に配置できなかった行 (非標準の `created_at` を持つ行) と、構築実行時に埋め込みを持たなかった行が含まれます。これらの行は、クエリごとにライブテーブルから ID で読み込まれます。この行数を超えると索引は一切構築されず、recall は (正確だが低速な) 全件スキャンのままになります。これは、一括インポート後に埋め込みのバックログが解消されるまでの間に生じる状態です。既定値は 150,000 行のコーパスの 6.7% をカバーします。最悪のケース (指定されたすべての穴がその後埋め込みを得た状態) では、次の再構築でそれらが吸収されるまで、クエリあたりおよそ 65 ms のコストがかかります。 |
| `CPERSONA_REEMBED_ROW_CAP` | `5000` | 1 回の `check_health(fix=true)` 実行で再埋め込みする、埋め込みを持たない行数であり、報告される `repairable` 件数の上限でもあります。埋め込みは書き込みロックの取得前に行われるため、この上限によってプリフェッチの実時間とロック中の `UPDATE` 回数が制限されます。大きなバックログをより少ない実行回数で解消するには、この値を引き上げます。以前の既定値 500 では 50,000 行のバックログに 100 回の実行が必要であり、さらにバックログが `CPERSONA_VECTOR_INDEX_MAX_EXCLUDED_IDS` を超えている間は索引も構築できません。 |
| `CPERSONA_NEAR_DUPLICATE_ROW_CAP` | `5000` | `deep_near_duplicate` が比較する埋め込み済みの行数です。この比較のメモリ使用量は O(n²) です。1024 次元ベクトルでの実測では、5,000 行で約 100 ms の間に最大 266 MB、10,000 行で最大 982 MB に達します。そのため、既定値では大規模コーパス全体を対象とするのではなくサンプリングを行います。 |
| `CPERSONA_INVALID_SOURCE_CLASSIFY_CAP` | `10000` | 1 回の `check_invalid_source_type` 実行で分類する、不正な `source` 行の数です。コストは 1 行あたりの JSON パース (マイクロ秒単位) であるため、上記の上限値よりも大きく設定できます。上限を超えるとサンプルが不完全となり、チェックは自身の重大度を引き下げません。つまり、上限によって失われるのは判定であり、正確性ではありません。 |
| `CPERSONA_NORMALIZATION_SCAN_CAP` | `10000` | `deep_unnormalized_content` が 1 回の実行で読み込む行数です。Unicode 正規化は SQL の述語にできないため (SQLite には NFC 関数がありません)、結果を返すにはテキストを読み込む必要があるチェックであり、この上限によって「コーパス全体を読み込む」事態を防いでいます。上限を超えると、下限値が総数として読み取られるのではなく、結果に `complete: false` と示されます。 |
| `CPERSONA_CALIBRATE_MAX_SAMPLE` | `5000` | 呼び出し元がどのような値を指定しても適用される、`calibrate_threshold` の `sample_size` に対する絶対的な上限です。近接重複の上限と同じ O(n²) 行列への入力となり、上限のない値によって接続上のすべてのエージェントのメモリが枯渇するのを防ぐために存在するため、マシンが収容できる範囲内でのみ引き上げてください (上記の実測値を参照してください)。 |

## エクスポートとインポート { #export-and-import }

`export_memories` と `import_memories` は、サーバーのマシン上で、呼び出し元が指定したパスのファイルに書き込みおよび読み込みを行います。

| 変数 | 既定 | 説明 |
|----------|---------|-------------|
| `CPERSONA_EXPORT_DIR` | *(未設定)* | 両ツールのパスが収まらなければならないディレクトリです。設定されている場合、シンボリックリンクを辿った結果がこのディレクトリまたはその配下に解決されるパスのみが受け入れられます。名前が単に同じ文字列で始まる兄弟ディレクトリは範囲外です。未設定の場合、`..` セグメントを含むパスのみが拒否され、ACL ファイルがある場合は両ツールがすべてのエージェントへのアクセス権限を要求します ([クライアント別の権限 (ACL)](ACL_DESIGN.md))。ACL ファイルがある場合、どのような名前で指定されていても、この設定がデータベースのディレクトリまたはそれを含むディレクトリである間はサーバーが起動しません。サーバーはデータベースの隣に独自のファイルを保持しており、1 つのエージェントに制限されたクライアントがサーバーより先にそのファイルを作成できる可能性があるためです。データベースのディレクトリ内のディレクトリは受け入れられます。 |
| `CPERSONA_MAX_IMPORT_BYTES` | `104857600` | `import_memories` が読み込むファイルの最大サイズ (バイト単位、100 MiB) です。これより大きいファイルは 1 行もインポートされる前に拒否され、この変数名を含むエラーが返されます。`export_memories` にはこのような上限がないため、大規模コーパスのエクスポートや `include_embeddings=true` で書き出されたファイルは、インポートが受け入れるサイズより大きくなることがあります。そのようなファイルを復元する前にこの値を引き上げてください。 |

## 運用コンテキスト { #operating-context }

サーバーがオンデマンドで読み込む運用者所有のファイルであり、編集内容は再起動なしで反映されます。接続時にすべてのクライアントへ送信される指示、有効な `project_id` 値の一覧、および `@auto` の既定値が含まれます ([サーバー供給の運用コンテキスト](OPERATING_CONTEXT_DESIGN.md))。ファイルが存在しない場合や読み取れない場合は機能は休止状態のままとなり、パースできないファイルは `check_health` で報告されます。

| 変数 | 既定 | 説明 |
|----------|---------|-------------|
| `CPERSONA_OPERATING_CONTEXT` | *(未設定)* | 大文字・小文字を問わず `off` を指定すると、ファイルの有無にかかわらず機能が無効になります。それ以外の値では有効のままとなります。 |
| `CPERSONA_OPERATING_CONTEXT_PATH` | `~/.cpersona/` 内の `operating-context.toml` | 読み込むファイルです。`~` は展開されます。 |

## ローカルサービス { #the-local-service }

2.7 以降、stdio 経由で `cpersona` を起動するクライアントは、同一マシン上でストアごとに 1 つ用意されるサーバーへ中継されます。このサーバーは初回使用時に起動し、アイドル状態になると停止します。クライアントがどのサービスを使用するかを決定する条件や、異なる設定を持つクライアントが拒否される理由については、[ローカルサービスの設計](LOCAL_SERVICE_DESIGN.md) を参照してください。パスで指定されないストア (`:memory:` や `file:` 形式の名前) を使うクライアントには、そのクライアント専用のサービスが起動され、コンテナの最初のプロセスである `cpersona` は、終了する前にそのストアのサービスを停止します ([ローカルサービス](local-service.md#what-a-client-start-does))。クライアントが自身のプロセス内で処理されることはありません。2.7.0a2 までクライアントを自身のプロセス内で処理する設定だった `CPERSONA_LOCAL_SERVICE=off` は、2.7.0b1 以降は読み取られません。

| 変数 | 既定 | 説明 |
|----------|---------|-------------|
| `CPERSONA_SERVICE_IDLE_MINUTES` | `30` | リクエストも接続中のクライアントもない状態で、サービスが停止するまでに待機する分数です。`0` を指定すると、`cpersona service stop` が実行されるまで稼働し続けます。 |
| `CPERSONA_SERVICE_DIR` | `~/.cpersona/` 内の `services` | サービスがトークンおよびログとともに保存される場所です (所有者のみ)。 |

## リモート (HTTP) トランスポート { #remote-http-transport }

既定のトランスポートは stdio で、MCP クライアントがプロセスを所有し、ネットワークは関与しません。代わりに HTTP 経由で提供するには、`CPERSONA_TRANSPORT=streamable-http` を設定します。1 つのサーバーと複数のクライアントという構成になり、ネットワーク経由で到達可能です。

サーバー自体には TLS がなく、HTTP トランスポートには認証設定が必要です。サーバーの起動、その前面に配置する TLS プロキシ、認証、クライアントの接続、および OAuth サインインについては [HTTP 経由での利用](http.md) で説明しています。この節では変数を一覧にします。

| 変数 | 既定値 | 説明 |
|----------|---------|-------------|
| `CPERSONA_TRANSPORT` | `stdio` | `stdio`、または HTTP 経由で提供するための `streamable-http`。空の値は未設定として読み取られるのではなく、起動時に拒否されます。クライアントが接続されていない stdio はエラーなしで即座に終了し、コンテナイメージは既定で `streamable-http` となっているため、そこで空の値に上書きするとサーバーが静かに停止してしまいます |
| `CPERSONA_HTTP_HOST` | `127.0.0.1` | バインドアドレス |
| `CPERSONA_HTTP_PORT` | `8402` | バインドポート |
| `CPERSONA_AUTH_TOKEN` | *(未設定)* | すべてのリクエストで必要な Bearer トークン |
| `CPERSONA_ALLOW_UNAUTHENTICATED_HTTP` | `false` | 認証を一切行わずに HTTP トランスポートを実行します。有効化するのは `true` という語 (大文字・小文字を問わず) のみであり、真に見えるだけの値で認証が無効化されることはありません。`1`、`yes`、`on` を指定しても、サーバーは引き続き `CPERSONA_AUTH_TOKEN` なしでの HTTP トランスポートの起動を拒否します |
| `CPERSONA_ACL_FILE` | *(未設定)* | クライアントごとのケーパビリティモード。エージェントごとの読み書き grant を持つ名前付き Bearer トークンを用い、既定で拒否します ([クライアント別の権限 (ACL)](ACL_DESIGN.md) を参照) |
| `CPERSONA_OAUTH_RESOURCE` | *(未設定)* | RFC 9728 メタデータで公開され、クライアントから返送されることを期待する正規リソース識別子。この値が空の間、ディスカバリは無効のままとなります ([OAuth 対応](OAUTH_DESIGN.md) を参照) |
| `CPERSONA_OAUTH_AUTHORIZATION_SERVERS` | *(未設定)* | クライアントが認証先とする発行者 (issuer) URL の空白区切りまたはカンマ区切りの一覧。1 つも指定されていない間、ディスカバリは無効のままとなります |
| `CPERSONA_OAUTH_SCOPES` | *(未設定)* | 401 応答および `scopes_supported` で通知されるスコープ。クライアントは要求されたものをそのまま返送し、認可サーバーは自身が定義していないスコープを `invalid_scope` で拒否するため、利用する発行者が定義しているスコープのみを通知してください |
| `CPERSONA_OAUTH_JWKS_URI` | *(未設定)* | このサーバーがメタデータを読み取れないプロバイダ向けの、発行者の署名鍵の取得先。通常は発行者自身のメタデータから検出されます。認可サーバーがちょうど 1 つ設定されている場合を除き無視されます |
| `CPERSONA_ALIAS_LEDGER_FILE` | DB の横の `alias_ledger.json` | subject ごとのエイリアス台帳の配置先。`"per_subject": true` の行の背後にある、サーバーが書き込む `(issuer, subject) → alias` マップです ([OAuth 対応 §12](OAUTH_DESIGN.md) を参照)。運用者が所有する ACL ファイルとは異なりサーバーが書き込むため、既定ではデータベースの横に配置されます |
| `CPERSONA_HTTP_MAX_BODY_BYTES` | `4194304` | 1 つのリクエストボディに対するバイト単位の予算。`Content-Length` から読み取るのではなく、到着時にカウントされます |
| `CPERSONA_HTTP_BODY_LIMIT_MODE` | `reject` | 上記の予算を超過した際の動作。`reject` は 413 を返して読み取りを停止します。`warn` は超過を報告し、同じ予算に制約される MCP トランスポートに拒否を委ねます。`off` はカウントとトランスポートの制限を無効化します |
| `CPERSONA_EXTERNAL_CONTEXT_MODE` | `warn` | 宣言されたフィールドが文字列でない `recall_with_context` エントリに対する動作。`warn` はそのフィールドを欠落として読み取り、`context_field_issues` に該当エントリを記載します。`reject` は呼び出しを拒否します。`off` は安全な読み取りを維持しつつ報告を省略します |
| `CPERSONA_FUTURE_TIMESTAMP_SKEW_SECONDS` | `300` | 呼び出し元が指定した `timestamp` が、書き込みで誤りと見なされるまでにこのサーバーの時計よりどれだけ先行していてよいか |
| `CPERSONA_FUTURE_TIMESTAMP_MODE` | `warn` | 許容幅を超えるタイムスタンプに対する動作。`warn` は行を保存し、ログおよび書き込み自体の応答で報告します。`reject` は書き込みを拒否します。`off` は報告せずに保存します |

**ボディ予算は、超過したボディを拒否します。** このサーバーのほかのすべての上限 (`CPERSONA_MAX_CONTENT_LENGTH` やその他の上限) はツールハンドラによって適用され、ボディ全体が受信・解析された後に実行されます。それらの上限は保存される内容を制限するものであり、到着にかかるコストについては何も制約しません。

`CPERSONA_HTTP_MAX_BODY_BYTES` はバイトが到着した時点でカウントされ、サーバーが実際に受信したチャンクの合計として算出されます。`Content-Length` なしでチャンク送信されたボディも、`Content-Length` が実サイズより少なく申告されているボディも、どちらも実際に到着した量で計測されます。既定の 4 MiB は、このサーバーが受け入れ可能な最大の単一 `store` の約 29 倍、200 ターンの会話を運ぶ `recall_with_context` の 10 倍であるため、通常のトラフィックはこれを大きく下回ります。

既定のモードは `reject` です。予算を超過したボディには 413 が返され、残りは読み取られません。2.7 より前の既定は `warn` であり、ボディ全体がそのまま渡され、その下では呼び出し元の grant に関わらず、1 つのリクエストボディについてサーバーが保持する量を制限するものが何もありませんでした。

MCP トランスポートはリクエストボディを解析前にバッファリングし、`off` を除くすべてのモードで同じ予算に制約されます。`Content-Length` で予算超過が宣言されているボディは、一切読み取られる前にそこで拒否されます。`warn` の下では、宣言なしに到着して予算を超過したボディはログに出力された後、トランスポートによって拒否されます。ボディの読み取り中に検出された超過は、1 回目、10 回目、100 回目、1,000 回目、および以降 10 の累乗の発生ごとにログに出力されるため、ログ行が溢れることも消えることもありません。

`off` はカウントとトランスポートの制限をまとめて無効化するため、リクエストボディを制限するものは何もなくなります。トラフィックに 4 MiB を超えるサイズが必要な場合は、代わりに `CPERSONA_HTTP_MAX_BODY_BYTES` を引き上げてください。

stdio 起動時に中継先となるローカルサービスも各メッセージに同じ予算を適用するため、予算を超過したメッセージは処理されずエラーが返されます。

**コンテキストエントリの構造が明示されるようになりました。** `recall_with_context` の `external_context` 内の各エントリは、`role`、`content`、`name`、`user_id`、`timestamp` の 5 つの文字列フィールドを宣言していますが、2.5.12 より前はスキーマに最初の 2 つのみ記載されていました。残りの 3 つも最初からずっと読み取られていたため、スキーマに沿って作業する呼び出し元は `timestamp` が参照されていることを知る手段が一切ありませんでした。`timestamp` なしで送信されたエントリは、日付のないグループに統合され、日付のあるすべてのメッセージより前にソートされます。

存在するものの文字列ではないフィールドは、そのフィールドが意味し得る値を何も示さないため、欠落として読み取られ、エントリはそのフィールドなしで統合されます。その後、応答には該当エントリのインデックスとフィールド名を記載した `context_field_issues` が含まれるため、何も黙って吸収されることはありません。

代わりにそのような呼び出しを拒否するには、`CPERSONA_EXTERNAL_CONTEXT_MODE=reject` を設定します。規則を初めて明示するリリースで現在動作しているペイロードが動作を停止するべきではないため、既定は `warn` のままです。スキーマが宣言して**いない**フィールドは引き続き受け入れられて無視されるため、これらと並行して独自の管理情報を載せている呼び出し元も動作し続けます。

**時計より進んだタイムスタンプは、小さな誤差ではなく主張です。** `store` は呼び出し元が指定した `timestamp` を受け取り、信頼度曲線は `max(0, now - timestamp)` を参照します。したがって、未来のタイムスタンプが付いた行は、たった今書き込まれたものとしてスコア付けされ、翌日になってもまだ時計より進んでいるため決して減衰しません。

より大きな影響はほかの行に及びます。コーパスの期間が減衰の *速度* をスケーリングするため、2099 年のタイムスタンプが付いたたった 1 行によって 3 週間のコーパスが 70 年に引き伸ばされ、スコープ内のほかのすべての行について時間軸が平坦化されてしまいます。

許容幅が存在するのは、呼び出し元の時計がこのサーバーの時計と同一ではないためです。タイムスタンプは別のホストで生成され、ネットワークホップを経て到着するため、正常なクライアントであってもサーバーが読み取る時刻よりわずかに先の時刻を正当に指定することがあります。それを誤ったタイムスタンプと切り分けるのが `CPERSONA_FUTURE_TIMESTAMP_SKEW_SECONDS` です。ちょうど `now + allowance` は受け入れられ、それを超えるもののみが報告されます。

既定のモードは `warn` であり、何かが拒否される前に実際のトラフィックに対して許容幅を確認できるようになっています。行はこれまでと同様に保存され、書き込みの応答には `timestamp_ahead_of_clock` が含まれ、ログには変更すべき設定名が記載されます。代わりにそのような書き込みを拒否するには、`CPERSONA_FUTURE_TIMESTAMP_MODE=reject` を設定します。どちらの経路もテストされています。強制を有効化しても変更されるのは設定であり、コードパスではありません。

`archive_episode` も、エピソードの開始時刻および終了時刻として保持する履歴タイムスタンプに同じ規則を適用します。エピソードのスコア付けと順序付けにはそれらの時刻が使われるためです。許容幅、モード、およびログ行は同じであり、`warn` では応答に `timestamp_ahead_of_clock` が含まれ、`reject` はアーカイブを拒否します。

意図的にこの設定の対象外とされているものが 2 つあります。

復元 (`import_memories`) は、すべてのモードにおいて該当する行を報告した上でそのままインポートします。`future_timestamps` はタイムスタンプが先行している記憶の件数を、`future_episode_timestamps` は開始または終了が先行しているエピソードの件数をカウントします。エクスポートは出力されたときとまったく同じ状態で復元できなければならず、ここで拒否すると、まさに調査する価値のある行について往復で欠損が生じてしまいます。

読み取れないタイムスタンプもこの検出項目では報告されません。その行は `invalid_timestamp` で報告されます。読み取れないとは、その列を読み取るどの処理も時刻として位置付けられないことを意味します。SQLite の日付関数のみが読み取れる表記 (`2500000` のようなユリウス通日、2 月 30 日、小文字の `z`) は、SQLite が読み取る通りに判定されます。`future_timestamp` チェックおよび時間フィルタがそのように読み取るためです。これらでは、`2500000` は 2132 年として扱われます。そのようなタイムスタンプのうち時計より進んでいないもの (たとえば `now`) は引き続き `invalid_timestamp` の対象となり、`fix=true` を指定するとその行の `created_at` に置き換えられます。

`store` はこれらの表記を一切保持しません。2.7.0b1 以降、すべてのモードにおいてこのサーバー自身のパーサーが読み取れないタイムスタンプを拒否します。拒否時には送信すべき形式として、ISO-8601 形式の時刻 (オフセットがない場合は UTC として読み取られます) が示されます。そのようなタイムスタンプがストアに入るのは、復元 (上記の通りに受け入れられます) を経由する場合、または 2.7.0b1 より前のバージョンによる場合に限られます。

すでに保存されている行については、`check_health` が `future_timestamp` を報告し、`fix=true` を指定するとロックされた行には触れずに、それぞれの行が引き続き正しく保持している挿入時刻である自身の `created_at` から各行を復元します。エピソードは `future_episode_timestamp` の対象であり、`fix=true` は先行している開始または終了を同様にエピソード自身の `created_at` から復元します。

### stdio プロキシ { #the-stdio-proxy }

`python -m cpersona.proxy_stdio` を使用すると、stdio のみに対応するクライアントが HTTP トランスポートを実行しているサーバーを https 経由で利用できるようになります。読み取った各メッセージをそのサーバーへ転送し、`CPERSONA_AUTH_TOKEN` を Bearer トークンとして送信します。[`cpersona proxy --remote ID`](http.md#a-server-registered-in-cpersona) は、デスクトップアプリ CPersona+ に登録されているサーバー用の同じプロキシです。アドレスとトークンを CPersona+ から取得し、`CPERSONA_REMOTE_URL` と `CPERSONA_AUTH_TOKEN` は読み取りません。

| 変数 | 既定値 | 説明 |
|----------|---------|-------------|
| `CPERSONA_REMOTE_URL` | (なし) | サーバーの https MCP エンドポイント。プロキシはそれ以外のアドレスを使用しません。平文 http では、このマシン上でも別のマシン上でも、名前でもアドレスでも、そこで待ち受けているもの (サーバーの停止中にそのポートを取得した別のアカウントなど) がトークンを受け取ってしまうためです。それ以外の値が指定された場合や未設定の場合、プロキシは何も送信せず、各リクエストに対して代わりに使用するものを返します。このマシン上のサーバーの場合はサーバーの `CPERSONA_DB_PATH` を指定した `cpersona` コマンド (ローカルサービスへ中継します)、別のマシン上、コンテナ内、または仮想マシン内のサーバーの場合はその https アドレスです。プロキシはリダイレクトに追従せず、ログにはユーザー名、パスワード、およびクエリを除いた URL を出力します |
| `CPERSONA_PROXY_MAX_INFLIGHT` | 8 | stdin から読み取られたもののまだ応答が返っていないメッセージ数。同時リクエスト数の上限にもなります。1 未満の値は 1 として扱われます |

## recall 融合モード (`CPERSONA_RECALL_MODE`) { #recall-fusion-mode-cpersona_recall_mode }

- **`rrf`** (既定) — Reciprocal Rank Fusion。順位のみでベクトルチャネルと FTS チャネルを統合します。堅牢かつスケール非依存ですが、スコアの大きさを破棄します。
- **`rsf`** — Relative Score Fusion。クエリごとに各チャネルの生スコア (ベクトルはコサイン、キーワードは bm25) を min-max 正規化して合算するため、キーワードチャネルの bm25 の大きさが統合後も保持されます。**トピックドリフトが起きやすいコンテキストや、空白区切りのない言語 (例: 日本語) のコンテキストで推奨されます**。こうしたコンテキストでは、その大きさが、`rrf` では平坦化されてしまう識別シグナルとなります (Weaviate の `relativeScoreFusion` に相当。ClotoCore の `RECALL_CONTAMINATION_AB_2026-06-14` レポート §10–12 を参照)。

  正規化に伴う代償に注意してください。各チャネルで最もスコアの低い行が 0.0 に固定され、候補を 1 件のみ返すチャネルではその行が 1.0 に固定されます。したがって、融合スコアはクエリに対する類似度を測定するのではなく、同時に取得された候補の中でのその行の位置付けを表します。

  autocut はその固定値に対して動作しません。類似度スケールのシグナルでしか発火しないためです ([挙動契約 §6](behavior-contracts.md#6-autocut-fires-only-on-similarity-scale-signals))。しかし、品質ゲートは依然として融合スコアをコサインスケールのしきい値と比較します。そのため、既定であり[日本語 / CJK コーパス](operations.md#japanese-and-cjk-corpora)の指針が前提としている `CPERSONA_CONFIDENCE_ENABLED=false` では、強く一致する行であっても強い候補群の中で最も弱いという理由で除外される可能性があり、弱い単独の一致が通過する可能性があります。`CPERSONA_CONFIDENCE_ORDERING=legacy` の下で信頼度を有効にすると、ゲートの判定対象が信頼度スコアに移り、この挙動を回避できますが、すぐ下で説明する代償が伴います。`rrf` が引き続き既定です。
- **`cascade`** — 順次チャネル補完 (レガシー)。

**2.6.0a7 以降、`CPERSONA_CONFIDENCE_ENABLED=true` は返される順序を変更しません**。順序は融合モードによって決まり、各行とともに信頼度値が返されます。以前のリリースでの挙動である `CPERSONA_CONFIDENCE_ORDERING=legacy` の下では、信頼度スコアリングによって結果セットが再ソートされ、品質ゲートは融合スコアではなく信頼度スコアを基準に動作します。

1,545 件のドキュメントから成るコーパスに対する 394 件のクエリで計測したところ、そのレガシー挙動の下で信頼度を有効にした場合、`rsf` と `rrf` は**全 394 件**のクエリで同じ行を同じ順序で返しました。信頼度を無効にした場合、両者が一致したのは 10% 未満でした。

したがって、`legacy` の下で順位の変化を期待して融合モードを設定する場合は、信頼度を無効のままにするか、モードが影響するのは返される順序ではなくどの記憶が考慮されるかであると想定してください。既定の `fusion` 順序付けの下では、信頼度の有効・無効にかかわらず、モードが順序を決定します。
