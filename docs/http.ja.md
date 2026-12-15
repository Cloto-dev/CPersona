<!-- i18n-source: docs/http.md@blob:69a539c090a20cf2500fa12d948d14c1073b5e60 -->

# HTTP 経由での利用 { #using-cpersona-over-http }

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

既定のトランスポートである stdio では、各クライアントが自身で `cpersona` を起動し、2.7 以降では、1 台のマシン上にあるストアのクライアントがその[ローカルサービス](local-service.md)を共有します。クライアントが別のマシンまたはコンテナ内で動作する場合は、HTTP 経由で提供します。1 台のサーバーがストアを保持し、すべてのクライアントがトークンを使用してネットワーク経由でアクセスします。

## サーバーの起動 { #start-the-server }

トークンを生成し、自分のみが読み取れるファイルに保存して、HTTP トランスポートでサーバーを起動します。

```sh
(umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > ~/.cpersona-token)
CPERSONA_TRANSPORT=streamable-http \
CPERSONA_AUTH_TOKEN="$(cat ~/.cpersona-token)" \
CPERSONA_DB_PATH=/srv/cpersona/cpersona.db \
CPERSONA_EMBEDDING_MODE=http \
CPERSONA_EMBEDDING_URL=http://127.0.0.1:8401/embed \
uvx cpersona
```

MCP エンドポイントは `http://127.0.0.1:8402/mcp` です。`CPERSONA_HTTP_HOST` と `CPERSONA_HTTP_PORT` でアドレスとポートを変更でき、トークンのないリクエストには 401 が返されます。[はじめに](getting-started.md#1-install-cpersona)にあるコンテナのレシピも同じトランスポートで動作します。

## 前段への TLS 配置 { #put-tls-in-front }

**サーバーは平文の HTTP を使用します**。サーバー自身には TLS がないため、すべてのリクエストに含まれるベアラートークン、およびリクエストと応答に含まれるすべての記憶がそのままネットワークを通過します。別のマシン上のクライアントが接続する前に、そのポートの前段に TLS 終端を行うリバースプロキシを配置し、クライアントの接続先にはプロキシの `https://` アドレスを指定してください。同梱の `compose.yaml` がポートを 127.0.0.1 にのみ公開しているのは、この理由によります。

## 認証 { #authentication }

**ループバックへのバインドはセキュリティ境界ではありません**。トンネル (cloudflared、ngrok)、リバースプロキシ、`kubectl port-forward`、および公開されたコンテナポートはいずれも `127.0.0.1` に転送するため、そこにバインドしても誰がそのポートに到達できるかを示すことにはなりません。到達できる相手には、`delete_agent_data` やファイルの読み書きを行う `export_memories` / `import_memories` を含むすべてのツールが公開されます。自分以外の誰かがプロセスに到達できる場合は常に `CPERSONA_AUTH_TOKEN` を設定してください。

v2.5.3 以降、サーバーはこれを強制します。`CPERSONA_TRANSPORT=streamable-http` が指定され `CPERSONA_AUTH_TOKEN` が未設定の場合、サーバーは起動を拒否します。

**2.5.2 以前からアップグレードし、トークンなしで HTTP トランスポートを実行している場合、起動しません**。`CPERSONA_AUTH_TOKEN` を設定するか、認証を行わないことを明示するために `CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` を設定してください (ローカル開発のみ)。以前のバージョンでは未認証のループバックバインドが許可されており、"bound to loopback only" とログに出力されていました。これは安全であるかのように読めましたが、実際には安全ではありませんでした。

**認証なしの場合、ローカルの名前に対してのみ応答します**。このモードでは、サーバーは `Host` ヘッダーに `localhost` またはループバックアドレス以外の名前を指定したリクエストを拒否し (421)、`Origin` がそれらのいずれでもなく、かつ CORS ポリシーが許可する claude.ai のオリジンでもないブラウザからのリクエストも拒否します (403)。そのため、Web ページが自身のホスト名を `127.0.0.1` に向けても、サーバーに到達できません (DNS リバインディング)。コンテナのサービス名など、それ以外の名前でサーバーを指定するクライアントには、`CPERSONA_AUTH_TOKEN` または ACL ファイルが必要です。

**認証ありの場合も、別サイトの Web ページからのリクエストは拒否されます**。`CPERSONA_AUTH_TOKEN` または ACL ファイルを使用している場合、`Host` ヘッダーは確認されないため、プロキシやトンネルの背後にあるデプロイでも公開名をそのまま維持できます。MCP トランスポートがすべての接続に対して要求しているとおり、`Origin` が CORS ポリシーが許可する claude.ai のオリジン、ループバックアドレス、およびリクエスト送信先ホストのいずれでもないリクエストは、有効なトークンがある場合でも 403 で拒否されます。ブラウザ以外のクライアントは `Origin` を送信しないため、影響を受けません。

## クライアントの接続 { #connect-clients }

各クライアントはトークンをベアラートークンとして送信します。サーバー自身のポートではなく、プロキシの `https://` アドレスを指定してください。

**Claude Code** はエントリにヘッダーを保存します。

```sh
claude mcp add --transport http -s user cpersona https://memory.example.com/mcp \
  --header "Authorization: Bearer $(cat ~/.cpersona-token)"
```

**Codex** は指定した環境変数からトークンを読み取るため、Codex を起動する環境に `MEMORY_SERVER_TOKEN` を設定します。

```sh
codex mcp add cpersona --url https://memory.example.com/mcp \
  --bearer-token-env-var MEMORY_SERVER_TOKEN
```

**stdio のみに対応するクライアント**は、サーバーコマンドとして stdio プロキシを実行します。プロキシは、`CPERSONA_AUTH_TOKEN` をベアラートークンとして各メッセージをサーバーに転送します。サーバーが自身を証明する https アドレスにのみ送信します。同じマシン上のサーバーで、コンテナまたは仮想マシンの外にある場合は、代わりに `cpersona` コマンドを使用してください。

```json
{
  "command": "uvx",
  "args": ["--from", "cpersona", "python", "-m", "cpersona.proxy_stdio"],
  "env": {
    "CPERSONA_REMOTE_URL": "https://memory.example.com/mcp",
    "CPERSONA_AUTH_TOKEN": "<the token>"
  }
}
```

プロキシの設定は[設定リファレンス](configuration.md#the-stdio-proxy)に一覧があります。`cpersona` コマンドはリモートサーバーには中継しません。stdio では、自身のマシン上にあるローカルサービスに中継します。

## クライアントごとに 1 つのトークン { #one-token-per-client }

`CPERSONA_ACL_FILE` を設定すると、同じ要件を別の方法で満たすことができます。この場合、すべてのリクエストが名前付きクライアントに解決される必要があるため、単一トークンの確認は適用されません。

このモードでは、`CPERSONA_AUTH_TOKEN` は起動時の警告とともに**無視**されます。認証情報は ACL ファイルからのみ取得され、以前のトークンを引き続き使用するクライアントはそこに明示的に記載する必要があります。grant モデル、ファイル形式、およびツールごとの分類については、[クライアント別の権限 (ACL)](ACL_DESIGN.md) を参照してください。

## OAuth サインイン { #oauth-sign-in }

**ディスカバリは有効にするまで無効です**。OAuth に対応するクライアントは RFC 9728 メタデータを探します。見つからない場合、人にクライアント ID の入力を求める処理に進みます。これは、ディスカバリ対象が何も与えられていないクライアントの正しい動作であり、認証情報の破損と誤認されやすい動作です。

`CPERSONA_OAUTH_RESOURCE` **および** `CPERSONA_OAUTH_AUTHORIZATION_SERVERS` の 1 つ以上のエントリを設定すると、メタデータが公開され、401 応答に `resource_metadata` と `scope` が付与されます。いずれかが未設定の場合、応答はこの機能を持たないビルドとバイト単位で同一になるため、有効化はアップグレードの副作用ではなく意図的な操作となります。

**同じ 2 つの設定によりトークンが受け入れられますが、これには `CPERSONA_ACL_FILE` が必要です**。一覧に記載された発行者によって署名され、設定されたリソースと完全に一致する対象向けに発行されたトークンは、クライアント識別子 `oauth:<issuer>:<client_id>` に解決されます。grant はこの識別子に対して記述します。それ以外のどのリソース向けのトークンも拒否されます。これは MCP SDK がリソースサーバー側に委ねている検証です。

検証には ACL モードが必要です。背後に grant テーブルのない検証済み ID は、すべてのツールに到達できることになってしまうためです。ACL ファイルがない場合、サーバーは検証が無効のままであることをログに出力し、ディスカバリの提供を継続します。そのため、クライアントは引き続き発行者を検出しますが、その後拒否されます。

grant はクライアント単位です。誰かがその行を追加するまで、新しく接続したクライアントは認証に成功したうえで、すべてのスコープ付きツールから拒否され、`detail` には grant テーブルにそのエントリがないことが示されます。
