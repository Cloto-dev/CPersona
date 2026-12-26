"""``cpersona embedding``: the agreement to fetch the embedding model, the fetch
(pinned, checked, continued after a cut), the model's state and its removal,
against a loopback server that stands in for the model host."""

import hashlib
import io
import json
import os
import re
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cpersona import embedding_model as em
from cpersona import entry

# The tests damage a file by its first byte, which a random one could be already.
CONTENT = {
    "model.onnx": b"\1" + os.urandom(299_999),
    "tokenizer.json": b'{"model": "test"}' * 1000,
    "sentencepiece.bpe.model": b"\1" + os.urandom(4_999),
}
PATHS = {"model.onnx": "onnx/model_int8.onnx", "tokenizer.json": "tokenizer.json", "sentencepiece.bpe.model": "sp.model"}
REVISION = "0123456789abcdef0123456789abcdef01234567"


class Host:
    """What the loopback model host serves, and what it was asked."""

    def __init__(self):
        self.files = {}  # repository path -> bytes
        self.requests = []  # (path, Range header)
        self.cut_after = {}  # path -> bytes sent before the connection drops, once
        self.ignore_range = False
        self.redirect_to = None  # a base URL every file is sent on to
        self.status = {}  # path -> an error status to answer
        self.short = {}  # path -> bytes sent, as if the file ended there, once
        self.partial_unasked = False  # answer 206 to a request with no range


def _handler(host: Host):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            asked = self.headers.get("Range")
            host.requests.append((self.path, asked))
            prefix = f"/test/model/resolve/{REVISION}/"
            if self.path.startswith(prefix) and host.redirect_to:
                self.send_response(302)
                self.send_header("Location", host.redirect_to + "/cdn/" + self.path[len(prefix) :])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            path = self.path[len(prefix) :] if self.path.startswith(prefix) else self.path.removeprefix("/cdn/")
            if path in host.status or path not in host.files:
                self.send_response(host.status.get(path, 404))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = host.files[path]
            start = 0
            if host.partial_unasked and not asked:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 10-{len(body) - 1}/{len(body)}")
                self.send_header("Content-Length", str(len(body) - 10))
                self.end_headers()
                self.wfile.write(body[10:])
                return
            match = re.fullmatch(r"bytes=(\d+)-", asked or "")
            if match and not host.ignore_range:
                start = int(match.group(1))
                if start >= len(body):
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            else:
                self.send_response(200)
            rest = body[start:]
            if path in host.short:
                rest = rest[: host.short.pop(path)]
            self.send_header("Content-Length", str(len(rest)))
            self.end_headers()
            cut = host.cut_after.pop(path, None)
            if cut is not None:
                self.wfile.write(rest[:cut])
                self.wfile.flush()
                self.close_connection = True
                return
            self.wfile.write(rest)

    return Handler


@pytest.fixture
def host():
    h = Host()
    h.files = {PATHS[name]: data for name, data in CONTENT.items()}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(h))
    h.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield h
    server.shutdown()
    server.server_close()


@pytest.fixture
def model(monkeypatch, tmp_path, host):
    """The model's files in a directory of this test's, pinned to the host's files."""
    monkeypatch.setattr(em, "DEFAULT_DIR", str(tmp_path / ".cembedding"))
    monkeypatch.setattr(em, "SOURCE", f"http://127.0.0.1:{host.port}")
    monkeypatch.setattr(em, "REPOSITORY", "test/model")
    monkeypatch.setattr(em, "REVISION", REVISION)
    monkeypatch.setattr(
        em,
        "FILES",
        tuple(
            em.ModelFile(name, PATHS[name], len(data), hashlib.sha256(data).hexdigest())
            for name, data in CONTENT.items()
        ),
    )
    return tmp_path


def _placed(name: str) -> bytes:
    with open(os.path.join(em.model_dir(), name), "rb") as fh:
        return fh.read()


def _quiet(*_):
    pass


# --- the pinned files -------------------------------------------------------------


def test_the_pin_is_the_one_the_model_host_lists_for_the_revision():
    # Each size and SHA-256 is the LFS object the host's API lists for this revision
    # (/api/models/Xenova/bge-m3/tree/<revision>); the two small files were also fetched
    # and hashed. A new pin is read the same way and changes both places.
    assert em.REVISION == "4de13258303883538bd53b696b452bf8099f0858"
    assert [(f.name, f.path, f.size, f.sha256) for f in em.FILES] == [
        (
            "model.onnx",
            "onnx/model_int8.onnx",
            568_456_694,
            "a206e10e995aa2a833924bcd725ba5dd6c3425cd34bac3cf2b5677cd2a1c51d6",
        ),
        (
            "tokenizer.json",
            "tokenizer.json",
            17_082_821,
            "6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790",
        ),
        (
            "sentencepiece.bpe.model",
            "sentencepiece.bpe.model",
            5_069_051,
            "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865",
        ),
    ]
    assert em.url(em.FILES[0]) == (
        f"https://huggingface.co/Xenova/bge-m3/resolve/{em.REVISION}/onnx/model_int8.onnx"
    )


def test_sizes_are_shown_in_whole_mebibytes():
    assert em._mib(em.total_size()) == "563 MiB"
    assert em._mib(7 << 18) == "2 MiB"  # 1.75 MiB rounds up
    assert em._mib(1 << 20) == "1 MiB"


def test_only_a_file_of_the_pinned_size_and_digest_is_complete(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"abc")
    digest = hashlib.sha256(b"abc").hexdigest()
    assert em._complete(str(path), em.ModelFile("f", "f", 3, digest)) is True
    for other in ("0" * 64, "f" * 64):
        assert em._complete(str(path), em.ModelFile("f", "f", 3, other)) is False
    assert em._complete(str(tmp_path / "absent"), em.ModelFile("f", "f", 3, digest)) is False


def test_a_file_of_another_size_is_not_read_to_check_it(tmp_path, monkeypatch):
    # A part of 100 MB is not hashed to learn that it is not the 568 MB file.
    f = em.ModelFile("f", "f", 10, "0" * 64)
    read = []
    monkeypatch.setattr(em, "_digest", lambda path: read.append(path) or f.sha256)
    for size in (9, 11):
        (tmp_path / str(size)).write_bytes(b"x" * size)
        assert em._complete(str(tmp_path / str(size)), f) is False
    assert read == []


# --- installing -------------------------------------------------------------------


def test_install_fetches_each_file_and_records_the_agreement(model, host):
    said = []
    em.install(say=said.append)
    assert not [line for line in said if "continuing" in line]
    for name, data in CONTENT.items():
        assert _placed(name) == data
    record = json.load(open(em.record_path(), encoding="utf-8"))
    # The record's layout is read by other programs that start the service.
    assert record["format"] == 1
    assert record["revision"] == REVISION and record["model"] == em.MODEL and record["fetched"] == "downloaded"
    assert record["files"] == {f.name: {"size": f.size, "sha256": f.sha256} for f in em.FILES}
    assert em.status(verify=True)["state"] == "ready"
    assert not [n for n in os.listdir(em.model_dir()) if n.endswith(".part")]
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(em.model_dir()).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(em.record_path()).st_mode) == 0o600
    # Files in place are not fetched again.
    host.requests.clear()
    em.install(say=_quiet)
    assert host.requests == []


def test_a_cut_fetch_is_kept_and_continued_from_where_it_stopped(model, host):
    host.redirect_to = f"http://localhost:{host.port}"  # the files come from another host
    host.cut_after["onnx/model_int8.onnx"] = 100_000
    with pytest.raises(em.InstallError) as cut:
        em.install(say=_quiet)
    # The host named is the one that failed, and nothing reads as agreed to.
    assert "from localhost failed" in str(cut.value) and "continues from it" in str(cut.value)
    assert os.path.getsize(os.path.join(em.model_dir(), "model.onnx.part")) == 100_000
    assert em.status()["state"] == "absent"
    host.requests.clear()
    said = []
    em.install(say=said.append)
    assert "  continuing model.onnx from 0 MiB" in said
    assert ("/cdn/onnx/model_int8.onnx", "bytes=100000-") in host.requests
    assert _placed("model.onnx") == CONTENT["model.onnx"] and em.status(verify=True)["state"] == "ready"


def test_a_host_that_ignores_the_range_sends_the_whole_file_again(model, host):
    host.cut_after["onnx/model_int8.onnx"] = 100_000
    with pytest.raises(em.InstallError):
        em.install(say=_quiet)
    host.ignore_range = True
    em.install(say=_quiet)
    assert _placed("model.onnx") == CONTENT["model.onnx"]


def test_a_part_longer_than_the_file_is_started_over(model, host):
    os.makedirs(em.model_dir())
    with open(os.path.join(em.model_dir(), "model.onnx.part"), "wb") as fh:
        fh.write(b"x" * (len(CONTENT["model.onnx"]) + 1))
    em.install(say=_quiet)
    assert _placed("model.onnx") == CONTENT["model.onnx"]
    assert (f"/test/model/resolve/{REVISION}/onnx/model_int8.onnx", None) in host.requests


def test_a_whole_part_left_by_a_stopped_install_is_put_in_place(model, host):
    # Fetched to the end, then stopped before it was moved: nothing is asked for it.
    os.makedirs(em.model_dir())
    with open(os.path.join(em.model_dir(), "model.onnx.part"), "wb") as fh:
        fh.write(CONTENT["model.onnx"])
    em.install(say=_quiet)
    assert [p for p, _ in host.requests if p.endswith("model_int8.onnx")] == []
    assert _placed("model.onnx") == CONTENT["model.onnx"]


def test_a_part_as_long_as_the_file_but_wrong_is_fetched_again_whole(model, host):
    os.makedirs(em.model_dir())
    with open(os.path.join(em.model_dir(), "model.onnx.part"), "wb") as fh:
        fh.write(b"w" * len(CONTENT["model.onnx"]))
    em.install(say=_quiet)
    assert (f"/test/model/resolve/{REVISION}/onnx/model_int8.onnx", None) in host.requests
    assert _placed("model.onnx") == CONTENT["model.onnx"]


def test_the_fetch_uses_the_users_proxy_and_certificate_settings(model, monkeypatch):
    import httpx

    made = []

    class Client(httpx.Client):
        def __init__(self, **kwargs):
            made.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(httpx, "Client", Client)
    em.install(say=_quiet)
    assert made and made[0]["trust_env"] is True and made[0]["follow_redirects"] is True
    # Thirty seconds to connect, and two minutes for a read on a slow link.
    assert made[0]["timeout"] == httpx.Timeout(30.0, read=120.0)


def test_an_error_before_any_request_names_the_model_host(model):
    import httpx

    class Client:
        def stream(self, *args, **kwargs):
            raise httpx.TransportError("no route")  # raised with no request attached

    with pytest.raises(em.InstallError, match=r"from 127\.0\.0\.1 failed: TransportError: no route"):
        em.install(say=_quiet, client=Client())


def test_a_body_that_ends_early_is_kept_and_continued(model, host):
    # A proxy that ends the file early, with a length that matches what it sent.
    host.short["onnx/model_int8.onnx"] = 120_000
    with pytest.raises(em.InstallError, match="stopped at"):
        em.install(say=_quiet)
    assert os.path.getsize(os.path.join(em.model_dir(), "model.onnx.part")) == 120_000
    em.install(say=_quiet)
    assert (f"/test/model/resolve/{REVISION}/onnx/model_int8.onnx", "bytes=120000-") in host.requests
    assert _placed("model.onnx") == CONTENT["model.onnx"]


def test_part_of_a_file_sent_unasked_is_refused(model, host):
    host.partial_unasked = True
    with pytest.raises(em.InstallError, match=r"127.0.0.1 answered HTTP 206"):
        em.install(say=_quiet)


def test_install_fetches_again_a_placed_file_that_is_damaged(model, host):
    em.install(say=_quiet)
    with open(os.path.join(em.model_dir(), "tokenizer.json"), "r+b") as fh:
        fh.write(b"#")
    host.requests.clear()
    em.install(say=_quiet)
    assert [p for p, _ in host.requests] == [f"/test/model/resolve/{REVISION}/tokenizer.json"]
    assert em.status(verify=True)["state"] == "ready"


def test_a_file_that_does_not_match_its_digest_is_not_put_in_place(model, host):
    host.files["tokenizer.json"] = b"y" * len(CONTENT["tokenizer.json"])
    with pytest.raises(em.InstallError, match="did not match its SHA-256") as wrong:
        em.install(say=_quiet)
    assert f"({em.FILES[1].sha256[:12]}…); it was deleted" in str(wrong.value)
    names = os.listdir(em.model_dir())
    assert "tokenizer.json" not in names and "tokenizer.json.part" not in names
    assert em.RECORD not in names and em.status()["state"] == "absent"


def test_an_error_status_names_the_host_that_answered_it(model, host):
    host.redirect_to = f"http://localhost:{host.port}"
    host.status["sp.model"] = 503
    with pytest.raises(em.InstallError, match=r"localhost answered HTTP 503 for sp.model") as refused:
        em.install(say=_quiet)
    assert str(refused.value).endswith(f"of test/model at {REVISION[:12]}")


def test_a_body_longer_than_the_file_is_deleted_not_continued(model, host):
    host.files["sp.model"] = CONTENT["sentencepiece.bpe.model"] + b"more"
    with pytest.raises(em.InstallError, match="did not match its SHA-256"):
        em.install(say=_quiet)
    assert "sentencepiece.bpe.model.part" not in os.listdir(em.model_dir())


def test_install_copies_and_checks_files_from_a_directory(model, host, tmp_path):
    source = tmp_path / "elsewhere"
    (source / "onnx").mkdir(parents=True)
    (source / "onnx" / "model_int8.onnx").write_bytes(CONTENT["model.onnx"])  # the repository's layout
    (source / "tokenizer.json").write_bytes(CONTENT["tokenizer.json"])  # the model directory's
    (source / "sentencepiece.bpe.model").write_bytes(CONTENT["sentencepiece.bpe.model"])
    em.install(source_dir=str(source), say=_quiet)
    assert host.requests == [] and em.status(verify=True)["state"] == "ready"
    assert json.load(open(em.record_path(), encoding="utf-8"))["fetched"] == "copied"


def test_a_wrong_or_missing_file_in_the_directory_is_not_put_in_place(model, host, tmp_path):
    source = tmp_path / "elsewhere"
    source.mkdir()
    for name, data in CONTENT.items():
        (source / name).write_bytes(data)
    (source / "model.onnx").write_bytes(b"z" * len(CONTENT["model.onnx"]))
    with pytest.raises(em.InstallError, match="did not match"):
        em.install(source_dir=str(source), say=_quiet)
    assert em.status()["state"] == "absent"
    (source / "model.onnx").unlink()
    with pytest.raises(em.InstallError, match="model.onnx is not in"):
        em.install(source_dir=str(source), say=_quiet)


# --- state and removal ------------------------------------------------------------


def test_verify_names_every_file_whose_digest_differs_in_either_direction(model, host, monkeypatch):
    em.install(say=_quiet)
    first, second = em.FILES[0], em.FILES[1]
    # One wrong digest sorts before the right one, the other after it: a check that
    # orders digests instead of comparing them would miss one of the two.
    wrong = {first.name: "0" * 64, second.name: "f" * 64}
    assert wrong[first.name] < first.sha256 and wrong[second.name] > second.sha256
    right = {f.name: f.sha256 for f in em.FILES}
    monkeypatch.setattr(em, "_digest", lambda path: wrong.get(os.path.basename(path), right[os.path.basename(path)]))
    assert em.status(verify=True)["damaged"] == [first.name, second.name]


def test_the_state_tells_agreement_from_files(model, host):
    # Files without a record have not been agreed to.
    os.makedirs(em.model_dir())
    for name, data in CONTENT.items():
        with open(os.path.join(em.model_dir(), name), "wb") as fh:
            fh.write(data)
    assert em.status()["state"] == "absent"
    em.install(say=_quiet)
    assert em.status() == {"state": "ready", "model": em.MODEL, "dir": em.model_dir()}
    # A file of the right size and the wrong bytes shows only when the digests are read.
    with open(os.path.join(em.model_dir(), "sentencepiece.bpe.model"), "r+b") as fh:
        fh.write(b"\0")
    assert em.status()["state"] == "ready"
    assert em.status(verify=True) == {**em.status(), "state": "damaged", "damaged": ["sentencepiece.bpe.model"]}
    os.remove(os.path.join(em.model_dir(), "tokenizer.json"))
    assert em.status()["missing"] == ["tokenizer.json"] and em.status()["state"] == "incomplete"
    # A file of another size is as good as missing.
    with open(os.path.join(em.model_dir(), "model.onnx"), "r+b") as fh:
        fh.truncate(10)
    assert em.status()["missing"] == ["model.onnx", "tokenizer.json"]
    with open(os.path.join(em.model_dir(), "sentencepiece.bpe.model"), "ab") as fh:
        fh.write(b"+")
    assert em.status()["missing"] == ["model.onnx", "tokenizer.json", "sentencepiece.bpe.model"]


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.update(revision="0" * 40),
        lambda r: r.update(revision="f" * 40),
        lambda r: r.update(model="bge-m3"),
        lambda r: r.update(model="other"),
        lambda r: r.update(format=0),
        lambda r: r.update(format=2),
        lambda r: r.pop("format"),
        lambda r: r["files"]["model.onnx"].update(sha256="0" * 64),
        lambda r: r["files"].pop("tokenizer.json"),
    ],
)
def test_an_agreement_to_other_files_is_out_of_date(model, host, change):
    em.install(say=_quiet)
    record = json.load(open(em.record_path(), encoding="utf-8"))
    change(record)
    with open(em.record_path(), "w", encoding="utf-8") as fh:
        json.dump(record, fh)
    assert em.status()["state"] == "outdated"


def test_remove_deletes_only_what_install_put_there(model, host):
    em.install(say=_quiet)
    with open(os.path.join(em.model_dir(), "model.onnx.part"), "wb") as fh:
        fh.write(b"p")
    with open(os.path.join(em.model_dir(), "mine.txt"), "w") as fh:
        fh.write("the user's")
    removed = em.remove()
    assert sorted(removed) == sorted([em.RECORD, "model.onnx.part", *CONTENT])
    assert os.listdir(em.model_dir()) == ["mine.txt"] and em.status()["state"] == "absent"
    os.remove(os.path.join(em.model_dir(), "mine.txt"))
    assert em.remove() == [] and not os.path.exists(em.model_dir())


# --- the command ------------------------------------------------------------------


def _run(monkeypatch, capsys, argv, answer=None, tty=None):
    tty = answer is not None if tty is None else tty
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer or ""))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty)
    code = em.main(argv)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_install_asks_first_and_fetches_nothing_unless_agreed(model, host, monkeypatch, capsys):
    code, out, err = _run(monkeypatch, capsys, ["install"])  # no terminal to ask on
    assert code == 2 and "--yes" in err and host.requests == []
    # A "y" piped in is not someone agreeing at a terminal.
    code, _, _ = _run(monkeypatch, capsys, ["install"], answer="y\n", tty=False)
    assert code == 2 and host.requests == []
    assert f"from http://127.0.0.1:{host.port}/test/model at revision {REVISION[:12]}, into" in out
    code, _, _ = _run(monkeypatch, capsys, ["install"], answer="n\n")
    assert code == 2 and host.requests == [] and not os.path.exists(em.model_dir())
    code, out, _ = _run(monkeypatch, capsys, ["install"], answer="y\n")
    assert code == 0 and "in place" in out and em.status()["state"] == "ready"


def test_install_reports_a_failure_and_exits_1(model, host, monkeypatch, capsys):
    host.status["tokenizer.json"] = 404
    code, _, err = _run(monkeypatch, capsys, ["install", "--yes"])
    assert code == 1 and "not in place" in err and "HTTP 404" in err


def test_status_exits_0_only_when_ready(model, host, monkeypatch, capsys):
    code, out, _ = _run(monkeypatch, capsys, ["status"])
    assert code == 1 and "absent" in out
    em.install(say=_quiet)
    code, out, _ = _run(monkeypatch, capsys, ["status", "--json", "--verify"])
    assert code == 0 and json.loads(out)["state"] == "ready"
    os.remove(os.path.join(em.model_dir(), "model.onnx"))
    code, out, _ = _run(monkeypatch, capsys, ["status"])
    assert code == 1 and "incomplete" in out and "missing: model.onnx" in out


@pytest.mark.parametrize(
    ("state", "exit_code"),
    [
        # A state this version does not name, sorting after "ready": still not ready.
        ("verifying", 1),
        # "ready" built at run time, as a state read back from JSON would be: equal, not the same object.
        ("".join(["re", "ady"]), 0),
    ],
)
def test_status_compares_the_state_by_value(state, exit_code, monkeypatch, capsys):
    monkeypatch.setattr(em, "status", lambda verify=False: {"state": state, "model": em.MODEL, "dir": "d"})
    code, _, _ = _run(monkeypatch, capsys, ["status", "--json"])
    assert code == exit_code


def test_an_answer_that_never_comes_is_not_an_agreement(model, host, monkeypatch, capsys):
    code, _, err = _run(monkeypatch, capsys, ["install"], answer="", tty=True)  # input() meets EOF
    assert code == 2 and "Nothing was fetched" in err and host.requests == []


def test_the_command_needs_a_subcommand(capsys):
    with pytest.raises(SystemExit) as ended:
        em.main([])
    assert ended.value.code == 2 and "required" in capsys.readouterr().err


def test_remove_asks_first(model, host, monkeypatch, capsys):
    em.install(say=_quiet)
    code, _, err = _run(monkeypatch, capsys, ["remove"])
    assert code == 2 and "--yes" in err and em.status()["state"] == "ready"
    code, out, _ = _run(monkeypatch, capsys, ["remove", "--yes"])
    assert code == 0 and "Deleted 4 file(s)" in out and em.status()["state"] == "absent"


def test_the_cpersona_command_hands_embedding_to_this_module(monkeypatch):
    seen = []
    monkeypatch.setattr(em, "main", lambda argv: seen.append(argv) or 7)
    monkeypatch.setattr(sys, "argv", ["cpersona", "embedding", "status", "--json"])
    with pytest.raises(SystemExit) as ended:
        entry.run()
    assert ended.value.code == 7 and seen == [["status", "--json"]]
