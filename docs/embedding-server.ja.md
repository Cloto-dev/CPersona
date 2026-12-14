<!-- i18n-source: docs/embedding-server.md@blob:7d26af63a7b0e7457a8c5aac61c19ebd29676d9d -->

# 埋め込みサーバー

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

CPersona のベクトル検索は各記録と各クエリのテキストを HTTP で埋め込みサーバーに
送り、返されたベクトルを比較します。このページはそのサーバーのリファレンスです。
満たすべき契約、リファレンス実装の起動と監視の方法、どのモデルを使うか、
ストアを別のモデルに移す方法を説明します。セットアップの手順は
[はじめにのステップ 2](getting-started.md#2-set-up-an-embedding-server-recommended)
にあります。

## 契約 { #the-contract }

CPersona は埋め込みサーバーを選びません。`CPERSONA_EMBEDDING_URL` を、次を実装する
任意の HTTP エンドポイントに向けてください。

```
POST /embed
リクエスト: { "texts": ["string", ...] }        # 空でない配列
レスポンス: { "embeddings": [[float, ...], ...], "dimensions": <int> }
```

CPersona が読むのは **`embeddings`** だけです。`dimensions` はリファレンス
サーバーの応答に含まれますが、クライアントは無視します。返さないバックエンドでも
動きます。CPersona が 1 リクエストで送るのは最大 **64 件** (記録の文の区切りを作る時。
それ以外は 32 件) で、リファレンス実装が受け付ける上限は 100 件です。この範囲のバッチ上限は考慮する必要がありません。

見落としやすく、いずれも**気づかないうちにランキングを劣化させる**要件が 3 つあります。

- **埋め込みは L2 正規化されていなければなりません**。CPersona は類似度をそのままの
  内積で計算するため、正規化されていないベクトルを返すバックエンドは、ベクトルの
  大きさでランキングを歪めます。サポート対象のバックエンド (クライアントの `api`
  モードと全 CEmbedding プロバイダ) はすべて正規化済みです。
- **契約はロールを持ちません**。クエリと文書は同じ呼び出しを通り、指示
  プレフィックスは付きません。プレフィックス前提のモデル (e5 系、prompted bge) は
  この契約の下では性能が出ません。対称型または retrieval 統合型のモデル
  (jina-v5-nano、bge-m3、MiniLM) が、この契約に合うと想定しているモデルです。
- **同じ URL の裏でモデルを差し替えるとコーパスが無効になります**。`/embed` の
  契約は、モデルが同じかどうかの情報を含みません。`GET /capabilities` にも答えるバックエンド
  (CEmbedding 0.9.0 以降) はフィンガープリントでモデルを示し、2.6.3 からは保存するベクトルに
  そのフィンガープリントのラベルが付くので、別のモデルが書いたベクトルを `check_health` が
  数えます (`embedding_model_mismatch`)。その報告が無いバックエンド (古いバージョンや別の
  実装) では、CPersona が差し替えを検出できるのは埋め込みの*次元*が変わったときだけで、
  同じ次元の別モデルへの差し替えは検出できません。2.6.3 より前に保存したベクトルには
  ラベルが無く、数えられません。

  検出できても修復はされません。`check_health(fix=true)` が再埋め込みするのは
  blob が NULL の行で、次元チェックは*長さ*の違う blob だけを NULL 化します。
  同一次元での差し替え後は全 blob が期待どおりの大きさなので、何も NULL 化されず、
  何も再埋め込みされません。既に blob を持つ行を強制的に再埋め込みするツールは
  ありません。コーパスを再構築するまでの間は、`CPERSONA_EMBEDDING_MODEL_MODE=reject`
  で古いベクトルを問いと比べないようにできます。そのとき該当する行はキーワードでだけ
  見つかります。

  復旧手段はコーパスの再構築です。`delete_agent_data` の後、
  [再構築パターン](importing.md#corpus-indexing-and-sync-patterns) のとおりに再
  `store` し、最後に `calibrate_threshold` を実行してください。

## リファレンス実装 { #the-reference-server }

[CEmbedding](https://github.com/Cloto-dev/CEmbedding) (MIT) は bge-m3 を
オンデバイス (CPU) で動かし、このとおりのエンドポイントを公開します。

```bash
# モデルを ./data/models にダウンロード
uvx --from "cembedding[onnx]" cembedding-download-model --model bge-m3

# サーバーを起動 (カレントディレクトリの ./data/models を読みます)
EMBEDDING_PROVIDER=onnx_bge_m3 uvx --from "cembedding[onnx]" cembedding
```

`pip install "cembedding[onnx]"` で PATH に入れて
`cembedding-download-model --model bge-m3` →
`EMBEDDING_PROVIDER=onnx_bge_m3 cembedding` としても同じです。
ソースチェックアウトからなら、同じ 2 手順は
`python -m cembedding.download_model --model bge-m3` と
`EMBEDDING_PROVIDER=onnx_bge_m3 python -m cembedding` です。プロバイダは毎回指定してください。
指定せずに起動したサーバーは、いまダウンロードしたものとは別のモデルを返します。

`onnx_bge_m3` は bge-m3 の int8 の ONNX 変換
([Xenova/bge-m3](https://huggingface.co/Xenova/bge-m3)、約 550 MB、1024 次元) を
読み込みます。Apple Silicon では `mlx_bge_m3` と `auto_bge_m3` が bge-m3 を MLX の
fp16 で動かし、こちらのほうが速く動きます。ただしベクトルは ONNX のものと違うので、
1 つのストアではどちらか一方だけを使ってください。

いずれの場合も
`HTTP embedding endpoint started on http://127.0.0.1:8401/embed`
と表示されるはずです。CPersona を接続する前に確認してください。

```bash
curl -s http://127.0.0.1:8401/embed \
  -H 'content-type: application/json' \
  -d '{"texts":["hello world"]}' | head -c 200
```

CPersona が必要とするのは URL だけです。ただし、**参照サーバーをどう監視下で動かすか
は重要**で、そのまま起動するやり方では動きません。

これは単なる HTTP プロセスではなく MCP サーバーです。既定のトランスポートでは
フォアグラウンドで stdio の MCP セッションを動かし、REST `/embed` エンドポイントはバックグラウンド
タスクとして提供します。つまり、**プロセスがいつまで動くかは stdin で決まります**。EOF で
セッションが終わり、`finally` 節が HTTP タスクを cancel します。

サービスマネージャは stdin を `/dev/null` にしてプロセスを起動します。その形で
立ち上げると、サーバーはポートを bind し `HTTP embedding endpoint started` を
ログに出したうえで、**同じ秒のうちに終了コード 0 で終了します**。監視する側は正常終了と
判断し、CPersona は応答のない URL を参照したままになります。

stdin を開いたままにしてください。サービスマネージャの下では、パイプを開いたままにするものを
間に挟みます (`ExecStart=/bin/sh -c 'sleep infinity | cembedding'`)。ターミナルでは端末が
既にその役割を果たしています。

`EMBEDDING_TRANSPORT=streamable-http` は stdin を読まないので、監視下でもそのまま
動きます。ただし REST `/embed` の**代わりに** MCP エンドポイントを提供するため、
`/embed` に POST する CPersona の `http` モードでは選択肢になりません。

## どのモデルを使うか { #which-model }

推奨するモデルは bge-m3 です。MIT ライセンスで、多言語に対応しています。2.6.16 までの
このページは jina-v5-nano を推奨していましたが、そのライセンス
([CC BY-NC 4.0](https://huggingface.co/jinaai/jina-embeddings-v5-text-nano-retrieval))
は商用での利用を認めていません。推奨を替えた理由はライセンスで、2 つのモデルの精度の差は
主張しません。

リソースの限られたマシンでは、all-MiniLM-L6-v2 (`--model miniml`、`EMBEDDING_PROVIDER=onnx_miniml`。
Apache 2.0、384 次元) のほうが大幅に軽量です。ただし英語専用のモデルです。

CPersona は想起のしきい値をストアごとに、接続したモデルに合わせて較正します。保存済みの
ベクトルの次元が変わったときは、起動時に較正し直します。契約を満たす他のサーバーでも
動きます。実測値が公開されているモデルは
[`benchmarks/`](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/README.md)
にあります。

## jina-v5-nano のストアを移す { #moving-from-jina }

jina-v5-nano のベクトル (768 次元) は、bge-m3 のベクトル (1024 次元) と比べられません。
自動では切り替わりません。ストアは、URL が指すサーバーを使い続けます。移す手順は次のとおりです。

1. 上の手順で bge-m3 のサーバーを起動し、`CPERSONA_EMBEDDING_URL` をそこに向けて
   CPersona を再起動します。
2. `check_health(fix=true)` を実行します。`embedding_dimension_mismatch` を報告し、
   768 次元のベクトルを削除して、その行を bge-m3 で埋め込み直します。1 回の実行で
   埋め込み直すのは、テーブルごとに `CPERSONA_REEMBED_ROW_CAP` (5,000) 行までです。
   埋め込みのない行が無くなるまで、繰り返し実行してください。
3. `calibrate_threshold` を実行します。

埋め込み直すまでの行は、キーワード検索でだけ想起されます。
