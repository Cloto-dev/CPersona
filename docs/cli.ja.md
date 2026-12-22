<!-- i18n-source: docs/cli.md@blob:51511740fcc65c8dd0314debadd884372faf3c33 -->

# コマンドライン { #command-line }

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

`cpersona` コマンドはサーバーを実行し、そのサブコマンドはターミナルからストアを操作します。`python -m cpersona` でも同じコマンドを実行します。各行から、そのコマンドの詳細を説明するページへリンクしています。

| コマンド | 動作 |
| --- | --- |
| `cpersona` | サーバーを起動します。既定のトランスポートである stdio では、クライアントのメッセージをストアの[ローカルサービス](local-service.md)へ中継し、起動中のものがなければそのサービスを起動します。ストアがパスで指定されていない場合、そのクライアントには専用のサービスが用意されます。このサービスはクライアントが終了すると停止します。コンテナの最初のプロセスである `cpersona` は、終了する前にストアのサービスを停止します。[HTTP トランスポート](http.md)では HTTP で応答します。 |
| `cpersona service list` | このマシンに記録されているローカルサービスの一覧を、トークンを含めずに表示します。また、停止状態が維持されているストアも表示します。 |
| `cpersona service stop [STORE or KEY]` | 記録されているすべてのローカルサービス、または `STORE` もしくは `KEY` に対応するローカルサービスに停止を要求します。クライアントからの次のリクエストで再び起動します。また、サービスはアイドル状態が続くと自ら停止します。 |
| `cpersona service hold [STORE or KEY]` | `STORE` のサービス (指定がない場合は実行中のすべてのサービス) を停止し、[停止状態を維持します](local-service.md#listing-and-stopping-services)。`cpersona service start` を実行するまで、そのクライアントにはエラーが返されます。 |
| `cpersona service start [STORE or KEY]` | `STORE` のサービス (指定がない場合は停止状態が維持されているすべてのストア) を、クライアントが使用する設定で起動し、停止状態の維持を解除します。 |
| `cpersona dashboard` | ストアの読み取り専用の[ダッシュボード](dashboard.md)をブラウザで開きます。 |
| `cpersona import ROOT --profile NAME` | 別のツールがフォルダに保持している記憶を読み取り、[インポート](importing.md#bringing-in-memories-another-tool-keeps-as-files)で取り込まれる内容を報告します。`--write` を指定すると、`--agent` で指定したエージェントの記憶としてそれらをストアに書き込みます。`--remote` を指定すると、代わりに `CPERSONA_REMOTE_URL` で指定したサーバーに書き込みます。 |
| `python -m cpersona.vector_index build` / `status` | [連続ベクトル索引](index-files.md#the-contiguous-vector-index)、および記憶については粗探索の索引を構築するか、その状態を報告します。 |
| `python -m cpersona.block_index build` / `status` | [Block の索引ファイル](index-files.md#the-block-index-file)を構築するか、その状態を報告します。 |
