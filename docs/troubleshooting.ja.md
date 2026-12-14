<!-- i18n-source: docs/troubleshooting.md@blob:4ae96826e3f28fb2c6e69516548f4677c24b9610 -->

# トラブルシューティング { #troubleshooting }

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

各項目は、発生する現象から始まり、原因と対処方法を示したうえで、詳細を記載したページへリンクします。

## 初回起動が `no such tokenizer: trigram` で停止する { #the-first-start-stops-with-no-such-tokenizer-trigram }

全文検索索引は SQLite 3.34 で追加された FTS5 trigram トークナイザーを使用しますが、CPersona を実行している Python がそれより古い SQLite でビルドされています。SQLite が 3.34 以降の Python で CPersona を実行する (`python3 -c "import sqlite3; print(sqlite3.sqlite_version)"` でバージョンが出力されます) か、`CPERSONA_FTS_ENABLED=false` を設定してその索引なしで起動してください。その場合、記憶に対するキーワード検索は `LIKE` スキャンにフォールバックし、エピソードに対するキーワード検索は行われません。
→ [はじめに: 前提条件](getting-started.md#prerequisites)

## recall の応答に `advisory` が含まれる { #a-recall-response-carries-an-advisory }

クエリを埋め込みに変換できなかったため、ベクトル検索なしで recall が実行されました。`advisory.reason` に理由、`advisory.runbook` に試すべき対処が記載されています。一般的な原因は、埋め込みサーバーが起動していないか `CPERSONA_EMBEDDING_URL` に到達できないこと、および `CPERSONA_EMBEDDING_MODE` が `none` のままになっていることです。
→ [運用 Runbook: 埋め込みサーバー停止の検知](operations.md#detecting-a-dead-embedding-server)

## エージェントが `recall` などのツールが存在しないと報告する { #the-agent-says-a-tool-such-as-recall-does-not-exist }

2.7 で作成されたストアでは、クライアントに 9 つのツールが表示され、それ以外のすべてのツールは 3 つのゲートウェイのいずれかの操作になります (`recall` は `read_ops(op="recall", args={...})` です)。該当するゲートウェイ経由で呼び出すか、`CPERSONA_TOOL_SURFACE=full` を設定してすべてのツールを個別の名前で一覧表示してください。
→ [ツール一覧: クライアントから見えるもの](tools.md#what-a-client-sees)

## HTTP トランスポートが `CPERSONA_AUTH_TOKEN` なしで起動を拒否する { #the-http-transport-refuses-to-start-without-cpersona_auth_token }

HTTP 経由では、削除やファイルエクスポートを含むすべてのツールが、ポートに到達できる誰からの要求にも応答することになり、ループバックアドレスではこれを防げません。トンネル、リバースプロキシ、公開されたコンテナポートはいずれもループバックアドレスへ転送します。そのため、サーバーは認証情報なしでは起動しません。`CPERSONA_AUTH_TOKEN` を設定するか、`CPERSONA_ACL_FILE` に grant テーブルを指定して実行してください。ローカル開発用途に限り、`CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` を設定すると認証なしで起動します。この動作を有効にするのは `true` という文字列のみです。
→ [HTTP 経由での利用: 認証](http.md#authentication)

## サービスが "is running with other settings" のためクライアントが拒否される { #a-client-is-refused-because-the-service-is-running-with-other-settings }

2.7 以降、1 つのストアを使うクライアントは 1 つのローカルサービスを共有し、そのサービスは最初に起動したクライアントの設定で動作します。設定が異なるクライアントは拒否され、エラーには異なる設定の名前が表示されます。ここでの設定とは、1 つの接続に関する少数の変数を除く `CPERSONA_*` および `EMBEDDING_*` 変数です。そのストアを使用しているほかのクライアントと同じ設定をクライアントに与えるか、それらのクライアントを閉じてアイドル状態になり次第サービスが停止するのを待ってください。`cpersona service stop` を実行すると即座に停止します。
→ [ローカルサービス: 1 つのストアのクライアントは設定を共有する](local-service.md#clients-of-one-store-share-its-settings)

## `store` が `skipped` を返す { #store-answers-skipped }

異常ではありません。記憶が書き込まれなかったのは、すでに存在していたため (同じ `id`、または同じソースの同じ内容であり、`reason` にその旨が示されます)、あるいは書き込みが一時停止されているため (応答に `persisted: false` が付与されます) です。重複は更新されずスキップされます。保存済みの記憶を変更するには `update_memory` を使用します。
→ [挙動契約: 5. 重複排除の意味論: upsert ではなく skip](behavior-contracts.md#5-dedup-semantics-skip-not-upsert)

## 呼び出しが `permission_denied` を返す { #a-call-answers-permission_denied }

サーバーが grant テーブル (`CPERSONA_ACL_FILE`) 付きで実行されており、クライアントがそのエージェントに対する grant を持っていないか、書き込みを行う呼び出しに対して `read` grant しか持っていません。grant テーブルに grant を追加してください。
→ [HTTP 経由での利用: クライアントごとにトークンを分ける](http.md#one-token-per-client)

## recall が `limit` より少ない件数を返す { #recall-returns-fewer-rows-than-limit }

`limit` は上限であり、目標件数ではありません。品質ゲートがエージェントのしきい値を下回るスコアの候補を除外するため、一致の弱いクエリでは、一致の弱い結果を返すのではなく、少ない件数を返します。
→ [FAQ: recall の結果が少なすぎます。効果がある設定はどれですか？](faq.md#recall-returns-too-few-results-which-knob-actually-widens-the-gate)

## 古い記憶がキーワードでは見つかるが意味では見つからない { #old-memories-are-found-by-keyword-but-not-by-meaning }

ベクトル検索が順位付けするのは、新しい方から `CPERSONA_MAX_MEMORIES` 件 (既定は 10,000 件) のレコードのみです。それより古いレコードもストアに残り、キーワード検索では引き続き見つかります。意味でも検索できるようにするには、`CPERSONA_VECTOR_REACH` を走査窓より大きく設定するか、窓の外の席を有効にしてください。
→ [FAQ: コーパスが `CPERSONA_MAX_MEMORIES` を超えたらどうなりますか？](faq.md#what-happens-when-the-corpus-grows-past-cpersona_max_memories)

## ダッシュボードが意図と異なるストアを開く { #the-dashboard-opens-a-different-store-than-expected }

`cpersona dashboard` は、`--db` で指定されたストアを開きます。指定がない場合は `CPERSONA_DB_PATH`、それもなければ CPersona サーバーが最後に開いたストアを開きます。`cpersona dashboard --list` を実行すると、サーバーが開いたストアの一覧が表示されます。目的のストアを `--db` で指定してください。
→ [ダッシュボード](dashboard.md)

## 索引ファイルの `status` が終了コード 2 で終了する { #an-index-files-status-exits-with-2 }

ファイルは存在しますが使用できません。読み込めないか、構築後に行われた変更を変更ログから読み取れなくなっています。`status` は理由とヒントを出力します。recall はこのファイルに依存しません。再び使用できるようになるまで、recall は SQLite を読み取り、速度は低下しますが同じ結果を返します。コマンドの `build` を実行してファイルを再作成してください。読み込めないファイルは最初に削除されます。
→ [索引ファイル](index-files.md)
