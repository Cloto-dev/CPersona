<!-- i18n-source: docs/index.md@blob:cc2593f41472a0c17a892d1dbc93c0a5f96bb9ca -->

# CPersona ドキュメント { #cpersona-documentation }

CPersona は [MCP](https://modelcontextprotocol.io/) サーバーです。Claude Code、Codex、またはほかの任意の MCP クライアントに、**セッションをまたいで保持される記憶**を提供します。

> **対象: CPersona {{ version_line }}**。このサイトが正式なドキュメントです。
> README または同梱のスキルがこのサイトのページと食い違う場合、このサイトが優先され、その食い違いは[報告](https://github.com/Cloto-dev/cpersona/issues/new?template=bug_report.yml)に値するバグです。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

## ページ案内 { #where-to-go }

<div class="grid cards" markdown>

-   :material-rocket-launch:{ .lg .middle } **はじめに**

    ---

    インストール、MCP クライアントへの登録、接続の確認を行います。[埋め込みサーバー](embedding-server.md)には独立したページがあります。

    [:octicons-arrow-right-24: はじめに](getting-started.md)

-   :material-server-network:{ .lg .middle } **複数クライアントでの実行**

    ---

    1 台のマシン上のストアを利用するすべてのクライアントが共有するローカルサービスと、ほかのマシン上のクライアント向けの HTTP トランスポートです。

    [:octicons-arrow-right-24: ローカルサービス](local-service.md) ·
    [HTTP 経由での利用](http.md)

-   :material-sitemap:{ .lg .middle } **アーキテクチャ**

    ---

    記憶の保存場所、3 つの検索器による検索の仕組み、融合 → ゲート → 反転のパイプラインの処理内容を図解付きで説明します。[記憶からの回答](reconstruct.md)では `reconstruct` を説明します。

    [:octicons-arrow-right-24: アーキテクチャ](architecture.md)

-   :material-scale-balance:{ .lg .middle } **主張の確認**

    ---

    各主張の根拠、ベンチマーク数値を自身で再計算する手順、およびそれらの数値が示さないことを説明します。

    [:octicons-arrow-right-24: 主張の確認](claims.md)

-   :material-toolbox:{ .lg .middle } **ツール一覧**

    ---

    すべてのツールを目的別にまとめています。名前から想定されるとおりには動作しないツールには、それを説明する契約へのリンクがあります。[コマンドライン](cli.md)では、ターミナルで実行するコマンドを一覧にしています。

    [:octicons-arrow-right-24: ツール一覧](tools.md)

-   :material-handshake:{ .lg .middle } **挙動契約**

    ---

    依存できる挙動です。いずれかの変更はバグとして扱われます。

    [:octicons-arrow-right-24: 挙動契約](behavior-contracts.md)

-   :material-cog:{ .lg .middle } **設定リファレンス**

    ---

    すべての環境変数とその既定値です。

    [:octicons-arrow-right-24: 設定リファレンス](configuration.md)

-   :material-lifebuoy:{ .lg .middle } **運用 Runbook**

    ---

    バックアップ、縮退の検知、recall の調整順序、日本語コーパス、メンテナンス周期を扱います。[ダッシュボード](dashboard.md)、[索引ファイル](index-files.md)、[ほかのツールの記憶のインポート](importing.md)、[Muse で CPersona を使う方法](muse.md)には独立したページがあります。

    [:octicons-arrow-right-24: 運用 Runbook](operations.md)

-   :material-database-arrow-up:{ .lg .middle } **アップグレード**

    ---

    2.5.x のストアを一度に 2.6.0 へ移行する手順です。バックアップ、初回起動時に移行される内容、その後に構築するもの、元に戻す方法を説明します。[2.7 への移行](upgrading-to-2.7.md)では 2.7 のプレリリースを扱います。

    [:octicons-arrow-right-24: 2.6 への移行](upgrading-to-2.6.md)

-   :material-help-circle:{ .lg .middle } **FAQ**

    ---

    運用者から最もよく寄せられる質問への簡潔な回答です。各回答から詳細を記載したページへリンクしています。[トラブルシューティング](troubleshooting.md)は、代わりに症状を起点としています。

    [:octicons-arrow-right-24: FAQ](faq.md)

-   :material-shield-check:{ .lg .middle } **品質保証**

    ---

    リリースをゲートする仕組みです。監査ラウンド、バグ台帳、構造的な CI ゲート、ミューテーション証明を説明します。

    [:octicons-arrow-right-24: 品質保証](quality-assurance.md)

-   :material-flask-outline:{ .lg .middle } **設計と研究**

    ---

    各挙動が決定された経緯、ロードマップ、ほかのプロジェクトが採用できる標準、およびその根拠となる測定結果です。CPersona の利用には不要です。

    [:octicons-arrow-right-24: 設計と研究](design/index.md)

</div>

## 仕組み { #how-it-works }

記憶は 1 つのローカル SQLite ファイルに保持されます。recall はこれらを 3 つの方法 (ベクトル、FTS5、キーワード) で検索し、結果を順位または相対スコアで融合します。

このサーバーは **LLM 依存ゼロ**であり、生成モデルを呼び出すことは決してありません。ただし、これは無料であることや、どこでも同じように動作することを意味するわけではありません。

- **常に無料とは限りません。** `EMBEDDING_MODE=api` では、既定で OpenAI となっているエンドポイントに対して、すべての埋め込みリクエストごとに課金が発生します。自身で稼働させる埋め込みサーバーに向けた `http` モードでは課金は発生しません。
- **どの環境でも同一にはなりません。** 品質ゲートが較正された後の recall は決定論的です。較正ではコーパスをランダムにサンプリングするため、同じデータを保持する 2 つのインストール環境でも、異なるゲートに定まることがあります。

## 3 つの記憶タイプ { #the-three-memory-types }

- **宣言的** — 個々の事実、決定事項、ルール (`store` / `recall`)。
- **エピソード** — セッションの要約 (`archive_episode`)。オプトインの[エピソード境界ペナルティ](behavior-contracts.md#3-episode-boundary-penalty)を駆動する要素でもあります。
- **プロファイル** — 蓄積されたユーザー / プロジェクトの属性 (`update_profile`)。把握しておくべき[スコアに関する注意点](behavior-contracts.md#7-profile-rows-carry-no-score)があります。

## このサイトを読む AI エージェント向け { #for-ai-agents-reading-this-site }

これらのページの機械可読な索引は [`llms.txt`](llms.txt) で公開されています。同梱の [`cpersona-memory` スキル](https://github.com/Cloto-dev/cpersona/tree/master/plugin/skills/cpersona-memory)は、日々の store / recall / archive ワークフローをエージェントに教え、[`cpersona-setup` スキル](https://github.com/Cloto-dev/cpersona/tree/master/plugin/skills/cpersona-setup)は CPersona の接続、修復、記憶の取り込みを行います。どちらも正式な詳細についてはこのサイトへリンクしています。

## :material-gift-outline: 支援について { #sponsorship }

CPersona は MIT ライセンスで提供されており、今後も変わりません。役に立ち、開発の継続を望まれる場合、[支援について](sponsorship.md)のページに、スポンサーになることで得られるものと得られないものが説明されています。費用をかけずに協力する方法も記載されています。
