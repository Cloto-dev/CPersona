"""A small stand-in for CEmbedding's local service, run as a process by the tests.

It keeps the rules a client relies on, written here from the wire format rather than
with the client's own code where that is what a test checks: it holds the liveness
lock for as long as it runs, binds a port of its own, makes a token of its own, writes
both in the record once it listens, answers a proof without the token and everything
else only with it, and removes its record when it is told to end (SIGTERM, or
``POST /api/v1/stop``, after which it takes the start lock as it ends). It ends at once
if it finds the hold when it has its liveness lock.

``~/.cembedding/fake.json`` says how it behaves (its environment is the fixed one a
client starts a service with): ``delay`` seconds before it listens, ``says`` to log an
error and end, ``api``, ``digests``, ``fingerprint``, ``stopping`` to answer 503,
``thinks`` seconds before it says what it runs, ``dies`` to be killed by the first text,
``window`` characters (each is a token) that its embedding window covers,
``old`` for one of a version that does not know the hold, ``deaf`` to go on when asked to stop.
What happens to it is added to ``~/.cembedding/fake.log``, a JSON object per line.
"""

import hashlib
import hmac
import json
import os
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cpersona._vendored_mcp_common import resident

HERE = os.path.join(os.path.expanduser("~"), ".cembedding")
RECORD = os.path.join(HERE, "service.json")
HOLD = os.path.join(HERE, "service.hold")


def note(**what) -> None:
    with open(os.path.join(HERE, "fake.log"), "a") as fh:
        fh.write(json.dumps({"pid": os.getpid(), **what}) + "\n")


def settings() -> dict:
    with open(os.path.join(HERE, "fake.json")) as fh:
        return json.load(fh)


def vector(text: str) -> list[float]:
    raw = [b - 127.5 for b in hashlib.sha256(text.encode()).digest()[:8]]
    norm = sum(x * x for x in raw) ** 0.5
    return [x / norm for x in raw]


def main() -> None:
    held = resident.hold_liveness(os.path.join(HERE, "service.alive"))
    note(event="start", held=held is not None, env=dict(os.environ), argv=sys.argv[1:], cwd=os.getcwd())
    if held is None:
        sys.exit(1)
    how = settings()
    if os.path.lexists(HOLD) and not how.get("old"):
        note(event="held")
        print("2026-12-01 00:00:00,000 [cembedding.service] ERROR: the user keeps it stopped", flush=True)
        sys.exit(1)
    if how.get("says"):
        print(f"2026-12-01 00:00:00,000 [cembedding.service] ERROR: {how['says']}", flush=True)
        sys.exit(1)
    time.sleep(how.get("delay", 0))
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def answer(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length", 0)))

        def served(self) -> bool:
            """Whether the request came through the door: the host, no stop, the token."""
            if self.headers.get("Host") != f"127.0.0.1:{port}":
                self.answer(421, b"{}")
            elif settings().get("stopping"):
                self.answer(503, b'{"stopping": true}')
            elif self.headers.get("Authorization") != f"Bearer {token}":
                note(event="unauthorized", path=self.path)
                self.answer(401, b"{}")
            else:
                return True
            return False

        def do_GET(self):
            if self.served():
                note(event="request", path=self.path)
                time.sleep(settings().get("thinks", 0))
                report = {
                    "identity": {"model": "bge-m3", "digests": settings().get("digests")},
                    "incomplete": [],
                    "fingerprint": settings().get("fingerprint", "1:fake"),
                }
                self.answer(200, json.dumps(report).encode())

        def do_POST(self):
            body = self.body()
            if self.path == "/api/v1/proof" and not settings().get("stopping"):
                key = hmac.new(token.encode(), b"cpersona-proof-key-v1", hashlib.sha256).digest()
                parts = (b"cpersona-service-proof-v1", body, str(port).encode())
                framed = b"".join(len(p).to_bytes(4, "big") + p for p in parts)
                self.answer(200, hmac.new(key, framed, hashlib.sha256).hexdigest().encode())
            elif not self.served():
                pass
            elif self.path == "/api/v1/stop":
                note(event="asked to stop", held=os.path.lexists(HOLD))
                self.answer(200, b"{}")
                if not settings().get("deaf"):
                    threading.Thread(target=end_under_the_lock).start()
            else:
                texts = json.loads(body)["texts"]
                note(event="request", path=self.path, texts=texts)
                if settings().get("dies"):
                    os._exit(137)
                if self.path == "/count_tokens":
                    window = settings().get("window", 8192)
                    report = [
                        {
                            "count": len(t),
                            "window": window,
                            "truncated": len(t) > window,
                            "window_end_char": min(window, len(t)),
                        }
                        for t in texts
                    ]
                    self.answer(200, json.dumps({"token_info": report}).encode())
                    return
                self.answer(200, json.dumps({"embeddings": [vector(t) for t in texts]}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]

    def end(*_):
        resident.withdraw_record(RECORD, token)
        note(event="end")
        os._exit(0)

    def end_under_the_lock():
        with resident.start_lock(os.path.join(HERE, "service.lock"), 60.0):
            end()

    signal.signal(signal.SIGTERM, end)
    resident.write_record(
        RECORD, {"port": port, "pid": os.getpid(), "token": token, "proof": 1, "api": how.get("api", 1), "version": "0"}
    )
    note(event="ready", port=port)
    server.serve_forever()


if __name__ == "__main__":
    main()
