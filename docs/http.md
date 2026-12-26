# Using CPersona over HTTP

> **Applies to: CPersona {{ version_line }}.**

Under stdio, the default transport, each client launches `cpersona` itself, and
from 2.7 the clients of a store on one machine share its
[local service](local-service.md). Serve over HTTP when the clients run on other
machines or in containers: one server holds the store, and every client reaches
it over the network with a token.

## Start the server

Make a token, keep it in a file only you can read, and start the server with the
HTTP transport:

```sh
(umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > ~/.cpersona-token)
CPERSONA_TRANSPORT=streamable-http \
CPERSONA_AUTH_TOKEN="$(cat ~/.cpersona-token)" \
CPERSONA_DB_PATH=/srv/cpersona/cpersona.db \
CPERSONA_EMBEDDING_MODE=http \
CPERSONA_EMBEDDING_URL=http://127.0.0.1:8401/embed \
uvx cpersona
```

The MCP endpoint is `http://127.0.0.1:8402/mcp`. `CPERSONA_HTTP_HOST` and
`CPERSONA_HTTP_PORT` change the address and the port, and a request without the
token is answered 401. The container recipes in
[Getting started](getting-started.md#1-install-cpersona) run the same transport.

## Put TLS in front

**The server speaks plain HTTP.** It has no TLS of its own, so the bearer
token on every request, and every memory in the requests and answers, cross
the network as they are. Before a client on another machine connects, put a
TLS-terminating reverse proxy in front of the port and point clients at the
proxy's `https://` address. The shipped `compose.yaml` publishes the port on
127.0.0.1 only for this reason.

## Authentication

**A loopback bind is not a security boundary.** Tunnels (cloudflared, ngrok),
reverse proxies, `kubectl port-forward` and published container ports all
forward to `127.0.0.1`, so binding there says nothing about who can reach the
port. Every tool is exposed to whoever can, including `delete_agent_data` and
the file-reading and file-writing `export_memories` / `import_memories`. Set
`CPERSONA_AUTH_TOKEN` whenever anyone other than you can reach the process.

Since v2.5.3 the server enforces that. With
`CPERSONA_TRANSPORT=streamable-http` and no `CPERSONA_AUTH_TOKEN`, it refuses
to start.

**If you are upgrading from 2.5.2 or earlier and run the HTTP transport without
a token, it will not start.** Set `CPERSONA_AUTH_TOKEN`, or set
`CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` to state explicitly that you want no authentication (local development only). Earlier versions allowed an
unauthenticated loopback bind and logged that it was "bound to loopback only",
which read as safe and was not.

**Without authentication, only local names are answered.** In that mode the
server refuses a request whose `Host` header names anything other than
`localhost` or a loopback address (421), and a browser request whose `Origin`
is neither of those nor the claude.ai origins the CORS policy admits (403). A
web page therefore cannot reach the server by pointing its own host name at
`127.0.0.1` (DNS rebinding). A client that addresses the server by any other
name, such as a container's service name, needs `CPERSONA_AUTH_TOKEN` or an
ACL file.

**With authentication, a request from a web page on another site is refused
too.** With `CPERSONA_AUTH_TOKEN` or an ACL file the `Host` header is not
checked, so a deployment behind a proxy or a tunnel keeps its public name. A
request whose `Origin` is none of the claude.ai origins the CORS policy admits,
a loopback address, or the host the request was sent to is refused with 403,
even with a valid token, as the MCP transport requires of every connection. A
client that is not a browser sends no `Origin` and is not affected.

## Connect clients

Each client sends the token as a bearer token. Give it the proxy's `https://`
address, not the server's own port.

**Claude Code** stores the header with the entry:

```sh
claude mcp add --transport http -s user cpersona https://memory.example.com/mcp \
  --header "Authorization: Bearer $(cat ~/.cpersona-token)"
```

**Codex** reads the token from an environment variable you name, so set
`MEMORY_SERVER_TOKEN` in the environment Codex starts from:

```sh
codex mcp add cpersona --url https://memory.example.com/mcp \
  --bearer-token-env-var MEMORY_SERVER_TOKEN
```

**A client that speaks only stdio** runs the stdio proxy as its server command. The
proxy forwards each message to the server, with `CPERSONA_AUTH_TOKEN` as the bearer
token. It sends only to an https address, where the server proves itself; for a
server on the same machine, outside a container or virtual machine, use the
`cpersona` command instead:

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

The proxy's settings are listed in
[Configuration](configuration.md#the-stdio-proxy). The `cpersona` command without
arguments does not relay to a remote server: under stdio it relays to the local
service on its own machine.

### A server registered in CPersona+

The desktop app CPersona+ connects the AI apps of its computer to a remote server
without writing a token into their settings. It registers the server under an id,
keeps the sign-in in the system's credential store, and gives an AI app this entry:

```json
{
  "command": "/path/to/cpersona",
  "args": ["proxy", "--remote", "r_7f3a9c2e"]
}
```

`cpersona proxy` is the stdio proxy above, with the address and the token taken from
CPersona+. It runs the app's program for them when the first message arrives. When
the server answers 401, it runs the program again for a renewed token and sends the
message once more, so a token that lasts only minutes is enough. The command came
after 2.7.0b2.

- **Where the token goes.** Only to the https address registered for the server, and
  only if the app gives the same address with the token. No redirect is followed. The
  token stays in the proxy's memory: the proxy puts it in no file, argument,
  environment variable or log, and strikes it out of an error the server answers with.
- **The list of servers.** CPersona+ writes it to `~/.cpersona/remotes.json`, without
  the tokens. The proxy uses the file only when it belongs to you and no other account
  can read or write it (mode `0600` on macOS and Linux), because it names the program
  that is run. On Windows it relies on the access control of your user folder. A server
  that you remove in CPersona+, or sign out of, gets no further message, also from an AI
  app that is open.
- **When the server cannot be used.** Each request is answered with an error that says
  what to do, such as `Remote authentication expired; sign in again in CPersona+.`
  The local service is not used in its place, since its store is another memory. The
  next request tries again, so the AI app does not have to be restarted after you
  signed in.

## One token per client

Setting `CPERSONA_ACL_FILE` satisfies the same requirement a different way.
Every request must then resolve to a named client, so the single-token check
does not apply.

In that mode `CPERSONA_AUTH_TOKEN` is **ignored**, with a startup warning.
Credentials come from the ACL file only, and a client that should keep using
the old token must be listed there explicitly. For the grant model, file format
and per-tool classification, see [ACL design](ACL_DESIGN.md).

## OAuth sign-in

**Discovery is off until you turn it on.** A client that supports OAuth looks
for RFC 9728 metadata. Finding none, it falls through to asking a human to type
in a client id. That is correct behaviour for a client given nothing to
discover, and it is easily misread as a broken credential.

Setting `CPERSONA_OAUTH_RESOURCE` **and** at least one entry in
`CPERSONA_OAUTH_AUTHORIZATION_SERVERS` publishes the metadata and puts
`resource_metadata` and `scope` on the 401. With either unset, the responses
are byte-identical to a build without the feature, so enabling it is a
deliberate act rather than an upgrade side effect.

**The same two settings accept tokens, and that needs `CPERSONA_ACL_FILE`.** A
token signed by a listed issuer and minted for exactly the configured resource
resolves to the client identifier `oauth:<issuer>:<client_id>`, which is what
you write grants against. A token for any other resource is refused, which is
the check the MCP SDK leaves to the resource server.

Verification requires ACL mode, because a verified identity with no grant table
behind it would reach every tool. With no ACL file the server logs that
verification is staying off and keeps serving discovery, so clients still find
the issuer and are then refused.

Grants are per client. Until someone adds the row, a newly connected client
authenticates and every scoped tool refuses it, saying in `detail` that the
grant table has no entry for it.
