<!-- i18n-source: docs/getting-started.md@blob:e4879c59c6106644ea5de52e25912b0124687465 -->

# はじめに { #getting-started }

> **対象: CPersona {{ version_line }}**。このページは、インストールおよびセットアップの正規リファレンスです。README は PyPI のプロジェクトページも兼ねているため同じ手順の要約版を掲載していますが、両者の記述が異なる場合はこのページが優先されます。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

CPersona は [MCP](https://modelcontextprotocol.io/) サーバーです。インストールして MCP クライアントの接続先として指定すると、そのクライアントのエージェントにセッションをまたいで存続する `store` / `reconstruct` ツールが追加されます。スタック内のそれ以外の部分は変わりません。

## エージェントにセットアップさせる { #let-your-agent-set-it-up }

Claude Code または Codex に、[ウェブサイト](https://cpersona.cloto.dev/ja/#setup)のセットアップ用プロンプトを貼り付けます。このプロンプトはエージェントに対し、本ガイドを読み、まず各手順を提示したうえで、コマンドの実行、何らかのインストール、ファイルの変更を行う前に承認を待つよう指示します。開始に必要なのはエージェントだけです。Python 3.11+ や uv など、以下の手順で必要なものを提案し、承認があるまでは何もインストールしません。

このページの残りの部分では、同じセットアップを自身で行うための手順を段階的に説明します。

## 前提条件 { #prerequisites }

自身でセットアップを行う場合:

- **Python 3.11+** (`sqlite3` モジュールが **SQLite 3.34 以上** をリンクしているもの): 全文索引で FTS5 の trigram トークナイザを使用するためです (SQLite 3.34 で初めて導入されました)。`python3 -c "import sqlite3; print(sqlite3.sqlite_version)"` で確認できます。これより古い SQLite では初回起動時に `no such tokenizer: trigram` で停止します。`CPERSONA_FTS_ENABLED=false` を設定するとこの索引はスキップされます。その場合、記憶に対するキーワード検索は `LIKE` スキャンにフォールバックし、エピソードではキーワード検索が利用できなくなります
- ワンコマンド手順用の **[uv](https://docs.astral.sh/uv/)** (任意 — `pip` でも動作します)
- MCP クライアント: Claude Desktop、Claude Code、Codex CLI、Cursor、VS Code、またはその他の MCP ホスト — 手順 3 にそれぞれの設定エントリがあります

## エージェントプラグインのインストール (Claude Code および Codex) { #let-the-agent-do-it-claude-code }

このリポジトリは、Claude Code および Codex 向けのプラグインマーケットプレイスも兼ねています。このリポジトリにある唯一のプラグイン `cpersona` には、2 つのエージェントスキルと、エージェントが記憶を使い忘れがちなタイミングで注意を促す 3 つのフック (後述) が含まれています。

- [cpersona-setup](https://github.com/Cloto-dev/cpersona/tree/master/plugin/skills/cpersona-setup) はお使いのコンピュータ上で CPersona がどのように接続されているかを確認し、行いたいことを尋ね、各変更内容を提示したうえで同意を得てから適用します。インストール、記憶を共有する別の AI アプリの設定、リモートの CPersona への接続、および動作しなくなった CPersona の修復に使用します。また、チャットアシスタントの記憶、`MEMORY.md`、Obsidian vault、別の記憶サーバーなど、他の場所に保持している記憶の取り込みも行えます。*「自分の記憶を CPersona に取り込んでください」* と指示すると、CPersona は取り込み対象を見つけて計画を提示し、元のデータを変更せずに移動または索引化します。
- [cpersona-memory](https://github.com/Cloto-dev/cpersona/tree/master/plugin/skills/cpersona-memory) は CPersona の接続後に、*いつ* store、recall、アーカイブすべきかをエージェントに教えます。

プラグインにサーバーは含まれません。サーバーは通常どおり手順 3 で接続するため、どの方法でインストールしてもツール名は同じです。

Claude Code (2.1.275 以上):

```text
/plugin install cpersona --marketplace Cloto-dev/cpersona
```

Codex:

```bash
codex plugin marketplace add Cloto-dev/cpersona
codex plugin add cpersona@cpersona
```

Codex は、信頼した後でのみプラグインのフックを実行します。インストール後、およびフックを変更する更新の後に、Codex の TUI で `/hooks` を開いてください。`codex exec` は確認せずに実行します。

次に、エージェントに *「CPersona をセットアップしてください — 永続的な記憶を使いたいです」* と伝えます。

各フックはエージェントのコンテキストに注記を 1 つ追加するだけで、それ以外のことは行いません。いずれのフックもエージェントをブロックせず、サーバーとも通信しません。また、入力を読み取れないフックは何も追加しません。

| タイミング | 注記がエージェントに求める内容 | 注記のサイズ |
| --- | --- | --- |
| セッション開始時 (新規、または `/clear` の後) | 指定された agent_id を使用し、最初の実質的な操作の前に `reconstruct` を呼び出し、保持する価値がある内容は最後ではなく発生した時点で `store` すること | 約 530 文字、1 回 |
| プロンプト送信時 | プロンプトを推奨クエリとしてそのリクエストに対する `reconstruct` を呼び出し、「そのようなレコードはない」ことを完全一致検索で確認すること | 約 310 文字にプロンプトから最大 200 文字と (設定されている場合は) agent_id を加えた長さ、プロンプトごと |
| 会話が圧縮されたとき | 指定された agent_id を使用し、進行中のタスクに対して `reconstruct` を呼び出し、要約内の主張を事実として保存する前に確認すること | 約 530 文字、各圧縮の後 |

CPersona はレコードを保存時の `agent_id` に対してのみ返すため、注記には 1 つの `agent_id` が指定されます。使われる値は、プラグインの `agent_id` オプション (Claude Code ではプラグインを有効化するときに入力を求められ、後から `/config` で変更できます)、それがなければエージェント実行環境の `CPERSONA_AGENT_ID` (Codex にはプラグインオプションがありません)、それもなければ `default` です。`default` の場合、注記は `CLAUDE.md` または `AGENTS.md` にすでに記載されている agent_id があればそれを維持するようエージェントに指示します。両方のクライアントで未設定のままにすると 1 つの記憶を共有でき、それぞれに異なる ID を設定すると分離できます。注記で指定されるようになる以前は、エージェントがセッションごとに名前 (`claude`、`default`、プロジェクト名) を推測していたため、その当時に保存されたレコードは複数の ID に分散している場合があります。空の `agent_id` で `list_memories` を実行すると各行の ID を確認でき、`merge_memories` で特定の ID のレコードを現在使用している ID へ移動できます。

圧縮前のフックはありません。どちらのホストでもエージェントへテキストを提示できないため、進行しながら随時保存することで記憶を最新に保ちます。フックを無効にするには、エージェント実行環境の `CPERSONA_HOOKS_DISABLE` に `session-start`、`prompt`、`compact` のカンマ区切りリスト、または `all` を設定します。

自身で登録したフック (以前の `examples/claude-code-hooks/prompt_hook.py` のコピーなど)、自作プラグイン、またはスキルのコピーからすでに CPersona の利用を促している場合、プラグインはそれらを置き換えません。両方が実行されるため、エージェントは各注記を 2 回読み、各スキルも重複して認識することになります (Claude Code ではプラグイン側のスキルは `cpersona:cpersona-memory` と `cpersona:cpersona-setup` という名前になります)。どちらか一方のみを残してください。プラグインへ移行する場合は、`.claude/settings.json` または Codex のフックファイルから独自のフックのエントリを削除し、コピーしたスキルフォルダ (`~/.claude/skills` または `~/.codex/skills` 内の `cpersona-memory`、`cpersona-setup`、および以前のバージョンの `cpersona-onboarding`) を削除してください。既存の設定を残す場合は、`CPERSONA_HOOKS_DISABLE` で該当するプラグインフックを無効にしてください。ツール名 (`mcp__cpersona__*`) を指定しているフックや設定はどちらの場合でもそのまま動作します。プラグインにはサーバーが同梱されていないため、ツール名は変わりません。

他のクライアントや手動コピー向けに、2 つのスキルはフックなしの単体でも提供されています。

```bash
# Installed from PyPI? The skills ship inside the wheel — no clone needed:
python -c "import cpersona,pathlib,shutil; d=pathlib.Path(cpersona.__file__).parent/'skills'; [shutil.copytree(d/n, pathlib.Path.home()/'.claude/skills'/n, dirs_exist_ok=True) for n in ('cpersona-memory','cpersona-setup')]"

# Running via uvx (isolated environment), or not installed yet:
d=$(mktemp -d)  # a new folder only you can use, not a fixed name in /tmp
git clone --depth 1 https://github.com/Cloto-dev/cpersona.git "$d/cpersona" &&
  mkdir -p ~/.claude/skills && cp -r "$d/cpersona/plugin/skills/cpersona-memory" "$d/cpersona/plugin/skills/cpersona-setup" ~/.claude/skills/
```

以前のバージョンからスキルをコピーしていた場合は、先にそれらのコピー (`cpersona-memory` および `cpersona-onboarding`) を削除してください ([理由](upgrading-to-2.7.md#behaviour-that-changed))。

以下の手動手順は、その他のすべてのクライアントおよび手動で設定したいユーザー向けです。手順 5 は、スキルを使わない場合にその役割を代替する部分であり、指示しなくても記憶のトリガーが発火するようにします。

## 1. CPersona のインストール { #1-install-cpersona }

```bash
uvx cpersona          # run directly, no install step
# or
pip install cpersona  # then the `cpersona` command is on your PATH
```

<details>
<summary>ソースからインストール (開発向け)</summary>

```bash
git clone https://github.com/Cloto-dev/cpersona.git
cd cpersona
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install .
```

`python -m cpersona` (または `python server.py`) で起動します。
</details>

<details>
<summary>コンテナで実行 (埋め込みサーバー付き)</summary>

このリポジトリの `compose.yaml` は、CPersona と CEmbedding を相互に接続した状態で同時に起動するため、別途セットアップしなくてもベクトル検索が動作します。

```bash
export CPERSONA_AUTH_TOKEN=$(openssl rand -hex 32)
docker compose run --rm embedding cembedding-download-model --model bge-m3
docker compose up -d
```

2 行目は省略しないでください。省略すると、埋め込みサーバーは応答できない状態のままポートで接続を受け付けつつ、最初のリクエスト時に約 550 MB の重みをダウンロードすることになります。あらかじめボリュームに取得しておくことで、原因調査が必要になるタイムアウトを、進捗を確認できる手順に置き換えられます。

CPersona のサーバーは平文 HTTP で通信するため、ポートは 127.0.0.1 にのみ公開されます。別のマシンからアクセスするには、ポートの公開範囲を広げるのではなく、前段に TLS 終端を行うリバースプロキシを配置してください。埋め込みサーバーのポートは一切公開されません。CPersona は compose が作成するネットワーク経由で接続し、それ以外からアクセスする必要はありません。両方のイメージはローカルでビルドされ、埋め込みサーバーは特定のリビジョンに固定されているため、後からビルドしても同じ組み合わせが得られます。

記憶は `cpersona-data` ボリュームに、モデルは `embedding-model` ボリュームに保存されます。`docker compose down` では両方が残りますが、`down -v` を実行すると削除されます。
</details>

<details>
<summary>コンテナで実行</summary>

```bash
git clone https://github.com/Cloto-dev/cpersona.git
cd cpersona
docker build -t cpersona .

docker volume create cpersona-data
docker run -d --name cpersona -p 127.0.0.1:8402:8402 \
  -e CPERSONA_AUTH_TOKEN="$(openssl rand -hex 32)" \
  -v cpersona-data:/data cpersona
```

イメージは公開されていないため、自身でビルドする必要があります。実行前に把握しておくべき点が 4 つあります。

- **Streamable HTTP トランスポートを提供します** (ポート 8402)。代わりに stdio トランスポート (MCP クライアントがサブプロセスとして起動する形式) で実行するには、`-i` を付けてトランスポートを指定します: `docker run -i --rm -e CPERSONA_TRANSPORT=stdio -v cpersona-data:/data cpersona`。
- **`CPERSONA_AUTH_TOKEN` がないと起動しません。** 公開されたコンテナポートはコンテナ内のプロセスがバインドした先へ転送されるため、コンテナ内でのバインドでは外部からのアクセスを防げません。
- **ポートは 127.0.0.1 にのみ公開され、平文 HTTP です。** すべてのリクエストの Bearer トークンや、リクエストと応答に含まれるすべての記憶がそのままネットワーク上を流れることになります。別のマシンからサーバーへアクセスするには、ポートの前段に TLS 終端を行うリバースプロキシを配置し、クライアントの接続先をプロキシの `https://` アドレスに設定してください。
- **記憶はコンテナ内ではなくボリューム上に保存されます。** データベースは `/data` に配置されます。ここに何もマウントしない場合、コンテナを置き換えるとすべての記憶が失われます。上記の名前付きボリュームは記載のとおりに動作します。バインドマウントしたホストディレクトリは所有権を引き継がないため、uid `10001` から書き込み可能にするか、`--user "$(id -u)"` を渡す必要があります。

このコンテナ自体には埋め込みバックエンドが含まれないため、別途接続するまで recall はキーワード / FTS のみになります。上記の compose ファイルは両方を同時に起動します。すでに稼働している埋め込みサーバーを使用するには、`-e CPERSONA_EMBEDDING_MODE=http -e CPERSONA_EMBEDDING_URL=http://<host>:8401/embed` を渡してください。
</details>

サーバーは起動時に pypi.org で新しいリリースを確認します。新しいリリースがある場合は `recall` および `check_health` を通じて報告され、`check_update` はオンデマンドで応答します。確認を無効にするには `CPERSONA_UPDATE_CHECK=false` を設定します。更新が自動で行われることはありません。報告に記載されたコマンドを自身で実行するか、`CPERSONA_UPDATE_CHECK=apply` を指定して起動したサーバー上で明示的に `check_update(apply=true)` を呼び出して実行します。いずれの場合も、実行後にサーバーの再起動が必要です。

## 2. 埋め込みサーバーをセットアップする { #2-set-up-an-embedding-server-recommended }

CPersona を登録する前に、互換性のある埋め込みサーバーを接続します。これは通常のセットアップの一部です。ベクトル検索は 3 つの検索レイヤーの中で最も強力であり、外部プロセスを必要とする唯一のレイヤーです。

CEmbedding がリファレンスバックエンドです。[契約](embedding-server.md#the-contract) を満たす他の埋め込みサーバーも同様にサポートされます。

CPersona 自身が CEmbedding を起動できます。プロセスを実行し続ける必要はなく、設定も不要です。モデルを 1 回取得します (コマンドは取得対象を表示し、事前に確認を求めます)。

```bash
uvx cpersona@2.7.0b2 embedding install
```

この機能には 2.7.0b2 以降のバージョンが必要です。2.7 がプレリリースである間は、上のコマンドのようにバージョンを明記してください。バージョンを省くと最新の安定版 2.6 が実行され、2.6 には CPersona 自身が実行する埋め込みサーバーはありません。

次に、手順 3 で記述するエントリでは、`cembedding` パッケージが CPersona とともにインストールされるよう、`uvx` に `cpersona` ではなく `--from "cpersona[embedding]==2.7.0b2" cpersona` を引数として渡し、2 つの `EMBEDDING_*` 設定を省きます。パッケージがない場合、CPersona はその旨を示し、recall はキーワード検索のままになります ([詳細](embedding-server.md))。

すでに CPersona を使用している場合は、すべてのクライアントのエントリを変更してからクライアントをすべて終了し、`uvx cpersona@2.7.0b2 service stop` を 1 回実行して、クライアントを再び起動してください。同じストアのクライアントは 1 つの CPersona サービスを共有しており、サービスは起動したときの環境と設定を保持します。サービスを停止するまでは、パッケージがインストールされていないという表示が続くか、設定を変更したクライアントが拒否されます。停止後は、次のリクエストでサービスが再び起動します。

代わりに自身で CEmbedding を実行するには、モデルを 1 回ダウンロードし、サーバーを起動します。

```bash
uvx --from "cembedding[onnx]" cembedding-download-model --model bge-m3
EMBEDDING_PROVIDER=onnx_bge_m3 uvx --from "cembedding[onnx]" cembedding
```

専用のターミナルで実行したままにします。準備が整うと `HTTP embedding endpoint started on http://127.0.0.1:8401/embed` と出力されます。これが手順 3 のエントリで使用する URL です。サービスマネージャ配下で実行する前に、[リファレンス実装](embedding-server.md#the-reference-server) を確認してください。入力が閉じられた状態で起動すると、サーバーはステータス 0 で直ちに終了します。

[埋め込みサーバー](embedding-server.md) では、契約、リファレンスサーバーの他のインストール方法および実行方法、モデルの選定基準、ならびに jina-v5-nano からストアを移行する方法を説明しています。

CPersona は、意図的に選択するフォールバックとして埋め込みサーバーなしで実行することもできます。この手順の末尾にある [埋め込みサーバーなしで実行する](#running-without-an-embedding-server) を参照してください。

**埋め込みサーバーなしで実行する**
{ #running-without-an-embedding-server }

CPersona は埋め込みサーバーなしでも FTS5 + キーワード検索で動作します。その場合、recall は共通する語句で一致を判定するため、質問とは異なる表現の記憶は見落とされる可能性があり、CPersona は [recall のたびにその旨を示します](operations.md#detecting-a-dead-embedding-server)。これは埋め込みサーバーを実行できないマシン向けのフォールバックであり、最初に選ぶ方法ではありません。

これを選択するには、手順 3 で記述するエントリに `EMBEDDING_MODE=none` を設定します。Claude Code と Codex の 1 コマンドのエントリでは `http` を `none` に変更し、JSON のエントリでも `none` と記述します。後から埋め込みを追加するには、サーバーをセットアップして 2 つの設定を元に戻すか、2 つの設定を両方削除して CPersona がサーバーを実行するようにします。その後、クライアントを再起動します。その間に保存された記憶はバックグラウンドで埋め込まれます。

## 3. MCP クライアントに CPersona を登録する { #3-register-cpersona-with-your-mcp-client }

どのクライアントも起動するプロセスは同じで、コマンド `uvx`、引数 `cpersona`、および以下に示す環境変数を使用します。異なるのは、読み込むファイルとキーの名称のみです。

最初に `CPERSONA_DB_PATH` の絶対パスを決めます。例では Claude ユーザーの環境に既存のディレクトリであるため `/home/you/.claude/cpersona.db` を使用していますが、絶対パスであれば任意に指定できます。パスは省略せず完全に記述してください。クライアントはシェルを介さずにサーバーを起動するため、`~` や `$HOME` は展開されません。

| クライアント | エントリの記述先 | 形式 | ここでの確認 |
| --- | --- | --- | --- |
| Claude Code | `claude mcp add-json … -s user` (ユーザー設定に書き込み) | JSON、`type: stdio` | はい |
| Claude Desktop | `claude_desktop_config.json` | JSON、`mcpServers` | はい |
| Codex CLI | `codex mcp add … -- uvx cpersona` (`~/.codex/config.toml` に書き込み) | TOML、`[mcp_servers.cpersona]` | はい (codex-cli 0.147.0) |
| Cursor | `~/.cursor/mcp.json` (グローバル) または `.cursor/mcp.json` (プロジェクト) | JSON、`mcpServers` | ベンダー文書 |
| VS Code (Copilot) | `.vscode/mcp.json` (ワークスペース) またはユーザーの `mcp.json` | JSON、`servers` | ベンダー文書 |
| その他の MCP ホスト | そのホストの stdio サーバー設定 | 同じ command / args / env の 3 要素 | ベンダー文書 |

「ここでの確認」とは、このページの執筆時にメンテナのマシン上で該当クライアント自身のツールによりエントリを書き出し、読み戻したことを意味します。「ベンダー文書」とは、クライアントのドキュメントから形式を転記したものであり、ここでは実行していないことを意味します。お使いのクライアントが受け付ける形式と一致しない場合はクライアント側が正しいため、報告してください。

**Claude Desktop** — `claude_desktop_config.json` に追加します。

```json
{
  "mcpServers": {
    "cpersona": {
      "command": "uvx",
      "args": ["cpersona"],
      "env": {
        "CPERSONA_DB_PATH": "/home/you/.claude/cpersona.db",
        "EMBEDDING_MODE": "http",
        "EMBEDDING_HTTP_URL": "http://127.0.0.1:8401/embed"
      }
    }
  }
}
```

**Claude Code** — 1 コマンドで登録します。
{ #register-claude-code }

`/home/you` を自身のホームディレクトリに置き換えてください (Windows の場合は `C:/Users/you`)。このコマンドは [手順 2](#2-set-up-an-embedding-server-recommended) の埋め込みサーバーを前提としています。埋め込みサーバーなしで実行する場合は、`"EMBEDDING_MODE":"http"` を `"EMBEDDING_MODE":"none"` に変更してください ([埋め込みサーバーなしで実行する](#running-without-an-embedding-server))。

```bash
claude mcp add-json cpersona '{"type":"stdio","command":"uvx","args":["cpersona"],"env":{"CPERSONA_DB_PATH":"/home/you/.claude/cpersona.db","EMBEDDING_MODE":"http","EMBEDDING_HTTP_URL":"http://127.0.0.1:8401/embed"}}' -s user
```

**Codex CLI** — 1 コマンドで登録します。直後に示す TOML が `~/.codex/config.toml` に書き込まれます。
{ #register-codex }

`/home/you` を自身のホームディレクトリに置き換えてください (Windows の場合は `C:/Users/you`)。このコマンドは [手順 2](#2-set-up-an-embedding-server-recommended) の埋め込みサーバーを前提としています。埋め込みサーバーなしで実行する場合は、`EMBEDDING_MODE=http` を `EMBEDDING_MODE=none` に変更してください ([埋め込みサーバーなしで実行する](#running-without-an-embedding-server))。

```bash
codex mcp add cpersona --env CPERSONA_DB_PATH=/home/you/.claude/cpersona.db --env EMBEDDING_MODE=http --env EMBEDDING_HTTP_URL=http://127.0.0.1:8401/embed -- uvx cpersona
```

```toml
[mcp_servers.cpersona]
command = "uvx"
args = ["cpersona"]

[mcp_servers.cpersona.env]
CPERSONA_DB_PATH = "/home/you/.claude/cpersona.db"
EMBEDDING_HTTP_URL = "http://127.0.0.1:8401/embed"
EMBEDDING_MODE = "http"
```

Codex では、サーバーごとにツールを拒否リストで制限することもできます (同じテーブル配下に `disabled_tools = ["delete_memory", …]` を指定します)。これはエージェントにほぼ読み取り専用のアクセス権を与えるクライアント側の方法です。サーバー側ですべてのクライアントに一括して強制する同等の仕組みは、[クライアント別の権限 (ACL)](ACL_DESIGN.md) レイヤーです。

**Cursor** — `~/.cursor/mcp.json`、またはプロジェクト内の `.cursor/mcp.json` に記述します。形式は Claude Desktop と同じです。

```json
{
  "mcpServers": {
    "cpersona": {
      "command": "uvx",
      "args": ["cpersona"],
      "env": {
        "CPERSONA_DB_PATH": "/home/you/.claude/cpersona.db",
        "EMBEDDING_MODE": "http",
        "EMBEDDING_HTTP_URL": "http://127.0.0.1:8401/embed"
      }
    }
  }
}
```

**VS Code (Copilot)** — ワークスペースの `.vscode/mcp.json`、またはユーザーレベルの `mcp.json` (*MCP: Open User Configuration*) に記述します。トップレベルのキーは `mcpServers` ではなく `servers` です。

```json
{
  "servers": {
    "cpersona": {
      "command": "uvx",
      "args": ["cpersona"],
      "env": {
        "CPERSONA_DB_PATH": "/home/you/.claude/cpersona.db",
        "EMBEDDING_MODE": "http",
        "EMBEDDING_HTTP_URL": "http://127.0.0.1:8401/embed"
      }
    }
  }
}
```

セットアップ時の問題の多くは、次の 3 点に起因します。

- **`CPERSONA_DB_PATH` には絶対パスを設定してください。** 既定の `data/cpersona.db` は *クライアントの* 作業ディレクトリからの相対パスであるため、別の場所からクライアントを起動すると別の空のデータベースが開かれます。Windows では、`C:/Users/you/.claude/cpersona.db` のようにパスを記述してください。
- **store が `embedded: false` を返す、または recall に `advisory` が含まれる場合:** エントリが応答していない埋め込みサーバーを指しています。手順 2 の埋め込みサーバーを起動してください。CPersona がサーバーを実行している場合は、サーバーが起動処理中であるか、起動できない状態です。起動できない理由は遅くとも 2 回目の recall 以降、`advisory` に示されます。意図的に埋め込みサーバーなしで実行する場合は、[埋め込みサーバーなしで実行する](#running-without-an-embedding-server) を参照してください。
- `EMBEDDING_MODE` / `EMBEDDING_HTTP_URL` は `CPERSONA_EMBEDDING_MODE` / `CPERSONA_EMBEDDING_URL` の汎用エイリアスです。両方が設定されている場合、プレフィックス付きの方が優先されます。[設定リファレンス](configuration.md) には、サーバーが読み込むすべての変数とその既定値が一覧で記載されています。

## 4. 動作を確認する { #4-verify-it-works }

エージェントに何かを記憶させ、*新しい* セッションで呼び出させます。記憶がセッションの境界を越えて保持される必要があります。

> 「これを記憶してください: デプロイの Runbook は ops/deploy.md にあります。」
>
> …続いて、新しいセッションで: 「デプロイの Runbook について何と言いましたか?」

新規インストールでは、エージェントに 6 つのツールと 3 つのゲートウェイが表示され、このページにあるその他のツールはすべて、同じ名前でゲートウェイの操作になっています。`check_health` は `read_ops(op="check_health", args={...})` であり、修復は `destructive_ops` 配下の `repair_health` です。すでに使用中のストアでは、完全な一覧が維持されます。[`CPERSONA_TOOL_SURFACE`](configuration.md#core-settings) で選択します。

ストアに実データが入ったら、次の 2 つを確認します。

- `check_health` — レジストリ駆動のヘルスチェックです。`status` が判定結果であり、問題には重要度タグ (`critical` / `warn` / `info`) が付与されます。機械的な問題は `check_health(fix=true)` が修復します。
- `reconstruct` および `recall` の応答に `advisory` フィールドが含まれていないか確認します。含まれている場合、ベクトル検索が寄与していないことを意味します。理由は重要度に示されます。`hint` は埋め込みが未設定 (`mode=none`) であることを意味し、障害は設定済みのエンドポイントが応答を停止したことを意味します。[埋め込みサーバー停止の検知](operations.md#detecting-a-dead-embedding-server) を参照してください。

## 5. すべてのセッションで記憶トリガーを発火させる { #5-make-the-memory-triggers-fire-in-every-session }

登録により、エージェントにツールが提供されます。それだけでは、エージェントが指示なしにそれらを*使用する*ようにはなりません。セッション開始時の想起、決定時の保存、セッション終了時のアーカイブといったルールは、会話がたまたま一致したときにのみ有効になるスキルではなく、クライアントが**すべての**セッションで読み込むファイルに置く必要があります。すべてのクライアントに、そのようなファイルがあります。

| クライアント | 常時読み込まれるファイル（ユーザーレベルの既定） | プロジェクトレベルの代替 |
| --- | --- | --- |
| Claude Code / Claude Desktop | `~/.claude/CLAUDE.md` | `./CLAUDE.md` |
| Codex CLI | `~/.codex/AGENTS.md` | リポジトリルートの `./AGENTS.md` |
| Cursor | User Rules（*Customize → Rules* — ファイルではなく設定） | `alwaysApply: true` を設定した `.cursor/rules/cpersona.mdc`、または `./AGENTS.md` |
| VS Code (Copilot) | クライアントのカスタム指示に関するドキュメントを参照 | `.github/copilot-instructions.md`、または `chat.useAgentsMdFile` を有効にした `./AGENTS.md` |

以下のブロックをそのファイルに貼り付けてください。`<AGENT_ID>` は、エージェントがすべての呼び出しで使用する 1 つの安定した識別子（`"claude-code"`、`"codex"`、…）に置き換えてください。

マーカーは残してください。ブロックの後続のバージョンでは、2 つ目のコピーを重ねるのではなく、このマーカーを使ってこのブロックを検出し、置き換えます。Claude Code および Codex では `cpersona-setup` スキルがユーザーの承認を得たうえで貼り付けを行います。それ以外の環境では、手動で貼り付けてください。

このブロックが従うルール（同意、配置、べき等性、40 行の予算、クライアント中立性）は、[ポリシーブロック標準](CLAUDE_MD_POLICY_STANDARD.md)です。ブロック自体はスキル内で保守されており、このコピーは CI でそれと照合されます。

```markdown
<!-- BEGIN cpersona-policy v7 (managed by the cpersona-setup skill; re-run the skill to update) -->
## CPersona memory policy

Use the CPersona MCP tools proactively with `agent_id="<AGENT_ID>"` — never wait to be asked. A tool
your list does not show is an operation of `read_ops`, `write_ops` or `destructive_ops`, same name.

**Session start** → `reconstruct(agent_id, query="<opening-topic keywords>")` before the first
substantive action; with no topic yet, `query=""` returns the latest memories, newest first.
`deep=true` when the first pass comes back thin. Skip only for trivial one-shot questions.

**Answering from memory** → `reconstruct(agent_id, query)`, not `recall`: 10 items by default, each
quoting the rows behind it, at fewer reader tokens per correct answer. Read an item to judge it.

**Decisions, rules, preferences, bug findings** → `store` immediately. Fire on phrases like
"let's go with X", "from now on always Y", "remember that…", "approved", "that's a bug".
Lock must-never-lose rules: `lock: true` on the `store` where it offers one, else `lock_memory`.
After a successful `git commit`, `store` a one-line record: hash, what changed, why.

**Changing an existing rule** → `update_memory`, never delete + store. If the memory is locked:
`unlock_memory` → `update_memory` → `lock_memory`.

**Session end** — fire on closing phrases ("that's all for today", "wrap it up", "good night") →
first `store` + lock any unsaved decisions, then `archive_episode(agent_id, history=<the REAL
turns>, summary=…, keywords=…, resolved=…)`, computing `summary` and `keywords` yourself.

**"Don't save this" / benchmark sessions** → `pause_persistence(ttl_seconds=1800)`;
`resume_persistence()` (or TTL expiry) restores. Reads still answer, minus the writes inside them.

**Degraded mode** — if a `reconstruct` or `recall` response carries an `advisory` field, surface it
to the user and follow its runbook. Never quietly serve keyword-only recall.

**Quality** — recall feels off → `set_recall_precision` (strict/balanced/lenient), the one policy
knob; after large corpus changes `calibrate_threshold(agent_id)`; monthly `check_health(agent_id, fix=true)`.

**If this client keeps a memory file that loads every session** (Claude Code's `MEMORY.md`), use it
as the deterministic index over this store: one line per memory — `- <slug> — <the sentence that
changes behaviour>` — with the body stored here under the id `memory-index:<slug>` and content
starting `[<slug>]`, so a line tells you what to `recall`. Its size cap fails **silently** when
exceeded, so consolidate at 80%. Never migrate existing memories into this store without asking.

Details: the `cpersona-memory` skill. Setup, repair, moving memories in: the `cpersona-setup` skill.
<!-- END cpersona-policy -->
```

## 次のステップ { #where-to-go-next }

| 目的 | 参照先 |
|---|---|
| どの挙動を信頼できるか確認する | [挙動契約](behavior-contracts.md) |
| 各ツールの動作を確認する | [ツール一覧](tools.md) |
| 検索の仕組みを理解する | [アーキテクチャ](architecture.md) |
| 稼働中のインスタンスのバックアップ、調整、診断を行う | [運用 Runbook](operations.md) |
| 設定を調べる | [設定リファレンス](configuration.md) |
| このマシン上のクライアント間で 1 つのストアを共有する | [ローカルサービス](local-service.md) |
| 他のマシン上のクライアントに提供する | [HTTP 経由での利用](http.md) |
