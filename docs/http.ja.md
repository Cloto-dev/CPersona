<!-- i18n-source: docs/http.md@blob:35c731c3debf0fbc10285dd5ef2fdcbe1ee229f0 -->

# HTTP 経由での利用

> **対象: CPersona {{ version_line }}**。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

デフォルトのトランスポートである stdio では、各クライアントが `cpersona` を
自身で起動します。2.7 以降では、1 台のマシン上で同じストアを使うクライアントが
その[ローカルサービス](local-service.md)を共有します。クライアントが別のマシンや
コンテナで動く場合は、HTTP 経由で提供してください。1 台のサーバーがストアを
保持し、すべてのクライアントがトークンを使ってネットワーク経由でアクセスします。

## サーバーを起動する { #start-the-server }

トークンを作成して自分だけが読めるファイルに保存し、HTTP トランスポートで
サーバーを起動します。

```sh
(umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > ~/.cpersona-token)
CPERSONA_TRANSPORT=streamable-http \
CPERSONA_AUTH_TOKEN="$(cat ~/.cpersona-token)" \
CPERSONA_DB_PATH=/srv/cpersona/cpersona.db \
CPERSONA_EMBEDDING_MODE=http \
CPERSONA_EMBEDDING_URL=http://127.0.0.1:8401/embed \
uvx cpersona
```

MCP エンドポイントは `http://127.0.0.1:8402/mcp` です。アドレスとポートは
`CPERSONA_HTTP_HOST` と `CPERSONA_HTTP_PORT` で変更できます。トークンのない
リクエストには 401 が返ります。[はじめに](getting-started.md#1-install-cpersona) の
コンテナ手順でも同じトランスポートを使います。

## 前段に TLS を置く { #put-tls-in-front }

**サーバーは暗号化されない HTTP で通信します**。サーバー自身は TLS を持たないので、
リクエストごとの bearer トークンも、リクエストと応答に含まれる記憶も、そのまま
ネットワークを流れます。ほかの機械のクライアントをつなぐ前に、TLS を終端する
リバースプロキシをポートの前に置き、クライアントにはプロキシの `https://` の
アドレスを指定してください。同梱の `compose.yaml` がポートを 127.0.0.1 にだけ
公開するのは、このためです。

## 認証 { #authentication }

**ループバックへの bind はセキュリティ境界ではありません**。 トンネル
(cloudflared / ngrok)、リバースプロキシ、`kubectl port-forward`、公開された
コンテナポートは、いずれも `127.0.0.1` に転送します。つまり「ループバックに
bind した」ことは、誰が到達できるかについて何も示しません。到達できる者には
全ツールが露出します。`delete_agent_data` も、ファイルを読み書きする
`export_memories` / `import_memories` も含めてです。あなた以外がこのプロセスに
到達できる場合は、`CPERSONA_AUTH_TOKEN` を設定してください。

v2.5.3 以降、サーバーはこれを強制します。`CPERSONA_TRANSPORT=streamable-http`
かつ `CPERSONA_AUTH_TOKEN` 未設定なら、**起動を拒否**します。

**2.5.2 以前からアップグレードし、トークンなしで HTTP トランスポートを動かして
いる場合、サーバーは起動しません**。`CPERSONA_AUTH_TOKEN` を設定するか、認証なしで
よいことを `CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` で明示してください
(ローカル開発限定)。それ以前のバージョンは認証なしのループバック bind を許し、
「ループバックのみに bind した」とログに出していました。これは安全であるかの
ように読めますが、安全ではありませんでした。

**認証なしでは、ローカルな名前にのみ応答します**。そのモードでは、サーバーは
`Host` ヘッダーが `localhost` でもループバックアドレスでもないリクエストを 421
で拒否し、`Origin` がそのいずれでも CORS ポリシーが許可する claude.ai のオリジン
でもないブラウザーのリクエストを 403 で拒否します。したがって、Web ページが
自身のホスト名を `127.0.0.1` に向けてこのサーバーに到達することはできません
(DNS リバインディング)。コンテナのサービス名など、それ以外の名前でこのサーバーを
指定するクライアントには、`CPERSONA_AUTH_TOKEN` または ACL ファイルが必要です。

**`CPERSONA_AUTH_TOKEN` か ACL ファイルを設定すると、`Host` ヘッダーは検査されなくなります**。そのため、プロキシやトンネルの後ろの配備でも、公開のホスト名のまま使えます。一方で、認証ありでも Web ページからのリクエストでは、トークンが正しくても、`Origin` が CORS ポリシーの許可する claude.ai のオリジン、ループバックアドレス、またはリクエストの送り先のホストのどれでもないものは 403 で拒否されます。これは、MCP のトランスポートの仕様がすべての接続で `Origin` の検査を求めているためです。なお、ブラウザーでないクライアントは `Origin` を送らないため影響を受けません。

## クライアントを接続する { #connect-clients }

各クライアントはトークンを bearer トークンとして送信します。接続先には
サーバー自身のポートではなく、プロキシの `https://` アドレスを指定して
ください。

**Claude Code** は登録エントリーと一緒にヘッダーを保存します。

```sh
claude mcp add --transport http -s user cpersona https://memory.example.com/mcp \
  --header "Authorization: Bearer $(cat ~/.cpersona-token)"
```

**Codex** は指定した環境変数からトークンを読み込みます。Codex を起動する
環境に `MEMORY_SERVER_TOKEN` を設定してください。

```sh
codex mcp add cpersona --url https://memory.example.com/mcp \
  --bearer-token-env-var MEMORY_SERVER_TOKEN
```

**stdio のみに対応するクライアント**は、サーバーコマンドとして stdio プロキシを
実行します。プロキシは `CPERSONA_AUTH_TOKEN` を bearer トークンとして各
メッセージをサーバーに転送します。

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

プロキシの設定は [設定](configuration.md#the-stdio-proxy) に一覧を記載して
います。`cpersona` コマンドはリモートサーバーへは中継しません。stdio では
同じマシン上のローカルサービスに中継します。

## クライアントごとにトークンを分ける { #one-token-per-client }

`CPERSONA_ACL_FILE` の設定は、同じ要件を別の方法で満たします。全リクエストが
名前つきクライアントに解決されなければならないため、単一トークンの検査は適用
されません。

このモードでは `CPERSONA_AUTH_TOKEN` は**無視されます** (起動時に警告)。従来の
トークンを使い続けるべきクライアントは、ACL ファイルに明示的に列挙する必要が
あります。権限モデル・ファイル形式・ツール分類は [ACL 設計](ACL_DESIGN.md) を
参照してください。

## OAuth サインイン { #oauth-sign-in }

**discovery は明示的に有効にするまで無効です**。OAuth に対応したクライアントは
RFC 9728 の metadata を探し、見つからなければ人間に client id を手で入力させる段階に
移ります。発見すべきものを与えられなかったクライアントとしては正しい挙動ですが、
資格情報が不正であると誤解されがちです。

`CPERSONA_OAUTH_RESOURCE` **と** `CPERSONA_OAUTH_AUTHORIZATION_SERVERS` に最低 1 件を
設定すると metadata が公開され、401 に `resource_metadata` と `scope` が乗ります。
どちらかが未設定の間は、この機能を持たないビルドとバイト単位で同一の応答になります。
つまり有効化は意図的な操作であって、アップグレードの副作用では起きません。

**同じ 2 つの設定がトークンの受理も有効にし、そちらには `CPERSONA_ACL_FILE` が
要ります**。 列挙した issuer が署名し、設定した resource ちょうど宛てに発行した
トークンは、client 識別子 `oauth:<issuer>:<client_id>` へ解決されます。grant を書く
相手はこれです。別の resource 宛てのトークンは拒否されます。これは MCP SDK が
resource server 側に残している検査です。

検証に ACL モードが要るのは、grant テーブルの無い検証済み identity が、すべての
ツールへ届いてしまうからです。ACL ファイルが無い場合、サーバーは検証を off のままに
するとログに書き、discovery は提供し続けるので、クライアントは issuer を見つけた
うえで拒否されます。

grant は client ごとです。誰かが行を足すまで、新しく接続したクライアントは認証を
通り、スコープを持つツールはすべて拒否し、grant テーブルにその行が無いことを `detail` に示します。
