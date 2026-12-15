"""A page holding its session in the tab proves its server before each request.

Such a session has no https to prove the server, and when the server stops (the
local service stops when it has not been used for a while) another program may
listen at its port; the tab, left open, would send it what it asks next. These
tests run the page's own code (from ``const subtle`` to its end marker) in node,
with node's Web Crypto, against a stubbed server, and pin that:

- each request waits for a proof of the key the server gave at sign-in;
- a server that cannot prove it is sent nothing more, and the page drops the
  session and the tabs it kept;
- the proof the page checks is the one the server makes (the same bytes);
- what the page keeps in the tab is sealed, and opens only with that key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import shutil
import subprocess

import pytest

from cpersona.dashboard import web

SCRIPT = web._static("app.js").decode()
START = "const subtle = "
END = "// End of the tab-held session's check of its server."

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

RUNNER = r"""
const vm = require("vm");
const nodeCrypto = require("crypto");
const [block, cfgJson, scenario] = process.argv.slice(1);
const replaced = [];
const cfg = JSON.parse(cfgJson);
const asked = [];
const store = Object.assign({}, cfg.stored || {});
let proofs = 0;
const answer = (status, body) => ({
  status, ok: status >= 200 && status < 300, headers: { get: () => null },
  json: async () => body, text: async () => JSON.stringify(body),
});
function proofOf(key, nonce) {
  return nodeCrypto.createHmac("sha256", key)
    .update(Buffer.concat([Buffer.from("cpersona-dashboard-proof-v1\0"), Buffer.from(nonce)])).digest("base64url");
}
async function fetch(url, init) {
  asked.push({ url: String(url), auth: (init && init.headers && init.headers.Authorization) || "" });
  const u = new URL(String(url), "http://page.localhost/dashboard/");
  if (u.pathname.endsWith("/api/key")) {
    if (cfg.key_answer === "expired") return answer(401, { error: "expired" });
    if (cfg.key_answer === "unusable") return answer(200, { key: "", kid: "kid-1" });
    return answer(200, cfg.key_answer === "none" ? {} : { key: cfg.key, kid: cfg.kid || "kid-1" });
  }
  if (u.pathname.endsWith("/api/proof")) {
    proofs += 1;
    const mode = (cfg.proofs || [])[proofs - 1] || "right";
    if (mode === "down") throw new TypeError("Failed to fetch");
    if (mode === "fixed") return answer(200, { proof: cfg.fixed_proof });
    // A proof under the key the page was given, for the id it was given with.
    const right = mode !== "wrong" && u.searchParams.get("k") === (cfg.kid || "kid-1");
    const key = right ? Buffer.from(cfg.key, "base64url") : Buffer.alloc(32, 7);
    return answer(200, { proof: proofOf(key, u.searchParams.get("n")) });
  }
  return answer(200, { ok: true });
}
const sessionStorage = {
  getItem: k => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: k => { delete store[k]; },
};
let crypto = globalThis.crypto;
if (cfg.no_crypto) crypto = undefined;
else if (cfg.fixed_nonce !== undefined) crypto = { subtle: globalThis.crypto.subtle, getRandomValues: a => a.fill(cfg.fixed_nonce) };
const ctx = {
  fetch, sessionStorage, crypto, URL, URLSearchParams, TextEncoder, TextDecoder, btoa, atob,
  Uint8Array, JSON, Promise, Error, TypeError, String, Object, Array,
  token: cfg.token === undefined ? "tab-token" : cfg.token,
  location: { pathname: "/dashboard/", hash: cfg.hash || "" },
  history: { replaceState: (s, title, url) => replaced.push(url) },
  state: { view: "memories", path: ["secret-agent"], q: "private words", month: "", id: 0, kind: "", around: 0, cluster: 0, entity: 0 },
  overviewData: { db: "private-store.db" }, tabs: [{ hist: [{ view: "memories", q: "private words" }], pos: 0 }], active: 0,
  signin: k => "message:" + k,
};
ctx.authed = () => (ctx.token ? { headers: { Authorization: "Bearer " + ctx.token } } : {});
ctx.renewed = r => r;
vm.createContext(ctx);
const run = vm.runInContext(block + "\n;(async () => {" + scenario + "\n})()", ctx);
run.then(out => process.stdout.write(JSON.stringify({ out, asked, store, replaced })),
  e => process.stdout.write(JSON.stringify({ thrown: String(e), asked, store, replaced })));
"""

KEY = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
STORED = {"cp.token": "tab-token", "cp.tabs": "{}"}


def _function(opening: str) -> str:
    """A function of the page's, from ``opening`` to its closing brace."""
    start = SCRIPT.index(opening)
    return SCRIPT[start : SCRIPT.index("\n}\n", start) + 3]


# What the page keeps of where it is: in the address, and in the tab's storage.
KEEPING = _function("function saveHash() {") + _function("let sealing = ")


def _run(scenario: str, **cfg) -> dict:
    start = SCRIPT.index(START)
    block = SCRIPT[start : SCRIPT.index(END, start)] + "\n" + KEEPING
    cfg.setdefault("key", KEY)
    done = subprocess.run(
        ["node", "-e", RUNNER, block, json.dumps(cfg), scenario], capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(done.stdout)


def _paths(out: dict) -> list[str]:
    return [a["url"].split("?")[0] for a in out["asked"]]


def test_each_request_waits_for_its_server_to_prove_the_key():
    out = _run('await send("api/overview"); await send("api/tree"); return "sent";')
    assert out["out"] == "sent"
    assert _paths(out) == ["api/key", "api/proof", "api/overview", "api/proof", "api/tree"]
    # The key is asked for once a page load, with the session; a proof is asked
    # for without it, so a program at the address is sent nothing before it.
    for a in out["asked"]:
        assert a["auth"] == ("" if a["url"].startswith("api/proof") else "Bearer tab-token"), a


@pytest.mark.parametrize(
    "server",
    [
        {"proofs": ["wrong"]},  # another program, which never had the key
        {"proofs": ["down"]},  # nothing answers: the server has stopped
        {"key_answer": "none"},  # no key to prove with
        {"key_answer": "unusable"},  # a key Web Crypto refuses
        {"no_crypto": True},  # a page that cannot check the proof
    ],
    ids=["wrong-proof", "server-gone", "no-key", "unusable-key", "no-web-crypto"],
)
def test_a_page_that_cannot_prove_its_server_sends_nothing_more(server):
    scenario = (
        'const seen = [];'
        'for (const path of ["api/search?q=private+words", "api/tree"]) {'
        '  try { await send(path); seen.push("sent"); } catch (e) { seen.push(e.message); }'
        '}'
        'return seen;'
    )
    out = _run(scenario, stored=STORED, **server)
    assert out["out"] == ["message:notProven", "message:notProven"]
    # Neither request reached the program, and the second asked it nothing at all.
    assert "api/search" not in _paths(out) and "api/tree" not in _paths(out)
    assert len(out["asked"]) <= 2
    # The session and the tabs the page kept are dropped, and the key is asked for once.
    assert "cp.token" not in out["store"] and "cp.tabs" not in out["store"]
    assert _paths(out).count("api/key") <= 1


def test_a_server_that_proved_itself_once_is_asked_again_before_the_next_request():
    scenario = (
        'await send("api/overview");'
        'try { await send("api/search?q=private+words"); return "sent"; } catch (e) { return e.message; }'
    )
    out = _run(scenario, proofs=["right", "wrong"], stored=STORED)
    assert out["out"] == "message:notProven"
    assert _paths(out) == ["api/key", "api/proof", "api/overview", "api/proof"]


def test_a_page_refused_its_key_never_asks_for_one_again():
    # A session that has ended is told so, and the page stops there: asking again
    # later could take a key from a program that took the address since.
    scenario = (
        'const seen = [];'
        'for (const path of ["api/overview", "api/search?q=private+words"]) {'
        '  try { await send(path); seen.push("sent"); } catch (e) { seen.push(e.message); }'
        '}'
        'return seen;'
    )
    out = _run(scenario, key_answer="expired", stored=STORED)
    assert out["out"] == ["message:noToken", "message:noToken"]
    assert _paths(out) == ["api/key"]
    assert "cp.token" not in out["store"] and "cp.tabs" not in out["store"]


def test_the_page_names_its_key_in_each_proof_request():
    # The server proves the key it gave under that key's id; the stub answers
    # rightly only for the id it gave.
    out = _run('try { await send("api/overview"); return "sent"; } catch (e) { return e.message; }', kid="kid-2")
    assert out["out"] == "sent"
    assert any("k=kid-2" in a["url"] for a in out["asked"])


def test_requests_started_together_share_one_proof():
    out = _run('await Promise.all([send("api/overview"), send("api/recalls"), send("api/graph")]); return "sent";')
    assert out["out"] == "sent"
    paths = _paths(out)
    assert paths[:2] == ["api/key", "api/proof"] and sorted(paths[2:]) == ["api/graph", "api/overview", "api/recalls"]


def test_a_cookie_session_is_not_asked_to_prove_its_https_server():
    out = _run('await send("api/overview"); return "sent";', token="")
    assert out["out"] == "sent" and _paths(out) == ["api/overview"]


@pytest.mark.parametrize("same_server", [True, False], ids=["this-server", "another-server"])
def test_the_page_checks_the_proof_the_server_makes(same_server):
    # The server's proof (web.PageKey) and the page's check must use the same
    # bytes: a nonce the page will choose, answered by the server's own code.
    server, other = web.PageKey(), web.PageKey()
    given = server.given("a-client")
    nonce = base64.urlsafe_b64encode(bytes([5] * 24)).decode().rstrip("=")
    proof = (server if same_server else other).proof(given["kid"], nonce)
    out = _run(
        'try { await send("api/overview"); return "sent"; } catch (e) { return e.message; }',
        key=given["key"],
        kid=given["kid"],
        proofs=["fixed"],
        fixed_proof=proof,
        fixed_nonce=5,
    )
    assert out["out"] == ("sent" if same_server else "message:notProven")


def test_what_the_page_keeps_is_sealed_and_opens_only_with_its_servers_key():
    kept = json.dumps({"db": "private-store.db", "tabs": [{"hist": [{"q": "private words", "path": ["secret-agent"]}]}]})
    out = _run(f'await send("api/overview"); const s = await seal({json.dumps(kept)}); return [s, await unseal(s)];')
    sealed, opened = out["out"]
    assert opened == kept
    for name in ("private", "secret", "words"):
        assert name not in sealed
    # A page given another key (a later start, or another program) cannot open it.
    other = base64.urlsafe_b64encode(bytes([9] * 32)).decode().rstrip("=")
    out = _run(f'await send("api/overview"); return await unseal({json.dumps(sealed)});', key=other)
    assert "out" not in out and "OperationError" in out["thrown"]


def test_a_session_held_in_the_tab_leaves_no_place_in_the_address():
    # A link's code and place, or a token after #t=, are taken out as the page
    # starts, and no place is written back as the page moves.
    out = _run('saveHash(); return "kept";', hash="#t=tab-token&view=memories&q=private+words")
    assert out["replaced"] == ["/dashboard/"]
    # A cookie session keeps its place in the address as before.
    out = _run('saveHash(); return "kept";', token="")
    assert len(out["replaced"]) == 1 and "q=private+words" in out["replaced"][0]


def test_the_tabs_a_session_held_in_the_tab_keeps_are_sealed():
    out = _run('await send("api/overview"); saveTabs(); await sealing; return sessionStorage.getItem("cp.tabs");')
    kept = out["out"]
    assert kept and all(name not in kept for name in ("private", "memories", "secret"))
    assert set(json.loads(kept)) == {"iv", "data"}
    # A cookie session keeps them as they are.
    out = _run('saveTabs(); return sessionStorage.getItem("cp.tabs");', token="")
    assert json.loads(out["out"])["db"] == "private-store.db"


def test_no_proof_is_the_key_that_seals_a_pages_tabs():
    # The proof route answers without a session, so anyone on the machine can ask
    # it while the server runs. What it signs is labelled: no nonce makes it give
    # out the key the page derives to seal its tabs, which that program could
    # otherwise use once it holds the address and serves a page there.
    label = "cpersona-dashboard-seal-v1"
    assert f'utf8.encode("{label}")' in SCRIPT  # the label the page derives the seal key with
    page = web.PageKey()
    given = page.given()
    key = base64.urlsafe_b64decode(given["key"] + "=" * (-len(given["key"]) % 4))
    seal = base64.urlsafe_b64encode(hmac.new(key, label.encode(), hashlib.sha256).digest()).decode().rstrip("=")
    assert page.proof(given["kid"], label) != seal
