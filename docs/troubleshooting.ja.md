<!-- i18n-source: docs/troubleshooting.md@blob:df4daaf64e75be15fc6495891993e2fa0a92f324 -->

# トラブルシューティング { #troubleshooting }

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

各項目は確認される現象から始まり、原因と対処方法を示したうえで、詳細を記載したページへリンクしています。どこから確認すればよいかわからない場合は、[`cpersona doctor`](cli.md#looking-at-the-connections) を実行してください。このコマンドは、このコンピュータ上のどの AI アプリが CPersona に接続されているかと、各 AI アプリの設定エントリにどのような問題があるかを示します。トークンやアドレスは表示しません。

## 初回起動が `no such tokenizer: trigram` で停止する { #the-first-start-stops-with-no-such-tokenizer-trigram }

全文索引は SQLite 3.34 で追加された FTS5 の trigram トークナイザを使用していますが、CPersona を実行している Python がより古い SQLite でビルドされています。SQLite 3.34 以上を備えた Python 上で CPersona を実行するか (`python3 -c "import sqlite3; print(sqlite3.sqlite_version)"` でバージョンが出力されます)、`CPERSONA_FTS_ENABLED=false` を設定してその索引なしで起動してください。その場合、記憶に対するキーワード検索は `LIKE` スキャンにフォールバックし、エピソードに対するキーワード検索は行われません。
→ [はじめに: 前提条件](getting-started.md#prerequisites)

## recall の応答に `advisory` が含まれる { #a-recall-response-carries-an-advisory }

クエリを埋め込めなかったため、recall はベクトル検索なしで実行されました。`advisory.reason` に理由、`advisory.runbook` に試すべき対処が記載されています。主な原因は、埋め込みサーバーが動作していないか `CPERSONA_EMBEDDING_URL` で到達できないこと、またはモデルがインストール済みでもモデルを実行する `cembedding` パッケージが未インストールであることです。2.7.0b2 より後、`degraded: false` の `advisory` は障害の報告ではなく、埋め込みモデルを使用しておらず言葉で記憶を検索していることを伝える 1 回だけの通知です。
→ [運用 Runbook: 停止した埋め込みサーバーの検出](operations.md#detecting-a-dead-embedding-server)

## エージェントが `recall` などのツールが存在しないと報告する { #the-agent-says-a-tool-such-as-recall-does-not-exist }

2.7 で作成されたストアではクライアントに 9 つのツールが表示され、それ以外のすべてのツールは 3 つのゲートウェイのいずれかの操作になります。`recall` は `read_ops(op="recall", args={...})` です。該当するゲートウェイ経由で呼び出すか、`CPERSONA_TOOL_SURFACE=full` を設定してすべてのツールを個別の名前で一覧表示してください。
→ [ツール一覧: クライアントから見えるツール](tools.md#what-a-client-sees)

## `CPERSONA_AUTH_TOKEN` なしでは HTTP トランスポートの起動が拒否される { #the-http-transport-refuses-to-start-without-cpersona_auth_token }

HTTP 経由では、削除やファイルエクスポートを含むすべてのツールがポートに到達できる誰に対しても応答することになり、ループバックアドレスでもそれを防げません。トンネル、リバースプロキシ、公開されたコンテナポートはいずれもループバックアドレスへ転送されます。そのため、サーバーは認証情報なしでは起動しません。`CPERSONA_AUTH_TOKEN` を設定するか、`CPERSONA_ACL_FILE` で grant テーブルを指定して実行してください。ローカル開発に限り、`CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` を設定すると認証なしで起動します。これが有効になるのは `true` という文字列のみです。
→ [HTTP 経由での利用: 認証](http.md#authentication)

## サービスが "is running with other settings" であるためクライアントが拒否される { #a-client-is-refused-because-the-service-is-running-with-other-settings }

2.7 以降、1 つのストアのクライアントは 1 つのローカルサービスを共有し、そのサービスはそれを起動したクライアントの設定で稼働します。設定が異なるクライアントは拒否され、エラーには異なる設定の名前が示されます。ここでの設定とは、1 つの接続を表す少数の変数を除いた `CPERSONA_*` および `EMBEDDING_*` 変数です。そのストアを使用しているほかのクライアントと同じ設定をこのクライアントに適用するか、それらのクライアントを閉じてサービスがアイドル状態になり停止するのを待ってください。`cpersona service stop` を実行すると即座に停止します。

クライアントに `CPersona is stopped for <store>` と返される場合、そのクライアントは別の理由で拒否されています。ストアは `cpersona service hold` で停止されており、ストアのパスまたは `cpersona service list` が表示するキーを指定して `cpersona service start` を実行するまで、どのクライアントもストアを再び起動しません ([サービスの一覧表示と停止](local-service.md#listing-and-stopping-services))。ストアの停止中に開いた AI アプリでは、CPersona が起動に失敗したサーバーとして表示される場合があります。
ストアを起動したあと、アプリ内で CPersona を再接続するか、アプリを再起動してください。
→ [ローカルサービス: 1 つのストアのクライアントは設定を共有する](local-service.md#clients-of-one-store-share-its-settings)

## Windows で `.cpersona` フォルダーへのアクセスが拒否される { #on-windows-a-client-is-told-access-to-cpersona-is-denied }

Windows でクライアント (AI アプリ) に対する `.cpersona` フォルダーへのアクセスが拒否され、エラー文に "could not use its directory" と `[WinError 5]` が含まれる場合があります。2.7.0b1 以前のバージョンの CPersona を管理者として実行したことがある場合 (例: 管理者として開いたターミナル)、`%USERPROFILE%\.cpersona` が管理者専用フォルダーとして作成されます。管理者以外で動作する AI アプリはこのフォルダーを使用できません。管理者として開いたターミナルで、次のコマンドを実行してください。

```
icacls "C:\Users\<you>\.cpersona" /grant "<you>:(OI)(CI)F" /T
```

このコマンドを実行すると、利用者自身にフォルダーの権限が付与され、フォルダー内の記憶は変更されません。コマンドの実行後、AI アプリを再起動してください。2.7.0b2 以降のバージョンでは、エラー文にフォルダーとアカウントを記入済みの同じコマンドが含まれており、管理者として実行した場合も利用者が使用できるフォルダーが作成されます。

## `store` が `skipped` を返す { #store-answers-skipped }

異常は発生していません。記憶が書き込まれなかったのは、すでに存在していたため (同じ `id`、または同じソース配下の同じ内容) であり、`reason` にその旨が示されます。あるいは書き込みが一時停止中のためであり、その場合は応答に `persisted: false` が示されます。重複は更新されずスキップされます。保存済みの記憶を変更するには `update_memory` を使用します。
→ [挙動契約: 5. 重複排除のセマンティクス: upsert ではなくスキップ](behavior-contracts.md#5-dedup-semantics-skip-not-upsert)

## 呼び出しが `permission_denied` を返す { #a-call-answers-permission_denied }

サーバーが grant テーブル (`CPERSONA_ACL_FILE`) を用いて稼働しており、クライアントにそのエージェントに対する grant がないか、書き込みを行う呼び出しに対して `read` が設定されています。テーブルに grant を追加してください。
→ [HTTP 経由での利用: クライアントごとに 1 つのトークン](http.md#one-token-per-client)

## recall の返却行数が `limit` より少ない { #recall-returns-fewer-rows-than-limit }

`limit` は目標値ではなく上限です。品質ゲートはエージェントのしきい値を下回るスコアの候補を除外するため、弱いクエリではより弱い行を返すのではなく、より少ない行数を返します。
→ [FAQ: recall の返却件数が少なすぎます。ゲートを広げる設定はどれですか？](faq.md#recall-returns-too-few-results-which-knob-actually-widens-the-gate)

## 古い記憶がキーワードでは見つかるが意味では見つからない { #old-memories-are-found-by-keyword-but-not-by-meaning }

ベクトル検索が順位付けするのは、最新の `CPERSONA_MAX_MEMORIES` 件のレコードのみです (既定では 10,000)。それより古いレコードもストアに残り、キーワード検索では引き続き見つかります。それらを意味でも見つけられるようにするには、`CPERSONA_VECTOR_REACH` をウィンドウを超える値に引き上げるか、far seats を有効にしてください。
→ [FAQ: コーパスが `CPERSONA_MAX_MEMORIES` を超えて増えるとどうなりますか？](faq.md#what-happens-when-the-corpus-grows-past-cpersona_max_memories)

## ダッシュボードが想定と異なるストアを開く { #the-dashboard-opens-a-different-store-than-expected }

`cpersona dashboard` は、`--db` で指定されたストア、指定がなければ `CPERSONA_DB_PATH`、それもなければ CPersona サーバーが最後に開いたストアを開きます。`cpersona dashboard --list` はサーバーが開いたことのあるストアを一覧表示します。目的のストアを `--db` で指定してください。
→ [ダッシュボード](dashboard.md)

## 索引ファイルの `status` が終了コード 2 で終了する { #an-index-files-status-exits-with-2 }

ファイルは存在するものの使用できません。読み込めないか、構築後に行われた変更を変更ログから読み取れなくなっています。`status` は理由とヒントを出力します。recall はこのファイルに依存していません。再び使用可能になるまで、recall は SQLite を読み取り、速度は低下しますが同じ結果を返します。ファイルを書き直すにはコマンドの `build` を実行してください。読み込めないファイルは先に削除されます。
→ [索引ファイル](index-files.md)
