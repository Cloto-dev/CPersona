<!-- i18n-source: docs/SUPERAUDITOR_STANDARD.md@blob:39649f71b8cbf61bb86e8290c83c045b186cb937 -->

# SuperAuditor 標準 { #superauditor-standard }

> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

SuperAuditor 標準は、サーバーが自身の保存状態で検出した問題を、すべての応答に添付するのではなく、要求に応じて正確な件数とともに報告する方法を定義しています。現在は独自のリポジトリ **[Cloto-dev/superauditor](https://github.com/Cloto-dev/superauditor)** を持ち、正式な本文 ([STANDARD.md](https://github.com/Cloto-dev/superauditor/blob/main/STANDARD.md)、v1.1)、応答スキーマ、準拠フィクスチャ、コピー用のリファレンス実装、および稼働中のサーバーを外部からテストするチェッカーを収録しています。バージョン 1 は最初にこのページで公開されました。

## CPersona での実装 { #how-cpersona-implements-it }

CPersona の `get_session_findings` ([ツール一覧](tools.md)) は v1.1 に準拠しており、その旨を `_meta.superauditor` に示します。検出結果は `check_health` が算出するものであり、単一の検出器を通じて返されます。

| 要件 | CPersona での対応 |
| --- | --- |
| 種別と重大度 | すべてのヘルスチェックは、固定の重大度を持つ 1 つの種別です。固定のルールに従ってエスカレーションするチェックは、各段階を独自の種別として返します: `null_embedding_expected` (info)、`null_embedding` (warn)、`null_embedding_pipeline_down` (critical)。 |
| 実行されなかったチェック | そのチェックの検出結果の代わりに、チェック名を示す `check_crashed` の検出結果 (warn) として返されます。ほかのチェックもそのまま返されます。 |
| 予約キー | チェック固有の `kind` フィールドは `object_kind` に、チェック固有の段階的な `severity` は `health_severity` に移されます。チェック自身がどちらかの名前を出力することがあれば、一方のフィールドがもう一方を暗黙に置き換えるのではなく、呼び出しが拒否されます。 |
| 分離 | データベース全体: 検出結果はエージェントやプロジェクトで絞り込まれないため、このツールにはすべてのエージェントへの読み取りアクセスが必要です。 |
| ブロードキャスト | なし。CPersona はほかの応答に検出結果を添付したことがないため、移行要件 (C9) は適用されません。 |

`conformance/superauditor/v1/` のフィクスチャは、標準の `conformance/v1/` のコピーです。

稼働中の CPersona を外部から確認するには:

```bash
uvx --from git+https://github.com/Cloto-dev/superauditor superauditor-check -- cpersona
```
