<!-- i18n-source: docs/cli.md@blob:7f7dc990321f8472ff958dd87357edb31d1c36ba -->

# コマンドライン { #command-line }

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

`cpersona` コマンドはサーバーを実行し、そのサブコマンドはターミナルからストアを操作します。`python -m cpersona` は同じコマンドを実行します。各行は、そのコマンドの詳細を説明するページへリンクしています。

| コマンド | 動作 |
| --- | --- |
| `cpersona` | サーバーを起動します。既定のトランスポートである stdio では、クライアントのメッセージをストアの[ローカルサービス](local-service.md)へ中継し、実行中のものがない場合はそのサービスを起動します。`CPERSONA_LOCAL_SERVICE=off` の場合は、代わりにこのプロセスからクライアントに応答します。HTTP トランスポート ([HTTP 経由での利用](http.md)) では HTTP で応答します。 |
| `cpersona service list` | このマシンに記録されているローカルサービスを、トークンを除いて一覧表示します。 |
| `cpersona service stop [KEY]` | 記録されているすべてのローカルサービス、または `KEY` を持つサービスに停止を要求します。また、サービスはアイドル状態が続くと自動的に停止します。 |
| `cpersona dashboard` | ストアの読み取り専用の[ダッシュボード](dashboard.md)をブラウザで開きます。 |
| `cpersona import ROOT --profile NAME` | ほかのツールがフォルダに保持している記憶を読み込み、[ほかのツールがファイルで持つ記憶を取り込む](importing.md#bringing-in-memories-another-tool-keeps-as-files)際に何が取り込まれるかを報告します。`--write` を指定すると、`--agent` で指定したエージェントの記憶としてストアに書き込みます。 |
| `python -m cpersona.vector_index build` / `status` | [連続ベクトル索引](index-files.md#the-contiguous-vector-index)と、記憶については粗探索の索引を構築または報告します。 |
| `python -m cpersona.block_index build` / `status` | [Block の索引ファイル](index-files.md#the-block-index-file)を構築または報告します。 |
