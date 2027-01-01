# Embedding server

> **Applies to: CPersona {{ version_line }}.**

CPersona's vector search sends the text of each record and each query to an
embedding server over HTTP and compares the vectors it returns. This page is the
reference for that server: the contract it must satisfy, how to run and supervise
the reference server, which model to use, and how to move a store to another
model. Setting one up is
[step 2 of Getting started](getting-started.md#2-set-up-an-embedding-server-recommended).

**With nothing configured, CPersona runs the server itself.** This needs two
things, and no setting:

- the `cembedding` package, which the `embedding` extra installs in the environment
  CPersona runs in (`uvx --from "cpersona[embedding]==2.7.0b2" cpersona`, or
  `pip install "cpersona[embedding]==2.7.0b2"`). This needs 2.7.0b2 or later; while 2.7
  is a pre-release, a command without a version gets the newest stable release, 2.6,
  which has neither the extra nor the commands below. Installed another way, `cembedding`
  has to be 0.10.0 or later, the first release that has the local service.
  After changing a client's entry, change the entries of the other clients of the
  store too, close them, run `cpersona service stop` once, and open them again: a
  CPersona service that is running keeps the environment and the settings it was started
  with. A `pip install` into that environment is noticed without it;
- the user's agreement to the model: `cpersona embedding install` says what it
  fetches (bge-m3 as int8 ONNX, about 0.6 GB), asks, and fetches it. Nothing else
  in CPersona downloads a model.

On Windows, ONNX Runtime also needs the libraries of Microsoft Visual C++. Many
computers have them, but a fresh Windows does not; the service then ends as it starts,
and the reason it gives names them. Install the
[Visual C++ Redistributable](https://aka.ms/vc14/vc_redist.x64.exe), or, without
administrator rights, the `msvc-runtime` package beside CPersona
(`uvx --from "cpersona[embedding]==2.7.0b2" --with msvc-runtime cpersona`).

CPersona then finds the embedding service of the user, or starts it, in the
background: when it starts, and whenever it needs a vector and finds none running.
One service is shared by all of the user's stores. It stops after 30 minutes
without a request. No store and no recall waits for it: a record stored
meanwhile gets its vector later, and a recall ranks by keyword and says that the
service is starting. A service that does not start, or that ends each time before it
has embedded anything, is tried again after 30 seconds, then less often, down to every
5 minutes. Its files, `service.log` among them, are in `~/.cembedding`. ONNX Runtime,
which runs the model, sends usage data to Microsoft by default; CPersona starts the
service with `ORT_DISABLE_TELEMETRY=1`, which turns that off.

`cpersona embedding hold` stops this service and keeps it stopped, whether or not it was
running; `cpersona embedding start` lifts that and starts it, and
`cpersona embedding status` says whether it is kept stopped. None of the three downloads
a model. Until the start, every store of the user works as without an embedding server:
a recall ranks by keyword and says that the user stopped the service, and a record is
stored without its vector. None of this counts as a failure, and nothing tries to start
the service meanwhile. After the start, the CPersona services that are running add the
missing vectors by themselves, beginning within seconds of it. The hold is the file
`~/.cembedding/service.hold`. A client of an earlier version of CPersona does not know it
and still tries to start the service, which then exits; a `cembedding` that does not know
the hold either keeps running until `cpersona embedding hold` is run again.

`GET /api/v1/state` says under `vectors` whether vectors are in use, and why not; a
start that failed is there at once. The `advisory` of a recall is later: as with any
embedding server, a recall's first failed request is not reported yet, and the second in
a row is. The first recall after a failed start can therefore rank by keyword and carry
no `advisory`; those after it give the reason of the last failure until a service works.

A configured `CPERSONA_EMBEDDING_MODE` or `CPERSONA_EMBEDDING_URL` turns this off,
and so does `CPERSONA_VECTOR_SEARCH_MODE=remote`. A mode is used as it says. A URL is
used only with a mode, `CPERSONA_EMBEDDING_MODE=http`; without one there are no
embeddings at all, and `vectors` in `GET /api/v1/state` says so. The rest of this page
is about a server you run yourself.

## The contract

CPersona is embedding-server-agnostic. Point `CPERSONA_EMBEDDING_URL` at any
HTTP endpoint that implements this:

```
POST /embed
Request:  { "texts": ["string", ...] }        # non-empty array
Response: { "embeddings": [[float, ...], ...], "dimensions": <int> }
```

CPersona reads **`embeddings`** and nothing else. `dimensions` comes from the
reference server and is ignored by the client, so a backend that omits it
still works. CPersona sends at most **64 texts per request** (when it
builds a record's sentence blocks; 32 elsewhere), and the reference server
accepts up to 100. Batch limits in that range are nothing you
need to plan around.

Three requirements are easy to miss. Each one degrades ranking silently:

- **Embeddings MUST be L2-normalized.** CPersona computes similarity as a raw
  dot product, so a backend returning unnormalized vectors biases ranking by
  vector magnitude. Every supported backend (the client's `api` mode and all
  CEmbedding providers) already normalizes.
- **The contract is role-less.** Queries and documents go through the same
  call, with no instruction prefix. Prompt-prefix models (e5-style, prompted
  bge) underperform here. Symmetric or retrieval-merged models (jina-v5-nano,
  bge-m3, MiniLM) are the intended fit.
- **Swapping models behind one URL invalidates the corpus.** The `/embed`
  contract carries no model identity. A backend that also answers
  `GET /capabilities` (CEmbedding 0.9.0 and later) names itself with a
  fingerprint, and from 2.6.3 every stored vector is labelled with it, so
  `check_health` counts the vectors a different model wrote
  (`embedding_model_mismatch`). Without that report, from an older or another
  backend, CPersona can tell a swap only by embedding *dimension*, and a swap
  to a different model of the same dimension is undetectable. Vectors stored
  before 2.6.3 carry no label and are never counted.

  Detecting a swap does not repair it. `check_health(fix=true)` re-embeds rows
  whose blob is NULL, and the dimension check only NULLs blobs of the wrong
  *length*. After a same-dimension swap every blob is the expected size, so
  nothing is NULLed and nothing is re-embedded. No tool force-re-embeds a row
  that already has a blob. Until the corpus is rebuilt,
  `CPERSONA_EMBEDDING_MODEL_MODE=reject` stops comparing the old vectors with
  queries; those rows are then found only by keyword.

  To recover, rebuild the corpus: `delete_agent_data`, then re-`store` as in
  the [rebuild pattern](importing.md#corpus-indexing-and-sync-patterns), then
  run `calibrate_threshold`.

## The reference server

[CEmbedding](https://github.com/Cloto-dev/CEmbedding) (MIT) runs bge-m3
on-device (CPU) and exposes exactly this endpoint:

```bash
# Download the model into ./data/models
uvx --from "cembedding[onnx]" cembedding-download-model --model bge-m3

# Run the server (it reads ./data/models from the current directory)
EMBEDDING_PROVIDER=onnx_bge_m3 uvx --from "cembedding[onnx]" cembedding
```

Or put it on your PATH with `pip install "cembedding[onnx]"` and run
`cembedding-download-model --model bge-m3`, then
`EMBEDDING_PROVIDER=onnx_bge_m3 cembedding`. From a source checkout the same two
steps are `python -m cembedding.download_model --model bge-m3` and
`EMBEDDING_PROVIDER=onnx_bge_m3 python -m cembedding`. Name the provider every
time: a server started without it serves a different model from the one just
downloaded.

`onnx_bge_m3` loads the int8 ONNX conversion of bge-m3
([Xenova/bge-m3](https://huggingface.co/Xenova/bge-m3), about 550 MB, 1024
dimensions). On Apple Silicon, `mlx_bge_m3` and `auto_bge_m3` run bge-m3 through
MLX at fp16, which is faster; their vectors differ from the ONNX ones, so keep
one store on one of the two.

ONNX Runtime sends usage data to Microsoft by default
([its privacy page](https://github.com/microsoft/onnxruntime/blob/main/docs/Privacy.md)).
To turn that off, set `ORT_DISABLE_TELEMETRY=1` in the server's environment. This
repository's `compose.yaml` has it set.

Either way you should see
`HTTP embedding endpoint started on http://127.0.0.1:8401/embed`. Verify it
before wiring CPersona to it:

```bash
curl -s http://127.0.0.1:8401/embed \
  -H 'content-type: application/json' \
  -d '{"texts":["hello world"]}' | head -c 200
```

CPersona only needs the URL. But **how you supervise the reference server
matters**, and the obvious way does not work.

It is an MCP server, not a plain HTTP process. On its default transport it
runs an MCP session on stdio in the foreground and serves the REST `/embed`
endpoint from a background task. **Its lifetime is therefore bound to stdin**:
at EOF the session ends and the `finally` clause cancels the HTTP task.

A service manager starts things with stdin on `/dev/null`. Started that way,
the server binds the port, logs `HTTP embedding endpoint started`, and exits
**in the same second with status 0**. The supervisor sees a clean exit, and
CPersona is left pointed at a URL nothing answers.

Give it a stdin that stays open. Under a service manager, run it through
something that holds the pipe: `ExecStart=/bin/sh -c 'sleep infinity |
cembedding'`. In a terminal, the terminal already does this.

`EMBEDDING_TRANSPORT=streamable-http` does not read stdin, so it supervises
cleanly. But it serves the MCP endpoint **instead of** REST `/embed`, so it is
not an option for CPersona's `http` mode, which posts to `/embed`.

## A server on another machine { #another-machine }

CPersona can use an embedding server that runs on another machine. Give that server
a token, and give CPersona the same token as its key:

```bash
# On the other machine. A long random token: openssl rand -hex 32
CEMBEDDING_AUTH_TOKEN=<token> EMBEDDING_PROVIDER=onnx_bge_m3 cembedding

# In CPersona's settings
CPERSONA_EMBEDDING_MODE=http
CPERSONA_EMBEDDING_URL=https://embed.example/embed
CPERSONA_EMBEDDING_API_KEY=<token>
```

CPersona sends the key as `Authorization: Bearer <key>` with every request to that
server, the vector index routes of `CPERSONA_VECTOR_SEARCH_MODE=remote` included. It
follows no redirect, so the URL has to be the final one. Up to 2.7.0b1 the `http` mode
sent no key, and a server that asked for one answered `401`.

- **The key goes in `CPERSONA_EMBEDDING_API_KEY`.** The generic `EMBEDDING_API_KEY`
  is not sent in the `http` mode: it often holds the key of an outside provider, which
  is not to reach another server. A server that answers `401` was sent no key or
  another one. To keep the key out of the settings, put it in a file that only you can
  read and name the file in `CPERSONA_EMBEDDING_API_KEY_FILE` instead
  ([Configuration](configuration.md)).
- **Use `https` outside a trusted network.** Each request carries the text of memories
  and searches, and the key. Put a reverse proxy with a certificate, or an encrypted
  tunnel, in front of the server and leave the server itself on its own `127.0.0.1`.
  Over `http` to a host other than this machine (`localhost`, a loopback address,
  `0.0.0.0`), CPersona sends its requests all the same, warns once in its log as it
  starts, and `check_health` reports `embedding_backend_unencrypted`. In the `api` mode
  the server of `CPERSONA_VECTOR_SEARCH_MODE=remote` counts as well as the endpoint. It
  decides from the URL alone, so the name of a container on the same machine, as in this
  repository's `compose.yaml`, counts as another host; there the finding needs no action.
- **A proxy set in the environment** (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`) or in
  the system is used for a server on another machine, and over `http` it can read the
  requests. A server on this machine is always asked directly.
- **On a trusted network without a reverse proxy**, `EMBEDDING_HTTP_HOST=0.0.0.0` makes
  CEmbedding listen on the network instead of on its own machine only.

`GET /api/v1/state` says under `vectors.remote` whether the embeddings are computed on
another machine. CPersona does not start, stop or update a server you run yourself, on
this machine or another.

## Which model { #which-model }

bge-m3 is the recommended model: it is MIT-licensed and multilingual. Up to
2.6.16 these pages recommended jina-v5-nano, whose license
([CC BY-NC 4.0](https://huggingface.co/jinaai/jina-embeddings-v5-text-nano-retrieval))
does not allow commercial use. The change is about the license; no accuracy
difference between the two is claimed.

On a small machine, all-MiniLM-L6-v2 (`--model miniml`,
`EMBEDDING_PROVIDER=onnx_miniml`; Apache 2.0, 384 dimensions) is much smaller,
but it is an English-only model.

CPersona calibrates its recall thresholds per store, against the model you
connect, and recalibrates at startup when the stored vectors' dimension changes.
Any other server satisfying the contract works. Models with published
measurements are listed in
[`benchmarks/`](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/README.md).

## Moving a store from jina-v5-nano { #moving-from-jina }

jina-v5-nano's vectors (768 dimensions) cannot be compared with bge-m3's (1024).
Nothing switches on its own: a store keeps using whatever server its URL names.
To move one:

1. Start the bge-m3 server as above, point `CPERSONA_EMBEDDING_URL` at it, and
   restart CPersona.
2. Run `check_health(fix=true)`. It reports `embedding_dimension_mismatch`,
   clears the 768-dimension vectors, and re-embeds those rows with bge-m3, up to
   `CPERSONA_REEMBED_ROW_CAP` (5,000) rows per table per run. The finding's
   `remaining` is how many rows are still without a vector. A running server
   fills those in the background, a bounded run at a time; from the checkup
   command, or with the task queue off, run it again until `remaining` is 0.
3. Run `calibrate_threshold`.

Until a row is re-embedded, recall reaches it by keyword search only.
