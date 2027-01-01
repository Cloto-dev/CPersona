<!-- i18n-source: docs/embedding-server.md@blob:88e38e44c0ab70f607fa5018d94565d9d0d09ecb -->

# 埋め込みサーバー { #embedding-server }

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

CPersona のベクトル検索は、各レコードと各クエリのテキストを HTTP 経由で埋め込みサーバーに送信し、返されたベクトルを比較します。このページはそのサーバーのリファレンスであり、満たすべき契約、リファレンスサーバーの実行と監視の方法、使用するモデル、およびストアを別のモデルへ移行する方法について説明します。セットアップは[「はじめに」の「2. 埋め込みサーバーをセットアップする」](getting-started.md#2-set-up-an-embedding-server-recommended)で行います。

**何も設定していない場合、CPersona はサーバーを自身で実行します**。設定は不要で、必要なのは次の 2 つです。

- CPersona が動作する環境に、`cembedding` パッケージがインストールされていること。`embedding` extra を指定すると、CPersona とともにインストールされます (`uvx --from "cpersona[embedding]==2.7.0b2" cpersona`、または `pip install "cpersona[embedding]==2.7.0b2"`)。この機能には 2.7.0b2 以降のバージョンが必要です。2.7 がプレリリースである間、バージョンを省いたコマンドでは最新の安定版 2.6 が入ります。2.6 には `embedding` extra と、このページの下に出てくるコマンドはありません。別の方法で `cembedding` をインストールする場合は、ローカルサービスに対応した最初のリリースである 0.10.0 以降が必要です。あるクライアントのエントリを変更したあとは、そのストアのほかのクライアントのエントリも変更してからクライアントをすべて終了し、`cpersona service stop` を 1 回実行して、クライアントを再び起動してください。稼働中の CPersona サービスは、起動したときの環境と設定を保持します。その環境へ `pip install` を行った場合は、この操作なしで認識されます。
- モデルに対するユーザーの同意があること。`cpersona embedding install` は取得対象 (int8 ONNX 形式の bge-m3、約 0.6 GB) を提示して確認を求め、同意を得てから取得します。CPersona のほかの機能からモデルがダウンロードされることはありません。

Windows に限り、これらに加えて ONNX Runtime 用の Microsoft Visual C++ のライブラリが必要です。多くのコンピューターにはインストール済みですが、新規にセットアップした Windows には未インストールです。ライブラリが無い場合、サービスは起動時に終了し、終了理由にライブラリの名前を表示します。その場合は、[Visual C++ 再頒布可能パッケージ](https://aka.ms/vc14/vc_redist.x64.exe)をインストールするか、管理者権限が無い場合は `msvc-runtime` パッケージを CPersona と同じ環境にインストールしてください (`uvx --from "cpersona[embedding]==2.7.0b2" --with msvc-runtime cpersona`)。

条件がそろうと、CPersona はユーザーの埋め込みサービスをバックグラウンドで検出するか起動します。タイミングは CPersona の起動時と、ベクトルが必要になった時点で稼働中のサービスが見つからないときです。1 つのサービスがそのユーザーのすべてのストアで共有されます。リクエストがない状態が 30 分続くとサービスは停止します。保存処理も recall もサービスの起動を待ちません。その間に保存されたレコードには、あとからベクトルが付与されます。recall はキーワードでランキングし、サービスが起動処理中であることを示します。起動できないサービスや、1 件も埋め込みを行わないまま毎回終了するサービスは、30 秒後に再試行され、その後は間隔が広がり最長で 5 分ごとになります。`service.log` を含むサービスのファイルは `~/.cembedding` に置かれます。モデルの実行に使う ONNX Runtime は、既定で使用状況データを Microsoft へ送信します。CPersona が起動するサービスは `ORT_DISABLE_TELEMETRY=1` を設定して起動するため、この送信は無効です。

`cpersona embedding hold` は、稼働中かどうかにかかわらずこのサービスを停止し、停止したままにします。`cpersona embedding start` は停止維持を解除してサービスを起動し、`cpersona embedding status` は停止維持の状態かどうかを表示します。いずれのコマンドもモデルをダウンロードしません。再び起動するまで、そのユーザーのすべてのストアは埋め込みサーバーがない場合と同様に動作します。recall はキーワードでランキングしたうえでユーザーがサービスを停止したことを示し、レコードはベクトルなしで保存されます。これらは失敗として数えられず、その間にサービスの起動が試みられることもありません。起動後は、稼働中の CPersona サービスが不足しているベクトルの追加を数秒以内に自動で開始します。停止維持はファイル `~/.cembedding/service.hold` で表されます。停止維持に対応していない以前のバージョンの CPersona のクライアントはサービスの起動を試みますが、起動されたサービスは処理を行わずに終了します。`cembedding` も停止維持に対応していないバージョンの場合、そのサービスは `cpersona embedding hold` を再度実行するまで稼働し続けます。

`GET /api/v1/state` は `vectors` の下に、ベクトルが使用中かどうかと使用されていない理由を返します。起動に失敗した場合は即座にここへ反映されます。一方、recall の `advisory` への反映は遅れます。ほかの埋め込みサーバーと同様に、recall で最初に失敗したリクエストはまだ報告されず、2 回連続で失敗したときに報告されるためです。そのため、起動失敗後の最初の recall はキーワードでランキングされ、`advisory` が付かない場合があります。それ以降の recall はサービスが正常に動作するまで直近の失敗理由を返します。

`CPERSONA_EMBEDDING_MODE` または `CPERSONA_EMBEDDING_URL` が設定されている場合、この自動実行は無効になります。`CPERSONA_VECTOR_SEARCH_MODE=remote` を設定した場合も同様です。指定したモードがそのまま使用されます。URL は `CPERSONA_EMBEDDING_MODE=http` と併用した場合にのみ使用されます。このモード (`CPERSONA_EMBEDDING_MODE=http`) を指定していない場合、埋め込みは一切行われず、`GET /api/v1/state` の `vectors` にもその旨が示されます。このページの残りの部分では、ユーザー自身が実行するサーバーについて説明します。

## 契約 { #the-contract }

CPersona は特定の埋め込みサーバーに依存しません。次を実装する任意の HTTP エンドポイントに `CPERSONA_EMBEDDING_URL` を指定します:

```
POST /embed
Request:  { "texts": ["string", ...] }        # non-empty array
Response: { "embeddings": [[float, ...], ...], "dimensions": <int> }
```

CPersona は **`embeddings`** のみを読み取り、それ以外は読み取りません。`dimensions` はリファレンスサーバーが返す値でありクライアントは無視するため、これを省略するバックエンドでも動作します。CPersona が送信するのは **1 リクエストあたり最大 64 件のテキスト** (レコードの文の Block を構築するとき。それ以外では 32 件) であり、リファレンスサーバーは最大 100 件まで受け付けます。この範囲のバッチ上限について、事前に考慮する必要はありません。

見落としやすい要件が 3 つあります。いずれも気づかれないままランキングを低下させます:

- **埋め込みは必ず L2 正規化されている必要があります。** CPersona は類似度をそのままの内積として計算するため、正規化されていないベクトルを返すバックエンドでは、ベクトルの大きさによってランキングに偏りが生じます。サポート対象のすべてのバックエンド (クライアントの `api` モードおよびすべての CEmbedding プロバイダ) は、すでに正規化を行っています。
- **契約にロールの区別はありません。** クエリとドキュメントは、指示プレフィックスなしで同じ呼び出しを通ります。プロンプトプレフィックスを使うモデル (e5 型、プロンプト付き bge) は、ここでは性能が低下します。対称型または検索統合型のモデル (jina-v5-nano、bge-m3、MiniLM) が想定された用途に適しています。
- **同じ URL の背後でモデルを入れ替えると、コーパスが無効になります。** `/embed` の契約にはモデルの識別情報が含まれません。`GET /capabilities` にも応答するバックエンド (CEmbedding 0.9.0 以上) はフィンガープリントで自身を識別し、2.6.3 以降では保存されるすべてのベクトルにそのラベルが付与されるため、`check_health` は別のモデルが書き込んだベクトル数をカウントします (`embedding_model_mismatch`)。古いバックエンドや別のバックエンドでその報告が得られない場合、CPersona が入れ替えを判別できるのは埋め込みの*次元数*による場合のみであり、同じ次元数の別モデルへの入れ替えは検出できません。2.6.3 より前に保存されたベクトルにはラベルがなく、一切カウントされません。

  入れ替えを検出しても、修復は行われません。`check_health(fix=true)` は blob が NULL の行を再埋め込みしますが、次元数チェックが NULL にするのは*長さ*が誤っている blob のみです。同じ次元数のモデルへ入れ替えた後はすべての blob が想定どおりのサイズになるため、NULL になるものはなく、再埋め込みも行われません。すでに blob を持つ行を強制的に再埋め込みするツールはありません。コーパスが再構築されるまでの間、`CPERSONA_EMBEDDING_MODEL_MODE=reject` を設定すると古いベクトルとクエリの比較が停止され、それらの行はキーワードのみで検索されるようになります。

  復旧するには、コーパスを再構築します。`delete_agent_data` を実行し、[「ファイルとほかのツールの記憶の取り込み」の「コーパス索引と同期のパターン」](importing.md#corpus-indexing-and-sync-patterns)にある再構築パターンに従って再度 `store` を行い、その後 `calibrate_threshold` を実行します。

## リファレンスサーバー { #the-reference-server }

[CEmbedding](https://github.com/Cloto-dev/CEmbedding) (MIT) は bge-m3 をオンデバイス (CPU) で実行し、まさにこのエンドポイントを公開します:

```bash
# Download the model into ./data/models
uvx --from "cembedding[onnx]" cembedding-download-model --model bge-m3

# Run the server (it reads ./data/models from the current directory)
EMBEDDING_PROVIDER=onnx_bge_m3 uvx --from "cembedding[onnx]" cembedding
```

または、`pip install "cembedding[onnx]"` で PATH に配置し、`cembedding-download-model --model bge-m3` を実行してから `EMBEDDING_PROVIDER=onnx_bge_m3 cembedding` を実行します。ソースをチェックアウトした場合は、同じ 2 つの手順が `python -m cembedding.download_model --model bge-m3` と `EMBEDDING_PROVIDER=onnx_bge_m3 python -m cembedding` になります。毎回プロバイダを指定してください。指定せずに起動したサーバーは、直前にダウンロードしたモデルとは別のモデルを提供します。

`onnx_bge_m3` は、bge-m3 の int8 ONNX 変換版 ([Xenova/bge-m3](https://huggingface.co/Xenova/bge-m3)、約 550 MB、1024 次元) を読み込みます。Apple Silicon では、`mlx_bge_m3` と `auto_bge_m3` が MLX 経由で bge-m3 を fp16 で実行するため高速ですが、出力されるベクトルは ONNX のものと異なるため、1 つのストアではどちらか一方を使い続けてください。

ONNX Runtime は、既定で使用状況データを Microsoft へ送信します ([ONNX Runtime のプライバシーに関するページ](https://github.com/microsoft/onnxruntime/blob/main/docs/Privacy.md))。この送信を無効にするには、サーバーの環境変数に `ORT_DISABLE_TELEMETRY=1` を設定します。このリポジトリの `compose.yaml` では設定済みです。

いずれの場合も、`HTTP embedding endpoint started on http://127.0.0.1:8401/embed` と表示されるはずです。CPersona を接続する前に動作を確認してください:

```bash
curl -s http://127.0.0.1:8401/embed \
  -H 'content-type: application/json' \
  -d '{"texts":["hello world"]}' | head -c 200
```

CPersona に必要なのは URL のみです。ただし、**リファレンスサーバーの監視方法は重要**であり、一見自然な方法では動作しません。

これは単なる HTTP プロセスではなく、MCP サーバーです。既定のトランスポートでは、フォアグラウンドの stdio 上で MCP セッションを実行し、バックグラウンドタスクから REST の `/embed` エンドポイントを提供します。**そのため、サーバーの生存期間は stdin に紐づいています**。EOF に達するとセッションが終了し、`finally` 節が HTTP タスクをキャンセルします。

サービスマネージャは stdin を `/dev/null` に接続してプロセスを起動します。その状態で起動すると、サーバーはポートをバインドし、`HTTP embedding endpoint started` をログ出力したあと、**同じ秒内にステータス 0 で終了します**。スーパーバイザは正常終了と判断し、CPersona は何も応答しない URL を向いたままになります。

開いたままの stdin を与えてください。サービスマネージャ配下では、パイプを保持する仕組みを通して実行します: `ExecStart=/bin/sh -c 'sleep infinity | cembedding'`。ターミナル上では、ターミナル自体がすでにこれを行っています。

`EMBEDDING_TRANSPORT=streamable-http` は stdin を読み取らないため、問題なく監視できます。しかし、REST の `/embed` の**代わりに** MCP エンドポイントを提供するため、`/embed` に POST する CPersona の `http` モードでは選択肢になりません。

## 別のコンピューター上のサーバー { #another-machine }

別のコンピューター上で動作する埋め込みサーバーを使用できます。サーバーにトークンを設定し、同じトークンを CPersona のキーに設定します:

```bash
# On the other machine. A long random token: openssl rand -hex 32
CEMBEDDING_AUTH_TOKEN=<token> EMBEDDING_PROVIDER=onnx_bge_m3 cembedding

# In CPersona's settings
CPERSONA_EMBEDDING_MODE=http
CPERSONA_EMBEDDING_URL=https://embed.example/embed
CPERSONA_EMBEDDING_API_KEY=<token>
```

CPersona は、このサーバーへのすべてのリクエストでキーを `Authorization: Bearer <key>` として送信します。`CPERSONA_VECTOR_SEARCH_MODE=remote` のベクトル索引のルートも対象です。リダイレクトには従わないため、URL には最終的な宛先を指定してください。2.7.0b1 までの `http` モードはキーを送信せず、キーを要求するサーバーは `401` を返していました。

- **キーは `CPERSONA_EMBEDDING_API_KEY` に設定します。** 汎用名の `EMBEDDING_API_KEY` は `http` モードでは送信されません。この変数には外部プロバイダのキーが設定されていることが多く、別のサーバーに渡してはならないためです。サーバーが `401` を返す場合は、キーが送信されていないか、キーが異なります。設定にキーを書かないようにするには、自分だけが読み取れるファイルにキーを保存し、`CPERSONA_EMBEDDING_API_KEY` の代わりに `CPERSONA_EMBEDDING_API_KEY_FILE` にそのファイルを指定します ([設定リファレンス](configuration.md))。
- **信頼できるネットワークの外では `https` を使用してください。** 各リクエストには、記憶と検索のテキスト、およびキーが含まれます。証明書を設定したリバースプロキシまたは暗号化されたトンネルをサーバーの前に置き、サーバー自体は `127.0.0.1` で待ち受けたままにします。このコンピューター (`localhost`、ループバックアドレス、`0.0.0.0`) 以外のホストに `http` で接続する場合も、CPersona はリクエストを送信しますが、起動時に 1 回ログに警告を出力し、`check_health` は `embedding_backend_unencrypted` を報告します。`api` モードでは、エンドポイントに加えて `CPERSONA_VECTOR_SEARCH_MODE=remote` のサーバーも対象です。判定に使うのは URL だけです。そのため、このリポジトリの `compose.yaml` のように、同じコンピューター上のコンテナを名前で指定した場合も別のホストとして扱われます。この場合の報告には対応不要です。
- **環境変数 (`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`) またはシステムで設定されたプロキシ**は、別のコンピューター上のサーバーへの接続に使用されます。`http` の場合、プロキシはリクエストの内容を読み取れます。このコンピューター上のサーバーには、常に直接接続します。
- **信頼できるネットワーク内でリバースプロキシを使用しない場合**は、`EMBEDDING_HTTP_HOST=0.0.0.0` を設定すると、CEmbedding が自身のコンピューターの外からの接続も受け付けます。

`GET /api/v1/state` の `vectors.remote` は、埋め込みの計算が別のコンピューター上で行われるかどうかを示します。利用者自身が実行するサーバーについては、どのコンピューター上にあっても、CPersona は起動、停止、更新を行いません。

## 使用するモデル { #which-model }

推奨モデルは bge-m3 です。MIT ライセンスで多言語に対応しています。2.6.16 までは、これらのページで jina-v5-nano を推奨していましたが、そのライセンス ([CC BY-NC 4.0](https://huggingface.co/jinaai/jina-embeddings-v5-text-nano-retrieval)) は商用利用を許可していません。この変更はライセンスに関するものであり、両者の精度差を主張するものではありません。

小規模なマシンでは、all-MiniLM-L6-v2 (`--model miniml`、`EMBEDDING_PROVIDER=onnx_miniml`; Apache 2.0、384 次元) のほうがはるかに小型ですが、英語専用のモデルです。

CPersona はストアごとに接続先のモデルに対して recall のしきい値を較正し、保存済みベクトルの次元数が変化したときは起動時に再較正します。契約を満たすほかのサーバーであれば、いずれでも動作します。測定結果が公開されているモデルは [`benchmarks/`](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/README.md) に一覧があります。

## jina-v5-nano からのストア移行 { #moving-from-jina }

jina-v5-nano のベクトル (768 次元) と bge-m3 のベクトル (1024 次元) は比較できません。自動的に切り替わることはありません。ストアは URL に指定されたサーバーを使い続けます。ストアを移行する手順は次のとおりです:

1. 上記の手順で bge-m3 サーバーを起動し、`CPERSONA_EMBEDDING_URL` にその URL を指定して、CPersona を再起動します。
2. `check_health(fix=true)` を実行します。`embedding_dimension_mismatch` が報告され、768 次元のベクトルを消去したうえで、1 回の実行につき 1 テーブルあたり最大 `CPERSONA_REEMBED_ROW_CAP` (5,000) 行まで bge-m3 で再埋め込みされます。検出結果の `remaining` はまだベクトルのない行数を示します。稼働中のサーバーは、1 回あたりの処理に上限を設けて少しずつ、残りの行のベクトルをバックグラウンドで補完します。checkup コマンドから実行する場合やタスクキューが無効の場合は、`remaining` が 0 になるまで再度実行してください。
3. `calibrate_threshold` を実行します。

行が再埋め込みされるまで、recall はキーワード検索のみでその行に到達します。
