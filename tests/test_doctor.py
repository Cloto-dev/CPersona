"""``cpersona doctor`` (cpersona/doctor.py, cpersona/ai_apps.py): it says how CPersona
is connected on a computer and does nothing else.

What has to hold:

- no token, header, address, host or setting value is printed, in either form, on
  standard output or standard error, from a readable file, a damaged one or a crash;
- nothing is written, started, stopped or locked, and a running service is only asked
  to prove itself, which it does not count as use;
- an entry is taken for CPersona only when it surely is, and what is not sure is told;
- each finding is told when its condition holds and not one step beside it;
- a settings file of any kind and content, on any system, gives an answer.

Every test looks at a home folder of its own.
"""

import builtins
import dataclasses
import itertools
import json
import logging
import os
import socket
import stat
import subprocess
import sys

import httpx
import pytest

from cpersona import __version__, ai_apps, config, doctor, embedding_model, entry, service, update_check
from cpersona._vendored_mcp_common import fileperms, resident, service_proof
from tests.test_local_service import _Listener

CANARY = "CANARYzq7"


class Box:
    """A scratch home folder, the settings in it, and the answer about it."""

    def __init__(self, root):
        self.home = root / "home"
        self.cwd = root / "home" / "work"
        self.cwd.mkdir(parents=True)
        self.places = ai_apps.Places(str(self.home), "linux", str(self.cwd), {"PATH": ""})
        self.db = str(self.home / "m.db")

    def write(self, path, content):
        path = self.home / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def file(self, app):
        found = next(a for a in ai_apps.APPS if a.id == app)
        return os.path.relpath(found.file(self.places), self.home)

    def servers(self, app, servers, **more):
        """Write ``servers`` as the settings of ``app``."""
        found = next(a for a in ai_apps.APPS if a.id == app)
        if found.kind != "toml":
            return self.write(self.file(app), {found.key: servers} | more)
        lines = []
        for name, server in servers.items():
            rows = {k: v for k, v in server.items() if not isinstance(v, dict)}
            lines.append(f"[{found.key}.{json.dumps(name)}]")
            lines += [f"{key} = {json.dumps(value)}" for key, value in rows.items()]
            for table in (k for k, v in server.items() if isinstance(v, dict)):
                lines.append(f"[{found.key}.{json.dumps(name)}.{table}]")
                lines += [f"{json.dumps(k)} = {json.dumps(v)}" for k, v in server[table].items()]
        return self.write(self.file(app), "\n".join([*lines, more.get("toml", "")]))

    def uvx(self, spec="cpersona", db=None, **env):
        env = {"CPERSONA_DB_PATH": db or self.db, "EMBEDDING_MODE": "http", "EMBEDDING_HTTP_URL": "http://127.0.0.1:1/embed"} | env
        return {"command": "uvx", "args": [spec], "env": {k: v for k, v in env.items() if v is not None}}

    def answer(self, **places):
        self.told = doctor.examine(dataclasses.replace(self.places, **places))
        # Every answer can be written in both forms.
        json.dumps(self.told, ensure_ascii=False).encode()
        self.text = doctor.as_text(self.told)
        self.text.encode()
        return self.told

    def codes(self, **places):
        return [row["code"] for row in self.answer(**places)["problems"]]

    def found(self, code):
        rows = [row for row in self.told["problems"] if row["code"] == code]
        assert len(rows) == 1, [row["code"] for row in self.told["problems"]]
        return rows[0]

    def app(self, app):
        return next(row for row in self.told["apps"] if row["id"] == app)

    def entry(self, app="claude-code"):
        (one,) = self.app(app)["entries"]
        return one


def make_ready(monkeypatch):
    monkeypatch.setattr(embedding_model, "FILES", ())
    resident.write_record(embedding_model.record_path(), embedding_model._agreement())


@pytest.fixture
def box(tmp_path, monkeypatch):
    box = Box(tmp_path)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(box.home))
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(box.home / ".cpersona" / "services"))
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(box.home / ".cpersona" / "stores.json"))
    monkeypatch.setenv("PATH", "")
    fileperms.makedirs_private(embedding_model.model_dir())
    make_ready(monkeypatch)
    open(box.db, "w").close()
    return box


def record(box, port, *, env=None, token="t", salt="s", **more):
    """Write the record of a service for ``env``'s store, as one that runs has it."""
    env = env or box.uvx()["env"]
    key = service.service_key(service.store_path(env))
    fileperms.makedirs_private(service.service_dir())
    info = {
        "key": key,
        "store": service.store_path(env),
        "port": port,
        "pid": os.getpid(),
        "token": token,
        "salt": salt,
        "settings": service.settings_digest(service.store_settings(env), salt),
        "version": __version__,  # an older one is replaced, so it refuses nobody
        "proof": service_proof.VERSION,
    }
    service._write_info(key, info | more)
    return key


@pytest.fixture
def listener():
    running = []

    def start(**kwargs):
        running.append(_Listener({"service": "cpersona"}, **kwargs))
        return running[-1]

    yield start
    for one in running:
        one.close()


def run(monkeypatch, capfd, *argv, box=None):
    """``cpersona doctor`` as the command runs it; its exit code and what it wrote."""
    if box is not None:
        monkeypatch.setattr(ai_apps.Places, "here", classmethod(lambda cls: box.places))
    monkeypatch.setattr(sys, "argv", ["cpersona", "doctor", *argv])
    with pytest.raises(SystemExit) as ended:
        entry.run()
    out, err = capfd.readouterr()
    return ended.value.code, out, err


# --- which entry is CPersona -------------------------------------------------------

PLUS = "/home/me/.local/share/dev.cloto.cpersona-plus/bin/cpersona"


def words(line, **more):
    command, *args = line.split()
    return {"command": command, "args": args} | more


@pytest.mark.parametrize(
    ("server", "connection", "started_by", "version"),
    [
        (words("cpersona"), "local", "command", None),
        (words("/opt/x/bin/cpersona"), "local", "command", None),
        ({"command": "C:\\Tools\\cpersona.EXE"}, "local", "command", None),
        (words("uvx cpersona"), "local", "uvx", None),
        (words("uvx cpersona@2.7.0b1"), "local", "uvx", "2.7.0b1"),
        (words("uvx cpersona==2.6.13"), "local", "uvx", "2.6.13"),
        (words("uvx cpersona@latest"), "local", "uvx", None),
        (words("uvx -- cpersona"), "local", "uvx", None),
        (words("uvx -p3 cpersona"), "local", "uvx", None),
        (words("uvx --with requests==2.0 cpersona"), "local", "uvx", None),
        (words("uvx cpersona>=2.6"), "local", "uvx", None),
        (words("uvx --from cpersona==2.7.0a2 cpersona"), "local", "uvx", "2.7.0a2"),
        (words("uvx --from=cpersona@2.7.0a2 --python 3.13 cpersona"), "local", "uvx", "2.7.0a2"),
        (words("uvx --from git+https://example.com/x/cpersona cpersona"), "local", "uvx", None),
        (words("uvx --with cembedding[onnx]==1.0 -p3.13 -q cpersona"), "local", "uvx", None),
        (words("uvx --from cpersona[embedding]==2.7.0 cpersona"), "local", "uvx", "2.7.0"),
        (words("uvx --from cpersona python -m cpersona"), "local", "uvx", None),
        (words("/x/uv tool run cpersona@2.7.0b1"), "local", "uvx", "2.7.0b1"),
        (words("uv --directory /src/cpersona run --frozen cpersona"), "local", "uv", None),
        (words("uv run -m cpersona"), "local", "uv", None),
        (words("uv run cpersona"), "local", "uv", None),
        (words("uv run python -m cpersona.proxy_stdio"), "relay", "uv", None),
        (words("pipx run --spec cpersona==2.7.0b1 cpersona"), "local", "pipx", "2.7.0b1"),
        (words("python3 -m cpersona"), "local", "python", None),
        (words("/venv/bin/python3.13 -X utf8 -P -m cpersona"), "local", "python", None),
        (words("py -3.13 -m cpersona"), "local", "python", None),
        (words("python -mcpersona"), "local", "python", None),
        (words("python -m cpersona.server"), "local", "python", None),
        (words("python /src/cpersona/__main__.py"), "local", "checkout", None),
        (words("python /src/cpersona/__main__.py stdio"), "local", "checkout", None),
        (words("python /src/cpersona/server.py proxy --remote r_7f3a9c2e"), "local", "checkout", None),
        (words("python -X utf8 -m cpersona"), "local", "python", None),
        (words("python /src/cpersona/server.py"), "local", "checkout", None),
        (words("python /home/me/src/cpersona/server.py"), "local", "checkout", None),
        (words("/src/cpersona/server.py"), "local", "checkout", None),
        (words("python C:\\src\\cpersona\\server.py"), "local", "checkout", None),
        (words("python -m cpersona.proxy_stdio"), "relay", "python", None),
        (words("python /src/cpersona/cpersona/proxy_stdio.py"), "relay", "checkout", None),
        (words("cmd /c uvx cpersona@2.7.0b1"), "local", "uvx", "2.7.0b1"),
        ({"command": "cmd.exe", "args": ["/d", "/c", "uvx cpersona"]}, "local", "uvx", None),
        ({"command": "cmd", "args": ["/c", "C:\\Program Files\\x\\cpersona.exe"]}, "local", "command", None),
        (words(PLUS), "local", "cpersona_plus", None),
        (words(f"{PLUS} proxy --remote r_7f3a9c2e"), "relay", "cpersona_plus", None),
        # How CPersona+ connects Cursor, which cuts a command without arguments at a space.
        (words(f"{PLUS} stdio"), "local", "cpersona_plus", None),
        (words("cpersona stdio"), "local", "command", None),
        (words("uvx cpersona@2.7.0b2 stdio"), "local", "uvx", "2.7.0b2"),
        (words("python3 -m cpersona stdio"), "local", "python", None),
        ({"command": "C:\\Users\\me\\AppData\\Roaming\\dev.cloto.cpersona-plus\\bin\\cpersona.exe"}, "local", "cpersona_plus", None),
        # Named otherwise than its folder's end: another program's own copy.
        (words("/home/me/not-dev.cloto.cpersona-plus/bin/cpersona"), "local", "command", None),
    ],
)
def test_an_entry_is_recognised_by_what_its_command_runs(box, server, connection, started_by, version):
    box.servers("cursor", {"memory": server})
    box.answer()
    told = box.entry("cursor")
    assert (told["recognised_by"], told["sure"]) == ("command", True)
    assert (told["connection"], told["started_by"], told["version"]) == (connection, started_by, version)
    assert ("made by CPersona+: leave it as it is" in box.text) == (started_by == "cpersona_plus")


@pytest.mark.parametrize(
    "line",
    [
        "uvx --with cpersona other-tool",
        "uvx --from cpersona other-tool",
        "uvx mcp-server-filesystem /home/me/cpersona",
        "uvx mcp-server-sqlite --db cpersona.db",
        "uvx cpersona-exporter",
        "uvx black",
        "uvx --with cpersona -",
        "uv add cpersona",
        "uv venv cpersona",
        "uv venv x cpersona",
        "npx -y @x/server-filesystem /home/me/repos/cpersona",
        "python -m http.server",
        "python -m black",
        "nano /src/cpersona/server.py",
        "python /src/cpersona/other.py",
        "/src/cpersona/run",
    ],
)
def test_another_program_is_not_taken_for_cpersona(box, line):
    box.servers("cursor", {"files": words(line)})
    assert "entry_not_understood" not in box.codes()
    assert box.app("cursor")["entries"] == [] and box.app("cursor")["other_remote_servers"] == 0


@pytest.mark.parametrize(
    ("name", "server", "recognised_by"),
    [
        ("CPersona", words("/home/me/start-memory.sh"), "name"),
        ("cpersona", words("uvx --with cpersona other-tool"), "name"),
        # An option of a later uv could take the next word as its value.
        ("cpersona", words("uvx --an-option-of-later cpersona"), "name"),
        ("cpersona", {}, "name"),
        ("cpersona", {"command": 5, "args": {"a": 1}}, "name"),
        ("memory", words("docker run -i --rm ghcr.io/x/cpersona:2.7"), "argument"),
        ("memory", words("ssh box /home/me/.local/bin/cpersona"), "argument"),
        ("memory", {"command": "bash", "args": ["-lc", "exec uvx cpersona"]}, "argument"),
        ("memory", words("uvx cpersona dashboard"), "argument"),
        ("memory", words("env X=1 uvx cpersona"), "argument"),
        ("memory", words("bun cpersona"), "argument"),
        ("memory", words("pipx install cpersona"), "argument"),
        ("memory", words("pipx upgrade cpersona"), "argument"),
        ("memory", words("python -m cpersona x"), "argument"),
        # Options that are not known, that lack their value, or that come after --.
        ("memory", words("uvx --an-option-of-later x cpersona"), "argument"),
        ("memory", words("uvx -z cpersona"), "argument"),
        ("memory", words("uvx -! cpersona"), "argument"),
        ("memory", words("uv --with cpersona -p"), "argument"),
        ("memory", words("uvx -- -q cpersona"), "argument"),
        ("memory", {"command": "cmd", "args": ["/c", "uvx cpersona", "x"]}, "argument"),
    ],
)
def test_an_entry_that_is_not_sure_is_told_and_nothing_is_said_about_its_store(box, name, server, recognised_by):
    box.servers("cursor", {name: server})
    codes = box.codes()
    told = box.entry("cursor")
    assert (told["recognised_by"], told["sure"], told["connection"]) == (recognised_by, False, "unknown")
    assert told["store"] is None and told["embedding"] is None and told["carries_credentials"] is None
    # Not compared; and as it may be CPersona, nothing says that there is none.
    assert codes == ["entry_not_understood"]
    assert "may not be CPersona" in box.text
    assert "ask before anything is installed" in box.found("entry_not_understood")["next"]
    # With one that is sure, only its own app is left alone.
    box.servers("codex", {"cpersona": box.uvx()})
    assert box.codes() == ["entry_not_understood"]
    assert "ask before anything is installed" not in box.found("entry_not_understood")["next"]


@pytest.mark.parametrize(
    ("line", "env_file", "brings"),
    [
        ("uvx cpersona", False, False),
        ("uvx -q cpersona", False, False),
        ("uvx --cache-dir /x cpersona", False, False),
        ("uvx --env-file /x cpersona", True, False),
        ("uvx --with a,requests cpersona", False, False),
        ("uvx --with cembedding cpersona", False, True),
        ("uvx -w cembedding cpersona", False, True),
        ("uvx -wcembedding cpersona", False, True),
        ("uvx --with a,cembedding[onnx] cpersona", False, True),
        ("uvx --from cpersona[embedding] cpersona", False, True),
        ("uvx --from cpersona[other,Embedding]==2.7.0 cpersona", False, True),
        # The command itself can name the extra.
        ("uvx cpersona[embedding]", False, True),
        ("uvx cpersona[embedding]@2.7.0", False, True),
        ("uvx cpersona[embedding]==2.7.0", False, True),
        ("uvx --with-requirements r.txt cpersona[embedding]", False, True),
        ("uvx cpersona[other]", False, False),
        # Another extra, and the extra of another package, bring something else.
        ("uvx --from cpersona[other] cpersona", False, False),
        ("uvx --with other[embedding] cpersona", False, False),
        # What a file names is not known, and does not unmake what is.
        ("uvx --with-requirements r.txt cpersona", False, None),
        ("uvx --with cembedding --with-requirements r.txt cpersona", False, True),
        ("uvx --with-requirements r.txt --with cembedding cpersona", False, True),
    ],
)
def test_what_comes_with_a_command_is_read_from_its_options(line, env_file, brings):
    run = ai_apps.read_command(line.split())
    assert (run.what, run.env_file, run.brings_model_package) == ("server", env_file, brings)


@pytest.mark.parametrize(
    ("line", "started_by"),
    [
        (["uvx", "cpersona", "/x"], None),
        (["cpersona", ""], "command"),
        (["", "cpersona"], None),
        ([PLUS, "dashboard"], "cpersona_plus"),
        (["python", "-m", "cpersona", "-v"], "python"),
    ],
)
def test_a_command_with_more_words_than_it_takes_is_not_clear(line, started_by):
    assert ai_apps.read_command(line) == ai_apps.Run("unclear", started_by)


def test_a_server_that_is_no_table_is_passed_over(box):
    box.servers("cursor", {"a": 5, "cpersona": box.uvx()})
    assert box.codes() == [] and box.entry("cursor")["sure"]


def test_a_server_reached_by_address_is_cpersona_by_its_name_only_and_others_are_counted(box):
    box.servers(
        "cursor",
        {
            "cpersona": {"url": "https://a.example/mcp"},
            "memory": {"url": "https://cpersona.example/mcp"},
            "bridge": words("npx -y mcp-remote@latest https://b.example/mcp"),
            "files": words("uvx files"),
        },
    )
    box.servers("antigravity", {"cpersona": {"serverUrl": "https://a.example/mcp"}})
    box.answer()
    told = box.entry("cursor")
    assert (told["connection"], told["sure"], told["started_by"], told["store"]) == ("remote", True, None, None)
    assert box.app("cursor")["other_remote_servers"] == 2
    assert box.entry("antigravity")["connection"] == "remote"
    assert "2 servers reached by address have other names" in next(
        row["says"] for row in box.told["cannot_see"] if row["code"] == "other_computers"
    )


@pytest.mark.parametrize("transport", ["streamable-http", "", "${T}"])
def test_an_entry_that_serves_http_is_not_a_local_connection(box, transport):
    box.servers("cursor", {"cpersona": box.uvx(CPERSONA_TRANSPORT=transport)})
    assert "entry_not_understood" in box.codes()
    assert box.entry("cursor")["connection"] == "unknown"
    # The relay speaks stdio to its app whatever this says.
    relay = {"CPERSONA_TRANSPORT": transport, "CPERSONA_REMOTE_URL": "https://a.example"}
    box.servers("cursor", {"cpersona": words("python -m cpersona.proxy_stdio", env=relay)})
    assert box.codes() == [] and box.entry("cursor")["connection"] == "relay"
    box.servers("cursor", {"cpersona": box.uvx(CPERSONA_TRANSPORT="stdio")})
    assert "entry_not_understood" not in box.codes() and box.entry("cursor")["connection"] == "local"


@pytest.mark.parametrize(
    ("app", "off"),
    [("codex", {"enabled": False}), ("antigravity", {"disabled": True}), ("grok", {"enabled": False})],
)
def test_an_entry_that_is_off_is_listed_and_raises_nothing(box, app, off):
    # Only that one value turns it off, as in the apps: a number is not it.
    box.servers(app, {"cpersona": box.uvx() | {name: int(value) for name, value in off.items()}})
    assert box.codes() == [] and box.entry(app)["on"] is True
    box.servers(app, {"cpersona": box.uvx(db="~/x.db", EMBEDDING_MODE="none") | off, "docker": words("docker run cpersona") | off})
    assert box.codes() == ["no_entry"]
    assert [row["on"] for row in box.app(app)["entries"]] == [False, False]
    # Turned off by the user: turning it on again comes before adding another.
    assert "turned off" in box.found("no_entry")["says"] and "turned on again" in box.found("no_entry")["next"]


@pytest.mark.parametrize(
    ("more", "carries"),
    [
        ({}, False),
        ({"headers": {"Accept": "x", "content-type": "x", "User-Agent": "x", "MCP-Protocol-Version": "x"}}, False),
        ({"headers": {"X-Api-Key": "k"}}, True),
        ({"http_headers": {"Authorization": "k"}}, True),
        ({"env_http_headers": {"Authorization": "NAME"}}, True),
        ({"bearer_token_env_var": "NAME"}, True),
        ({"headersHelper": "x"}, True),
        ({"auth": {"CLIENT_ID": "x"}}, False),
        ({"auth": {"CLIENT_ID": "x", "CLIENT_SECRET": "y"}}, True),
        ({"url": "https://me:pw@a.example/mcp"}, True),
        ({"url": "https://a.example/mcp?key=1"}, True),
        ({"url": "https://a.example/@me/mcp"}, False),
        ({"url": "https://a.example//@me/mcp"}, False),
        # A part of the path that could be a key: letters alone, letters and digits, an id.
        ({"url": "https://a.example/s/CANARYpathtoken/mcp"}, True),
        ({"url": "https://a.example/s/4f2a9c/mcp"}, True),
        ({"url": "https://a.example/s/4f2a9c1/mcp"}, True),
        ({"url": "https://a.example/s/4f2a9/mcp"}, False),
        ({"url": "https://a.example/abcdefghijkl/mcp"}, True),
        ({"url": "https://a.example/abcdefghijk/mcp"}, False),
        ({"url": "https://a.example/${KEY}/mcp"}, True),
        ({"url": "https://a.example/550e8400-e29b-41d4-a716-446655440000"}, True),
        ({"url": "https://a.example/api/v1/my-memory/mcp"}, False),
        ({"url": "https://a-long-name-of-a-host-1a2b3c.example/mcp"}, False),
    ],
)
def test_a_remote_connection_says_only_whether_it_carries_credentials(box, more, carries):
    box.servers("cursor", {"cpersona": {"url": "https://a.example/mcp"} | more})
    assert box.codes() == []
    assert box.entry("cursor")["carries_credentials"] is carries
    assert f"remote server, carries credentials: {'yes' if carries else 'no'}" in box.text
    assert "example" not in box.text + json.dumps(box.told)


# --- what may be shown -------------------------------------------------------------


def test_no_secret_is_printed_in_either_form(box, monkeypatch, capfd, listener):
    secret = f"{CANARY}.x"
    env = {
        "CPERSONA_EMBEDDING_API_KEY": secret,
        "EMBEDDING_HTTP_URL": f"http://u:{secret}@{secret}/embed?k={secret}",
        "EMBEDDING_MODE": secret,
        f"CPERSONA_{secret}": secret,
        f"EMBEDDING_{CANARY}": secret,
        "UNKNOWN_SETTING": secret,
        f"OTHER_{CANARY}": secret,
        "CPERSONA_AUTH_TOKEN": secret,
    }
    remote = {"url": f"https://u:{secret}@{secret}/mcp?k={secret}", "headers": {f"X-{CANARY}": f"Bearer {secret}"}}
    local = {"command": "uvx", "args": ["cpersona"], "env": env | {"CPERSONA_DB_PATH": box.db}}
    box.servers(
        "claude-code",
        {
            "cpersona": local,
            f"key {secret}": local | {"args": [f"cpersona@2.7.0+{CANARY}"]},
            CANARY * 3: local | {"args": [f"cpersona@{secret}"]},
            "u": {"command": "uvx", "args": ["cpersona"], "env": {"CPERSONA_DB_PATH": f"https://{secret}/db"}},
            "n": {"command": "uvx", "args": ["cpersona"], "env": {"CPERSONA_DB_PATH": f"~/{secret}"}},
            "v": {"command": "uvx", "args": ["cpersona"], "env": {"CPERSONA_DB_PATH": f"file:{secret}"}},
            "l": {"command": "uvx", "args": ["cpersona"], "env": {"CPERSONA_DB_PATH": f"/x/\n{secret}"}},
        },
        projects={f"/gone/{secret}": {"mcpServers": {"cpersona": local}}},
        oauthAccount={"token": secret},
    )
    box.write(".claude/settings.json", {"env": {"K": secret}, "enabledPlugins": {f"cpersona@{CANARY}": True, "cpersona@cpersona": True}})
    box.servers("cursor", {"cpersona": remote, "other": remote, "docker": words(f"docker run -e K={secret} cpersona")})
    box.servers("codex", {"cpersona": {"url": remote["url"], "bearer_token_env_var": secret, "http_headers": {"A": secret}}})
    relay = words("python -m cpersona.proxy_stdio", env={"CPERSONA_REMOTE_URL": f"http://{secret}", "CPERSONA_AUTH_TOKEN": secret})
    box.servers("claude-desktop", {"cpersona": relay})
    # A service with the entry's store, started with other settings, and the notes on it.
    record(
        box,
        listener(token=secret).port,
        token=secret,
        salt=secret,
        settings={f"CPERSONA_{secret}": secret, "CPERSONA_X": secret},
        version=f"2.7.0+{CANARY}",
        extra=secret,
    )
    box.write(".cpersona/stores.json", {"stores": [{"path": box.db, "last_used": secret, "settings": {"EMBEDDING_API_KEY": secret}}]})
    # A setting the modules read here complain about by value, on standard error.
    monkeypatch.setenv("CPERSONA_MAX_MEMORIES", secret)
    monkeypatch.setenv("CPERSONA_REMOTE_URL", secret)
    for argv in ([], ["--json"]):
        code, out, err = run(monkeypatch, capfd, *argv, box=box)
        assert code == 1 and err == ""
        assert CANARY not in out
        assert "service_settings_differ" in out and "relay_address_refused" in out and "embedding_mode_unsupported" in out
    told = json.loads(out)
    # A name or a place that is not shown still has an id of its own.
    ids = [row["id"] for app in told["apps"] for row in app["entries"]]
    assert len(ids) == len(set(ids)) and "claude-code:user:#2" in ids
    assert next(app for app in told["apps"] if app["id"] == "claude-code")["plugin"] == {"state": "on", "from": ["other", "cpersona"]}


def test_a_setting_whose_name_is_not_shown_is_still_counted(box):
    box.servers("cursor", {"cpersona": box.uvx(**{f"CPERSONA_{CANARY}": "1"})})
    box.servers("codex", {"cpersona": box.uvx(CPERSONA_RECALL_MODE="rsf")})
    box.answer()
    found = box.found("store_settings_differ")
    assert "CPERSONA_RECALL_MODE and 1 setting whose name is not shown differ." in found["says"]
    assert found["settings"] == ["CPERSONA_RECALL_MODE"]


@pytest.mark.parametrize("argv", [[], ["--json"]])
def test_an_unexpected_error_is_told_by_its_type_alone(monkeypatch, capfd, argv, box):
    def fails(places):
        raise RuntimeError(CANARY)

    monkeypatch.setattr(doctor, "examine", fails)
    code, out, err = run(monkeypatch, capfd, *argv, box=box)
    assert (code, out, err) == (2, "", "cpersona doctor: could not look (RuntimeError)\n")


@pytest.mark.parametrize("app", [app.id for app in ai_apps.APPS])
def test_a_damaged_settings_file_is_told_without_what_is_in_it(box, monkeypatch, capfd, app):
    box.write(box.file(app), f'{{"mcpServers": {{"cpersona": {{"env": "{CANARY}" {CANARY}')
    for argv in ([], ["--json"]):
        code, out, err = run(monkeypatch, capfd, *argv, box=box)
        assert code == 1 and CANARY not in out and err == ""
    told = json.loads(out)
    assert [row["code"] for row in told["problems"]] == ["settings_unreadable"]
    assert told["apps"][0]["settings"] == "unreadable" and told["apps"][0]["entries"] == []


def test_warnings_of_the_modules_it_reads_with_stay_out_of_the_answer(box):
    # A process of its own, where cpersona.config is imported by the command and warns
    # about each value it cannot read.
    env = {
        "HOME": str(box.home),
        "USERPROFILE": str(box.home),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PATH": "",
        "PYTHONPATH": os.path.dirname(os.path.dirname(doctor.__file__)),
        "CPERSONA_MAX_MEMORIES": CANARY,
        "CPERSONA_FTS_ENABLED": CANARY,
    }
    box.servers("cursor", {"cpersona": box.uvx()})
    fileperms.makedirs_private(str(box.home / ".cpersona" / "services"))
    key = service.service_key(box.db)
    box.write(f".cpersona/services/{key}.json", CANARY)
    done = subprocess.run(
        [sys.executable, "-P", "-m", "cpersona", "doctor", "--json"], env=env, cwd=box.cwd, capture_output=True, text=True, timeout=60
    )
    assert done.stderr == "" and CANARY not in done.stdout
    told = json.loads(done.stdout)
    assert done.returncode == 1 and "service_record_unusable" in [row["code"] for row in told["problems"]]


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("cpersona", True),
        ("my memory_2-b", True),
        ("m\u00e9moire", True),
        ("mem.example.com", False),
        ("a/b", False),
        ("a:b", False),
        ("a\nb", False),
        ("", False),
        ("  ", False),
        ("a" * 20, True),
        ("a" * 21, False),
        ("a-" * 32, True),
        ("a-" * 32 + "a", False),
        ("\ud800", False),
    ],
)
def test_a_name_is_shown_only_when_it_is_plainly_one(name, shown):
    assert ai_apps.shown_name(name) == (name if shown else None)


@pytest.mark.parametrize(
    ("version", "shown"),
    [("2.7.0b1", "2.7.0b1"), (" 2.7 ", "2.7"), ("1." + "0" * 38, "1." + "0" * 38), ("1." + "0" * 39, None), ("latest", None), ("2.7+x", None), ("\uff12.7", None), (2.7, None)],
)
def test_a_version_is_shown_only_when_it_reads_as_one(version, shown):
    assert ai_apps.shown_version(version) == shown


def test_an_entry_written_out_by_python_holds_no_value():
    # A traceback or a failed test would show it.
    places = ai_apps.Places("/home/me", "linux", None, {"KEY": CANARY})
    server = words("python -m cpersona.proxy_stdio", env={"CPERSONA_REMOTE_URL": CANARY})
    made = ai_apps._entry("cursor", "cpersona", server, "/f", "user", None, True, places)
    assert made.url == CANARY and CANARY not in repr(made) + repr(places)


@pytest.mark.parametrize(
    ("platform", "home", "path", "shown"),
    [
        ("linux", "/home/me", "/home/me/a.db", "~/a.db"),
        ("linux", "/home/me", "/home/me", "~"),
        ("linux", "/home/me", "/home/meg/a.db", "/home/meg/a.db"),
        ("linux", "/", "/data/a.db", "/data/a.db"),
        ("linux", "/home/me", "/data/a.db", "/data/a.db"),
        ("linux", "/home/me", "/HOME/me/a.db", "/HOME/me/a.db"),
        ("linux", "/home/me", "a.db", None),
        ("linux", "/home/me", "https://host/a", None),
        ("linux", "/home/me", "/a\u202eb", None),
        ("linux", "/home/me", None, None),
        ("win32", "C:\\Users\\Me", "c:/users/me/a.db", "~/a.db"),
        ("win32", "C:\\Users\\Me", "C:\\Users\\Me\\a.db", "~\\a.db"),
        ("win32", "C:\\Users\\Me", "c:/users/me", "~"),
        ("win32", "C:\\Users\\Me", "D:\\a.db", "D:\\a.db"),
        ("win32", "C:\\Users\\Me", "\\\\host\\share\\a.db", None),
        ("win32", "C:\\Users\\Me", "//host/share/a.db", None),
        ("win32", "C:\\Users\\Me", "\\a.db", None),
    ],
)
def test_a_path_is_shown_with_the_home_folder_as_a_tilde(platform, home, path, shown):
    assert ai_apps.shown_path(path, ai_apps.Places(home, platform, None, {})) == shown


# --- nothing is changed, started, stopped or counted as use --------------------------


def snapshot(root):
    """Every file under ``root``: what it is, holds, and when it was last changed."""
    rows = {}
    for folder, folders, files in os.walk(root):
        for name in [".", *folders, *files]:
            path = os.path.join(folder, name)
            at = os.lstat(path)
            content = open(path, "rb").read() if stat.S_ISREG(at.st_mode) else None
            rows[path] = (at.st_mode, at.st_size, at.st_mtime_ns, content)
    return rows


def test_nothing_is_written_started_or_locked_and_the_service_is_not_used(box, monkeypatch, capfd, listener):
    proves = listener()
    record(box, proves.port)
    # Of a version that cannot prove itself, a store kept stopped, and one that ended.
    old = listener(token=None)
    record(box, old.port, env=box.uvx(db=str(box.home / "old.db"))["env"], proof=None, version="2.7.0a1")
    held = box.uvx(db=str(box.home / "held.db"))
    resident.write_record(
        service.hold_path(service.service_key(held["env"]["CPERSONA_DB_PATH"])),
        {"key": "x", "store": held["env"]["CPERSONA_DB_PATH"], "held_at": 1.0},
    )
    box.servers("claude-code", {"cpersona": box.uvx()}, projects={str(box.cwd): {}})
    box.servers("cursor", {"cpersona": held})
    box.servers("codex", {"cpersona": box.uvx(db=str(box.home / "old.db"))})
    before = snapshot(box.home)
    for owner, name in ((subprocess, "Popen"), (os, "kill"), (fileperms, "open_lock"), (fileperms, "open_private"), (service, "_send")):
        monkeypatch.setattr(owner, name, lambda *a, _name=name, **k: pytest.fail(f"called {_name}"))
    for argv in ([], ["--json"]):
        code, out, err = run(monkeypatch, capfd, *argv, box=box)
        assert code == 1 and err == ""
    told = {row["path"]: row for row in json.loads(out)["stores"]}
    assert told["~/m.db"]["service"] == {"state": "running", "version": __version__, "refuses": []}
    assert told["~/old.db"]["service"] == {"state": "unknown", "version": "2.7.0a1", "refuses": []}
    assert told["~/held.db"]["held"] is True
    assert snapshot(box.home) == before
    # Only the proof was asked, which a service answers without counting it as use
    # (test_local_service.py pins that on the service's side), and without the token.
    assert proves.requests == [] and len(proves.proofs) == 2
    assert not any("authorization" in {name.lower() for name in asked} for asked in proves.proofs)
    assert old.requests == [] and old.proofs == []


def test_a_folder_with_nothing_in_it_stays_that_way(tmp_path):
    # As a computer CPersona was never on: no folder of its own is made for looking.
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "USERPROFILE": str(home), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PATH": ""}
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(doctor.__file__))
    done = subprocess.run([sys.executable, "-P", "-m", "cpersona", "doctor"], env=env, cwd=home, capture_output=True, text=True, timeout=60)
    assert done.returncode in (0, 1) and done.stdout.startswith("CPersona ") and done.stderr == ""
    assert os.listdir(home) == []


def test_a_look_that_does_not_count_as_use_says_what_it_could_not_tell(box, monkeypatch, listener):
    monkeypatch.setattr(service, "QUIET_PROOF_SECS", 0.3)
    key = record(box, listener().port)
    assert [(row["key"], row["running"], row["state"]) for row in service.known_services(count_as_use=False)] == [(key, True, "running")]
    # Another program on its port, and no program there.
    taken = listener(token="another")
    record(box, taken.port)
    assert [(row["running"], row["state"]) for row in service.known_services(count_as_use=False)] == [(False, "not_running")]
    taken.close()
    assert [(row["running"], row["state"]) for row in service.known_services(count_as_use=False)] == [(False, "not_running")]
    # A program that takes the connection and never answers.
    import socket

    with socket.create_server(("127.0.0.1", 0)) as silent:
        record(box, silent.getsockname()[1])
        assert [(row["running"], row["state"]) for row in service.known_services(count_as_use=False)] == [(None, "not_answering")]
    # The list the user asks for keeps the shape it had.
    assert "state" not in service.known_services()[0]


# --- the files, whatever is in them --------------------------------------------------

CLAUDE = ".claude.json"


@pytest.mark.parametrize(
    "content",
    ["{", "[]", "5", "null", '"text"', "\x00\x01", '{"mcpServers": []}', '{"mcpServers": "x"}', '{"a": ' + "[" * 200_000, '{"a": ' + "9" * 5000 + "}"],
    ids=lambda content: content[:20],
)
def test_a_file_that_is_no_settings_file_is_unreadable(box, content):
    box.write(CLAUDE, content)
    assert box.codes() == ["settings_unreadable"]


@pytest.mark.parametrize("content", ["", " \n\t\r\n", "\ufeff"])
@pytest.mark.parametrize("app", [app.id for app in ai_apps.APPS])
def test_an_empty_settings_file_has_no_entry(box, app, content):
    # Antigravity leaves one where it has no servers.
    box.write(box.file(app), content)
    assert box.codes() == ["no_entry"]
    assert box.app(app)["settings"] == "read"


def test_a_file_that_cannot_be_opened_or_is_too_large_is_unreadable(box, monkeypatch):
    assert ai_apps.MAX_FILE_BYTES == 67_108_864
    path = box.home / CLAUDE
    path.mkdir()
    assert box.codes() == ["settings_unreadable"]
    path.rmdir()
    path.write_bytes(b'{"mcpServers": {}, "x": "\xff\xfe"}')
    assert box.codes() == ["settings_unreadable"]
    path.write_text(json.dumps({"mcpServers": {}, "x": "y" * 100}))
    monkeypatch.setattr(ai_apps, "MAX_FILE_BYTES", path.stat().st_size - 1)
    assert box.codes() == ["settings_unreadable"]
    monkeypatch.setattr(ai_apps, "MAX_FILE_BYTES", path.stat().st_size)
    assert box.codes() == ["no_entry"]
    # One byte over it, whether the largest size is even or odd.
    for size in (120, 121):
        monkeypatch.setattr(ai_apps, "MAX_FILE_BYTES", size)
        path.write_text("{}".ljust(size))
        assert box.codes() == ["no_entry"]
        path.write_text("{}".ljust(size + 1))
        assert box.codes() == ["settings_unreadable"]
    path.write_bytes(b"\xef\xbb\xbf{}")  # with a byte order mark, as Windows editors write
    assert box.codes() == ["no_entry"]


@pytest.mark.skipif(os.name == "nt", reason="named pipes and mode bits of POSIX systems")
def test_a_named_pipe_is_not_waited_for_and_a_closed_file_is_told(box):
    os.mkfifo(box.home / CLAUDE)
    assert box.codes() == ["settings_unreadable"]
    os.remove(box.home / CLAUDE)
    if os.geteuid() != 0:
        os.chmod(box.write(CLAUDE, "{}"), 0)
        assert box.codes() == ["settings_unreadable"]


ODD = [None, True, 0, -1.5, "", "x", "\ud800", [], [None, 1, {}, "x"], {}, {"x": None}, {"cpersona": {"x": []}}]


@pytest.mark.parametrize("value", ODD, ids=repr)
def test_a_value_of_any_type_gives_an_answer(box, value):
    keys = ("command", "args", "env", "url", "serverUrl", "headers", "http_headers", "enabled", "disabled", "env_vars", "envFile", "auth")
    servers = {f"cpersona {key}": box.uvx() | {key: value} for key in keys}
    servers |= {f"r {key}": {"url": "https://a.example", key: value} for key in keys}
    settings = ("CPERSONA_DB_PATH", "CPERSONA_TRANSPORT", "EMBEDDING_MODE", "CPERSONA_SERVICE_DIR", "CPERSONA_ACL_FILE", "CPERSONA_AUTH_TOKEN")
    for name in settings:
        servers[f"s {name}"] = box.uvx() | {"env": box.uvx()["env"] | {name: value}}
        servers[f"p {name}"] = words("python -m cpersona.proxy_stdio", env={"CPERSONA_REMOTE_URL": value, name: value})
    servers["cpersona"] = value
    projects = {"/x": value, str(box.cwd): {"mcpServers": value, "disabledMcpServers": value, "disabledMcpjsonServers": value}}
    box.write(CLAUDE, {"mcpServers": servers, "projects": projects})
    box.write(".claude/settings.json", {"enabledPlugins": value, "disabledMcpjsonServers": value})
    box.write("work/.mcp.json", {"mcpServers": value})
    box.write(".cursor/mcp.json", {"mcpServers": servers, "projects": value})
    box.write(".cpersona/stores.json", {"stores": value})
    assert box.codes()
    box.write(CLAUDE, {"projects": value, "mcpServers": None})
    box.write(".claude/settings.json", {"enabledPlugins": {"cpersona@cpersona": value}})
    box.write(".cpersona/stores.json", {"stores": [value, {"path": value}, {"path": box.db, "last_used": value, "settings": value}]})
    assert box.codes()
    # The same of a service's record, whose reader checks only what it uses itself.
    record(box, 9, **{"store": value, "settings": value, "version": value, "proof": value})
    assert box.codes()


@pytest.mark.parametrize("word", ["uvx", "cmd"])
def test_a_line_of_runners_running_runners_ends(box, word):
    box.servers("cursor", {"cpersona": {"command": word, "args": [word] * 5000}})
    assert box.codes() == ["entry_not_understood"]
    # Up to 64 words are read.
    for more, connection in ((62, "local"), (63, "unknown")):
        box.servers("cursor", {"cpersona": {"command": word, "args": [word] * more + ["cpersona"]}})
        box.answer()
        assert box.entry("cursor")["connection"] == connection


@pytest.mark.parametrize("settings", [None, "x", ["CPERSONA_X"], 5])
def test_a_running_service_whose_record_tells_no_settings_refuses_no_one(box, listener, settings):
    record(box, listener().port, settings=settings)
    box.servers("cursor", {"cpersona": box.uvx()})
    assert box.codes() == [] and box.told["stores"][0]["service"]["state"] == "running"


def test_vs_code_settings_may_hold_comments(box):
    server = json.dumps(box.uvx())
    box.write(box.file("vscode"), f'// my servers\n{{"servers": {{ /* memory */ "cpersona": {server}, "b": {{"url": "https://x//y",}},}},}}')
    assert box.codes() == []
    assert box.entry("vscode")["sure"] and box.app("vscode")["other_remote_servers"] == 1
    # The other apps' files are plain JSON, and one with a comment does not work there.
    box.write(box.file("cursor"), "// x\n{}")
    assert box.codes() == ["settings_unreadable"]


# --- where the apps keep their settings ----------------------------------------------


@pytest.mark.parametrize(
    ("platform", "environ", "files"),
    [
        ("darwin", {}, {"claude-desktop": "Library/Application Support/Claude/claude_desktop_config.json", "vscode": "Library/Application Support/Code/User/mcp.json"}),
        ("win32", {}, {"claude-desktop": "AppData/Roaming/Claude/claude_desktop_config.json", "vscode": "AppData/Roaming/Code/User/mcp.json"}),
        ("win32", {"APPDATA": "{home}/else"}, {"claude-desktop": "else/Claude/claude_desktop_config.json"}),
        ("linux", {}, {"claude-desktop": ".config/Claude/claude_desktop_config.json", "vscode": ".config/Code/User/mcp.json"}),
        ("linux", {"XDG_CONFIG_HOME": "{home}/else"}, {"vscode": "else/Code/User/mcp.json"}),
        ("linux", {}, {"claude-code": ".claude.json", "codex": ".codex/config.toml", "cursor": ".cursor/mcp.json"}),
        ("linux", {}, {"antigravity": ".gemini/config/mcp_config.json", "grok": ".grok/config.toml"}),
        ("linux", {"CODEX_HOME": "{home}/c", "CLAUDE_CONFIG_DIR": "{home}/d"}, {"codex": "c/config.toml", "claude-code": "d/.claude.json"}),
        ("linux", {"CODEX_HOME": "c"}, {"codex": ".codex/config.toml"}),
    ],
)
def test_each_app_is_read_where_it_keeps_its_settings(box, platform, environ, files):
    environ = {name: value.format(home=box.home) for name, value in environ.items()} | {"PATH": ""}
    for app, path in files.items():
        kind = next(row for row in ai_apps.APPS if row.id == app)
        text = '[mcp_servers.cpersona]\ncommand = "cpersona"' if kind.kind == "toml" else {kind.key: {"cpersona": {"command": "cpersona"}}}
        box.write(path, text)
    told = box.answer(platform=platform, environ=environ)
    assert {row["id"]: len(row["entries"]) for row in told["apps"]} == dict.fromkeys(files, 1)
    assert sorted(told["apps_not_found"] + list(files)) == sorted(app.id for app in ai_apps.APPS)


@pytest.mark.parametrize(("platform", "like"), [("linux", "linux"), ("aix", "linux"), ("zos", "linux"), ("darwin", "darwin"), ("win32", "win32")])
def test_a_system_without_rules_of_its_own_is_read_as_linux_is(box, platform, like):
    # As sys.platform gives it: an equal text, and not the same object.
    platform = "".join(platform)
    package = "AppData/Local/Packages/Claude_pzs8sxrjxfjjc/LocalCache/Roaming/Claude"
    box.write(f"{package}/claude_desktop_config.json", {"mcpServers": {}})
    for folder in (".config", "Library/Application Support", "AppData/Roaming"):
        box.write(f"{folder}/Code/User/mcp.json", {"servers": {folder.split("/")[0].strip("."): words("cpersona", env={"CPERSONA_DB_PATH": box.db})}})
    # A share on Windows, and a folder macOS asks about, are plain paths elsewhere.
    box.servers("cursor", {"cpersona": box.uvx(db="//host/m.db"), "b": box.uvx(db=str(box.home / "Documents" / "m.db"))})
    box.answer(platform=platform)
    # Only Windows takes two cases for one name.
    home = ai_apps.Places("C:\\Users\\Me" if like == "win32" else "/home/me", platform, None, {})
    assert ai_apps.shown_path("c:/users/me/a" if like == "win32" else "/HOME/me/a", home) == ("~/a" if like == "win32" else "/HOME/me/a")
    config = {"linux": "config", "darwin": "Library", "win32": "AppData"}[like]
    assert [row["name"] for row in box.app("vscode")["entries"]] == [config]
    assert [row["settings"] for row in box.told["apps"] if row["id"] == "claude-desktop"] == (["read"] if like == "win32" else [])
    os.remove(box.home / package / "claude_desktop_config.json")  # there is still the package
    assert ("claude-desktop" in box.answer(platform=platform)["apps_not_found"]) == (like != "win32")
    if like == "win32":  # where the paths of this test's system are not whole
        assert {row["store"]["kind"] for app in ("cursor", "vscode") for row in box.app(app)["entries"]} == {"network", "relative"}
    else:
        there = {row["path"]: row["there"] for row in box.told["stores"]}
        assert there == {"~/m.db": True, "//host/m.db": False, "~/Documents/m.db": None if like == "darwin" else False}


def test_where_this_command_looks_is_read_from_the_system_it_runs_on(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for platform, applications in (("darwin", ("/Applications", os.path.join(tmp_path, "Applications"))), ("aix", ()), ("linux", ()), ("win32", ())):
        monkeypatch.setattr(ai_apps.sys, "platform", "".join(platform))
        here = ai_apps.Places.here()
        assert (here.home, here.platform, here.cwd, here.applications) == (str(tmp_path), platform, os.getcwd(), applications)
    assert here.environ is os.environ

    def removed():
        raise FileNotFoundError

    monkeypatch.setattr(os, "getcwd", removed)
    assert ai_apps.Places.here().cwd is None


def test_a_path_from_the_root_of_a_drive_is_not_whole_whatever_python_says(monkeypatch):
    # ntpath.isabs took it for whole before Python 3.13.
    monkeypatch.setattr(ai_apps.ntpath, "isabs", lambda path: path.startswith("\\") or path[1:3] == ":\\")
    places = ai_apps.Places("C:\\Users\\me", "win32", None, {})
    assert [places.is_absolute(path) for path in ("\\m.db", "C:\\m.db", "C:m.db")] == [False, True, False]


def test_an_app_without_settings_is_found_by_its_folder_or_its_command(box, tmp_path):
    (box.home / ".gemini").mkdir()  # another program's: not Antigravity
    assert box.codes() == ["no_app_found"]
    (box.home / ".cursor").mkdir()
    programs = tmp_path / "bin"
    programs.mkdir()
    command = programs / ("claude.exe" if os.name == "nt" else "claude")
    command.write_text("")
    command.chmod(0o755)
    apps = tmp_path / "Applications"
    (apps / "Claude.app").mkdir(parents=True)
    told = box.answer(environ={"PATH": str(programs)}, applications=(str(apps),))
    assert {row["id"]: row["settings"] for row in told["apps"]} == dict.fromkeys(("claude-code", "claude-desktop", "cursor"), "none")
    assert box.codes(environ={"PATH": str(programs)}) == ["no_entry"]


def test_claude_desktop_from_a_windows_package_is_read_in_the_packages_folder(box):
    package = "AppData/Local/Packages/Claude_pzs8sxrjxfjjc"
    (box.home / package).mkdir(parents=True)
    assert box.codes(platform="win32") == ["no_entry"]  # installed, with no settings yet
    # The app reads its own copy before the one another installation left.
    box.write("AppData/Roaming/Claude/claude_desktop_config.json", {"mcpServers": {"old": {"command": "cpersona"}}})
    box.answer(platform="win32")
    assert box.entry("claude-desktop")["name"] == "old"
    box.write(f"{package}/LocalCache/Roaming/Claude/claude_desktop_config.json", {"mcpServers": {"cpersona": {"command": "cpersona"}}})
    box.answer(platform="win32")
    assert box.entry("claude-desktop")["name"] == "cpersona"
    box.answer(platform="win32", environ={"PATH": "", "LOCALAPPDATA": str(box.home / "else")})
    assert box.entry("claude-desktop")["name"] == "old"
    assert box.codes(platform="linux") == ["no_app_found"]


def test_an_entry_says_which_file_it_is_in(box):
    (box.home / "other").mkdir()
    box.write("other/.mcp.json", {"mcpServers": {"shared": box.uvx()}})
    box.servers("claude-code", {"mine": box.uvx()}, projects={str(box.home / "other"): {"mcpServers": {"here": box.uvx()}}})
    box.answer()
    told = {row["scope"]: (row["name"], row["settings_file"]) for row in box.app("claude-code")["entries"]}
    assert told == {"user": ("mine", "~/.claude.json"), "local": ("here", "~/.claude.json"), "project": ("shared", "~/other/.mcp.json")}


def test_claude_code_entries_of_a_folder_and_of_a_project_are_told_with_their_folder(box):
    other, gone = box.home / "other", box.home / "gone"
    other.mkdir()
    box.write("other/.mcp.json", {"mcpServers": {"cpersona": box.uvx(), "off": box.uvx(), "off2": box.uvx(), "off3": box.uvx()}})
    box.write("other/.claude/settings.local.json", {"disabledMcpjsonServers": ["off"]})
    box.write(".claude/settings.json", {"disabledMcpjsonServers": ["off3"]})
    box.write("work/.mcp.json", {"mcpServers": {"cpersona": box.uvx()}})
    projects = {
        str(other): {"mcpServers": {"mine": box.uvx(), "mine-off": box.uvx()}, "disabledMcpServers": ["mine-off", "off2"]},
        str(gone): {"mcpServers": {"cpersona": box.uvx()}},
    }
    box.servers("claude-code", {}, projects=projects)
    told = box.answer()
    rows = {row["id"]: row["on"] for row in told["apps"][0]["entries"]}
    assert rows == {
        "claude-code:local:mine@~/other": True,
        "claude-code:local:mine-off@~/other": False,
        "claude-code:project:cpersona@~/other": True,
        "claude-code:project:off@~/other": False,
        "claude-code:project:off2@~/other": False,
        "claude-code:project:off3@~/other": False,
        "claude-code:project:cpersona@~/work": True,
    }
    assert told["folders"] == {"looked_in": 2, "skipped": 0}
    assert "cpersona (project, in ~/other)" in box.text
    # A project's file that cannot be read says nothing about the app.
    box.write("other/.mcp.json", "{")
    assert "settings_unreadable" not in box.codes()


@pytest.mark.parametrize(
    ("app", "path"),
    [("cursor", ".cursor/mcp.json"), ("vscode", ".vscode/mcp.json"), ("codex", ".codex/config.toml"), ("grok", ".grok/config.toml"), ("antigravity", ".agents/mcp_config.json")],
)
def test_the_current_folder_is_looked_in(box, app, path):
    box.servers(app, {})
    kind = next(row for row in ai_apps.APPS if row.id == app)
    text = '[mcp_servers.cpersona]\ncommand = "cpersona"' if kind.kind == "toml" else {kind.key: {"cpersona": {"command": "cpersona"}}}
    box.write(f"work/{path}", text)
    box.answer()
    assert box.entry(app)["id"] == f"{app}:project:cpersona@~/work"
    box.answer(cwd=None)
    assert box.app(app)["entries"] == []


def test_a_server_turned_off_in_two_places_is_off(box):
    names = ["both", "outer", "wide", "narrow", "twice"]
    box.write("work/.mcp.json", {"mcpServers": {name: box.uvx() for name in [*names, "on"]}})
    box.write(".claude/settings.json", {"disabledMcpjsonServers": ["outer", "wide"]})
    box.write("work/.claude/settings.json", {"disabledMcpjsonServers": ["narrow", "twice"]})
    box.write("work/.claude/settings.local.json", {"disabledMcpjsonServers": ["twice"]})
    row = {"disabledMcpServers": ["both", "outer"], "disabledMcpjsonServers": ["both", "wide", "narrow"]}
    box.servers("claude-code", {}, projects={str(box.cwd): row})
    box.answer()
    assert {row["name"]: row["on"] for row in box.app("claude-code")["entries"]} == dict.fromkeys(names, False) | {"on": True}


def test_only_the_folders_an_app_keeps_settings_in_are_counted(box):
    box.servers("claude-desktop", {})  # it has none in a project's folder
    assert box.answer()["folders"] == {"looked_in": 0, "skipped": 0}
    box.servers("cursor", {})
    assert box.answer()["folders"] == {"looked_in": 1, "skipped": 0}
    assert box.answer(cwd=str(box.home / "gone"))["folders"] == {"looked_in": 0, "skipped": 0}
    # A folder that is listed before the app's own is no other than one after it.
    box.write(".a/.cursor/mcp.json", {"mcpServers": {"cpersona": box.uvx()}})
    box.answer(cwd=str(box.home / ".a"))
    assert box.entry("cursor")["scope"] == "project"


def test_run_in_the_home_folder_the_users_own_file_is_not_a_projects(box):
    box.servers("cursor", {"cpersona": box.uvx()})
    box.answer(cwd=str(box.home))
    assert box.entry("cursor")["scope"] == "user"


@pytest.mark.parametrize("folder", ["Desktop/p", "Documents", "Downloads/a/b", "Library/CloudStorage/x", "Library/Mobile Documents/x", "Library/Containers/x", "Library/Group Containers/x"])
def test_on_macos_folders_the_system_would_ask_about_are_only_counted(box, monkeypatch, folder):
    (box.home / folder).mkdir(parents=True)
    box.write(f"{folder}/.mcp.json", {"mcpServers": {"cpersona": box.uvx()}})
    os.makedirs(box.home / "Desktop-notes", exist_ok=True)  # only begins alike
    projects = {str(box.home / folder): {}, str(box.home / "Desktop-notes"): {}, "/Volumes/Backup/x": {}}
    box.servers("claude-code", {}, projects=projects)
    opened = []
    real = ai_apps.read_file
    monkeypatch.setattr(ai_apps, "read_file", lambda path, kind: (opened.append(path), real(path, kind))[1])
    told = box.answer(platform="darwin")
    assert told["folders"] == {"looked_in": 2, "skipped": 2}
    assert told["apps"][0]["entries"] == [] and not [path for path in opened if os.path.join(str(box.home), folder) in path]
    assert "skipped 2" in box.text and "Volumes" not in box.text
    # Elsewhere no system asks; the folder the command is run in is read all the same.
    assert box.answer(platform="linux")["folders"] == {"looked_in": 3, "skipped": 0}
    box.answer(platform="darwin", cwd=str(box.home / folder))
    assert box.entry()["scope"] == "project"


@pytest.fixture
def touched(monkeypatch):
    """Every path a file or folder was opened, listed or asked about by."""
    seen = []

    def watch(owner, name):
        real = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda path=".", *a, **k: (seen.append(str(path)), real(path, *a, **k))[1])

    for name in ("listdir", "scandir", "stat", "lstat", "readlink", "open"):
        watch(os, name)
    for name in ("isfile", "isdir", "exists", "realpath", "samefile"):
        watch(os.path, name)
    watch(builtins, "open")
    return seen


@pytest.mark.parametrize("folder", ["Documents/notes", "Desktop", "/Volumes/Backup"])
def test_a_store_in_a_folder_the_system_would_ask_about_is_told_without_a_look(box, listener, touched, folder):
    db = f"{folder}/m.db" if folder.startswith("/") else str(box.home / folder / "m.db")
    server = box.uvx(db=db)
    record(box, listener().port, env=server["env"])
    key = service.service_key(db)
    if not folder.startswith("/"):
        box.write(f"{folder}/m.db", "")
    box.servers("cursor", {"cpersona": server})
    box.servers("codex", {"cpersona": server | {"env": server["env"] | {"CPERSONA_RECALL_MODE": "rsf"}}})
    box.write(".cpersona/stores.json", {"stores": [{"path": db, "last_used": "2026-12-01T00:00:00+00:00"}]})
    touched.clear()
    assert box.codes(platform="darwin") == ["store_settings_differ"]
    asked_about = str(box.home / "Documents") if folder == "Documents/notes" else os.path.dirname(db)
    assert touched and [path for path in touched if path.startswith(asked_about)] == []
    # What can be told without a look is: the service, whom it refuses, and that it was noted.
    (store,) = box.told["stores"]
    assert store["key"] == key and store["there"] is None and store["noted"] is True
    assert store["service"] == {"state": "running", "version": __version__, "refuses": ["codex:user:cpersona"]}
    assert "not looked for: the system could have asked for permission" in box.text
    assert "Nor did it look at the files of 1 store for which the system could have asked" in box.text


@pytest.mark.skipif(os.name == "nt", reason="the paths and links of POSIX systems")
def test_where_a_path_leads_into_such_a_folder(box):
    documents = str(box.home / "Documents")

    def beyond(path, **places):
        return dataclasses.replace(box.places, **{"platform": "darwin"} | places).beyond(path)

    assert beyond(f"{documents}/a/b/c.db") == (documents, "a/b/c.db")
    assert beyond(documents) == (documents, "")
    # A path that is not whole starts in the current folder, or in the home folder without one.
    assert beyond("a/b.db", cwd=f"{documents}/p") == (documents, "p/a/b.db")
    assert beyond("Documents/a.db", cwd=None) == (documents, "a.db")
    assert beyond("Documents/a.db") is None
    # The parts of a link that go nowhere are read as such.
    os.symlink("..//./Documents/p", box.home / "work" / "p")
    assert beyond("p/a.db") == (documents, "p/a.db")
    # 40 links are followed, and no more: they may lead to one another.
    os.symlink(documents, box.home / "1")
    for number in range(2, 42):
        os.symlink(str(box.home / str(number - 1)), box.home / str(number))
    assert beyond(str(box.home / "40")) == (documents, "") and beyond(str(box.home / "41")) is None
    # A share is told by its two names, and elsewhere nothing is.
    assert beyond("\\\\host\\share\\a\\b.db", platform="win32") == ("\\\\host\\share", "a\\b.db")
    windows = dataclasses.replace(box.places, platform="win32")
    share, _ = windows.beyond("\\\\host\\share\\p")
    assert windows.beyond("\\\\host\\share\\p\\a.db", allowed=share) is None  # run in it, its files are read
    assert windows.beyond("\\\\host\\other\\a.db", allowed=share) == ("\\\\host\\other", "a.db")
    assert beyond(f"{documents}/a.db", platform="linux") is None


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege there")
@pytest.mark.parametrize(("own", "other"), [("Documents", "Desktop"), ("Desktop", "Documents")])
def test_run_in_such_a_folder_a_link_into_another_is_not_followed(box, own, other):
    box.write(f"{other}/.mcp.json", {"mcpServers": {"cpersona": box.uvx()}})
    (box.home / own).mkdir()
    os.symlink(box.home / other / ".mcp.json", box.home / own / ".mcp.json")
    box.servers("claude-code", {})
    told = box.answer(platform="darwin", cwd=str(box.home / own))
    assert told["folders"] == {"looked_in": 0, "skipped": 1} and box.app("claude-code")["entries"] == []


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege there")
def test_a_link_into_a_folder_the_system_would_ask_about_is_not_followed(box, touched):
    documents = box.home / "Documents"
    box.write("Documents/mcp.json", {"mcpServers": {"cpersona": box.uvx()}})
    box.write("Documents/p/.mcp.json", {"mcpServers": {"cpersona": box.uvx()}})
    for name in ("proj", "own", "hops"):
        (box.home / name).mkdir()
    os.symlink(documents / "mcp.json", box.home / "proj" / ".mcp.json")
    os.symlink("../Documents/p", box.home / "own" / "p")
    os.symlink("../own/p", box.home / "hops" / "p")  # a link to a link
    os.symlink("loop", box.home / "loop")
    folders = [box.home / "proj", box.home / "own" / "p", box.home / "hops" / "p"]
    box.servers("claude-code", {}, projects={str(folder): {} for folder in [*folders, box.home / "loop"]})
    touched.clear()
    told = box.answer(platform="darwin")
    assert told["folders"] == {"looked_in": 1, "skipped": 3} and told["apps"][0]["entries"] == []
    assert [path for path in touched if path.startswith((str(documents), str(box.home / "proj" / ".mcp.json")))] == [
        str(box.home / "proj" / ".mcp.json")  # what it links to, and not the file
    ]
    # Run in that folder, it reads the folder's own file, and still no other place's.
    box.answer(platform="darwin", cwd=str(documents / "p"))
    assert box.entry()["folder"] == "~/Documents/p"
    box.answer(platform="darwin", cwd=str(box.home / "proj"))
    assert box.app("claude-code")["entries"] == []
    assert box.answer(platform="linux")["folders"] == {"looked_in": 4, "skipped": 0}


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege there")
def test_nothing_an_entry_names_in_such_a_folder_is_looked_at(box, touched):
    documents = box.home / "Documents"
    server = box.uvx(CPERSONA_SERVICE_DIR=str(documents / "services")) | {"command": str(documents / "bin" / "cpersona"), "args": []}
    (documents / "bin").mkdir(parents=True)
    os.symlink(f"/x/{ai_apps.CPERSONA_PLUS_COMMAND}", documents / "bin" / "cpersona")
    box.write("Documents/settings.json", {"disabledMcpjsonServers": ["cpersona"]})
    box.write("proj/.mcp.json", {"mcpServers": {"cpersona": server}})
    (box.home / "proj" / ".claude").mkdir()
    os.symlink(documents / "settings.json", box.home / "proj" / ".claude" / "settings.json")
    box.servers("claude-code", {}, projects={str(box.home / "proj"): {}})
    touched.clear()
    told = box.answer(platform="darwin")
    assert [path for path in touched if path.startswith(str(documents))] == []
    assert box.entry()["started_by"] == "command" and box.entry()["on"] is True
    assert told["stores"][0]["service"]["state"] == "unknown"  # its files are in a folder not looked in
    assert told["folders"] == {"looked_in": 1, "skipped": 1}  # what was turned off there is not known
    box.answer(platform="linux")
    assert box.entry()["on"] is False and box.entry()["started_by"] == "cpersona_plus"


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege there")
def test_a_command_in_such_a_folder_is_not_followed_whatever_it_is_given(box, touched):
    folder = box.home / "Documents" / "bin"
    folder.mkdir(parents=True)
    os.symlink(f"/x/{ai_apps.CPERSONA_PLUS_COMMAND}", folder / "cpersona")
    box.servers("cursor", {"cpersona": {"command": str(folder / "cpersona"), "args": ["dashboard"]}})
    touched.clear()
    box.answer(platform="darwin")
    assert [path for path in touched if path.startswith(str(folder))] == [] and box.entry("cursor")["started_by"] == "command"


def test_two_spellings_of_a_store_that_is_not_looked_at_are_one(box, listener):
    # The service spells its key as the folder lists it, which is not looked at here.
    listed, typed = (str(box.home / "Documents" / name / "m.db") for name in ("Notes", "notes"))
    key = record(box, listener().port, env=box.uvx(db=listed)["env"])
    two(box, box.uvx(db=typed), box.uvx(db=str(box.home / "documents" / "NOTES" / "m.db")))
    assert box.codes(platform="darwin") == []
    assert [(row["key"], row["service"]["state"]) for row in box.told["stores"]] == [(key, "running")]
    assert box.told["stores"][0]["used_by"] == ["claude-code:user:cpersona", "codex:user:cpersona"]


def test_a_store_on_another_computer_is_not_asked_for(box, touched, listener):
    share, noted = "//host/share/m.db", "\\\\host\\other\\b.db"
    box.servers("cursor", {"files": words("uvx files")})
    running = {"key": "0" * 16, "store": share, "port": listener().port, "pid": 1, "token": "t", "proof": 1, "version": "2.7.0b1"}
    fileperms.makedirs_private(service.service_dir())
    service._write_info("0" * 16, running)
    box.write(".cpersona/stores.json", {"stores": [{"path": noted}]})
    box.answer(platform="win32")
    assert [path for path in touched if path.replace("\\", "/").startswith("//host")] == []
    assert [path for path in touched if "host" in path] == []
    assert {(row["key"], row["path"], row["there"]) for row in box.told["stores"]} >= {("0" * 16, None, None)}
    assert len(box.told["stores"]) == 2 and "host" not in box.text + json.dumps(box.told)


def test_a_folder_on_another_computer_is_not_opened(box, monkeypatch):
    box.servers("claude-code", {}, projects={"//host/share/p": {"mcpServers": {"cpersona": box.uvx()}}})
    monkeypatch.setattr(os.path, "isdir", lambda path, real=os.path.isdir: pytest.fail("asked") if "host" in str(path) else real(path))
    told = box.answer(platform="win32")
    assert told["folders"]["skipped"] == 1 and box.entry()["folder"] is None
    assert "host" not in box.text + json.dumps(told)


def test_grok_also_starts_the_servers_of_other_apps_unless_told_not_to(box):
    box.servers("grok", {})
    box.answer()
    assert box.app("grok")["also_starts"] == ["claude-code", "cursor"]
    assert "also starts the servers in the settings of: Claude Code, Cursor" in box.text
    box.servers("grok", {}, toml="[compat.claude]\nmcps = false")
    box.answer()
    assert box.app("grok")["also_starts"] == ["cursor"]
    box.servers("grok", {}, toml="[compat.cursor]\nmcps = 0")  # not the value that turns it off
    box.answer()
    assert box.app("grok")["also_starts"] == ["claude-code", "cursor"]


# --- the store and the settings an entry gives ----------------------------------------


@pytest.mark.parametrize(
    ("platform", "path", "kind"),
    [
        ("linux", "/x/m.db", "absolute"),
        ("linux", "~/m.db", "tilde"),
        ("linux", "m.db", "relative"),
        ("linux", "$HOME/m.db", "relative"),
        ("linux", "C:\\m.db", "relative"),
        ("linux", None, "not_set"),
        ("linux", "", "not_set"),
        ("linux", "${HOME}/m.db", "variable"),
        ("linux", "/x/${NAME}.db", "variable"),
        ("linux", ":memory:", "memory"),
        ("linux", "file:m.db", "uri"),
        ("win32", "C:\\x\\m.db", "absolute"),
        ("win32", "C:/x/m.db", "absolute"),
        ("win32", "C:m.db", "relative"),
        ("win32", "\\m.db", "relative"),
        ("win32", "/x/m.db", "relative"),
        ("win32", "%USERPROFILE%\\m.db", "relative"),
        ("win32", "\\\\host\\share\\m.db", "network"),
    ],
)
def test_a_store_is_named_by_kind_and_only_an_absolute_path_is_shown(box, platform, path, kind):
    server = box.uvx()
    server["env"]["CPERSONA_DB_PATH"] = path
    box.servers("cursor", {"cpersona": server})
    codes = box.codes(platform=platform)
    store = box.entry("cursor")["store"]
    assert store["kind"] == kind
    assert (store["path"] is not None) == (store["key"] is not None) == (kind == "absolute")
    assert ("store_path_not_fixed" in codes) == (kind in ("tilde", "relative", "not_set"))
    if kind != "absolute" and path:
        assert path not in box.text


@pytest.mark.parametrize("more", [{"envFile": "/x/.env"}, {"env_vars": ["CPERSONA_DB_PATH"]}, {"args": ["--env-file", "/x/.env", "cpersona"]}])
def test_settings_that_come_from_somewhere_else_are_not_judged(box, more):
    box.servers("codex", {"cpersona": {"command": "uvx", "args": ["cpersona"], "env": {}} | more})
    assert box.codes() == []
    told = box.entry("codex")
    assert (told["store"]["kind"], told["settings_told"], told["embedding"]) == ("variable", False, "not_told")


@pytest.mark.parametrize(
    ("env", "told"),
    [
        (None, True),
        ("x", False),
        ({"CPERSONA_DB_PATH": "m.db"}, True),  # told by its kind
        ({"CPERSONA_ACL_FILE": "/x/acl.json"}, True),
        ({"CPERSONA_ACL_FILE": "~/acl.json"}, True),
        ({"CPERSONA_ACL_FILE": ""}, True),
        ({"CPERSONA_ACL_FILE": "acl.json"}, False),  # by the folder the app starts in
        ({"CPERSONA_X_DIR": "x"}, False),
        ({"CPERSONA_RECALL_MODE": None}, True),
        ({"CPERSONA_RECALL_MODE": 5}, False),
    ],
)
def test_whether_every_setting_of_an_entry_is_told(box, env, told):
    box.servers("cursor", {"cpersona": {"command": "cpersona", "env": env}})
    box.answer()
    entry = box.entry("cursor")
    assert entry["settings_told"] is told and entry["carries_credentials"] is None
    assert entry["store"]["kind"] == {"x": "variable"}.get(str(env), "relative" if "DB_PATH" in str(env) else "not_set")


@pytest.mark.parametrize(
    ("env", "embedding"),
    [
        ({}, "own_service"),
        ({"EMBEDDING_MODE": ""}, "own_service"),
        ({"EMBEDDING_MODE": "http"}, "server"),
        ({"EMBEDDING_MODE": "api"}, "server"),
        ({"EMBEDDING_MODE": "none"}, "off"),
        # The CPERSONA_ name comes first, and an empty value is no value.
        ({"EMBEDDING_MODE": "http", "CPERSONA_EMBEDDING_MODE": "none"}, "off"),
        ({"EMBEDDING_MODE": "http", "CPERSONA_EMBEDDING_MODE": ""}, "server"),
        ({"EMBEDDING_MODE": "HTTP"}, "unsupported_mode"),
        ({"EMBEDDING_MODE": "${MODE}"}, "not_told"),
        ({"EMBEDDING_HTTP_URL": "http://x"}, "url_without_mode"),
        ({"CPERSONA_EMBEDDING_API_URL": "http://x"}, "url_without_mode"),
        ({"EMBEDDING_API_URL": ""}, "own_service"),
        ({"CPERSONA_VECTOR_SEARCH_MODE": "remote"}, "not_told"),
    ],
)
def test_the_embedding_an_entry_asks_for_is_read_as_the_server_reads_it(box, env, embedding):
    box.servers("cursor", {"cpersona": {"command": "cpersona", "env": env | {"CPERSONA_DB_PATH": box.db}}})
    box.answer()
    assert box.entry("cursor")["embedding"] == embedding


# --- each finding, and one step beside it ---------------------------------------------


def two(box, first, second, apps=("claude-code", "codex")):
    box.servers(apps[0], {"cpersona": first})
    box.servers(apps[1], {"cpersona": second})


def test_a_connected_computer_has_no_problem(box, monkeypatch, capfd, listener):
    record(box, listener().port)
    two(box, box.uvx(), box.uvx())
    code, out, err = run(monkeypatch, capfd, box=box)
    assert code == 0 and "Problems (0)" in out and "Notices" not in out and err == ""
    assert f"service: running, version {__version__}\n" in out and "used by: Claude Code, Codex\n" in out


def test_store_settings_differ(box, listener):
    two(box, box.uvx(), box.uvx(CPERSONA_RECALL_MODE="rsf"))
    assert box.codes() == ["store_settings_differ"]
    found = box.found("store_settings_differ")
    assert found["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]
    assert found["settings"] == ["CPERSONA_RECALL_MODE"] and found["store"] == service.service_key(box.db)
    assert "Claude Code and Codex open the same store" in found["says"] and "CPERSONA_RECALL_MODE differs." in found["says"]
    assert "running now" not in found["says"]
    # With a service: it is told which one it refuses, and that is not a second problem.
    record(box, listener().port)
    assert box.codes() == ["store_settings_differ"]
    assert box.found("store_settings_differ")["says"].endswith("The one running now refuses Codex.")
    assert box.told["stores"][0]["service"]["refuses"] == ["codex:user:cpersona"]


@pytest.mark.parametrize(
    "second",
    [
        {"CPERSONA_AGENT_ID": "x", "CPERSONA_TOOL_SURFACE": "full"},  # describe one connection
        {"CPERSONA_RECALL_MODE": ""},  # empty is unset
        {"CPERSONA_RECALL_MODE": "${MODE}"},  # not known
        {"CPERSONA_ACL_FILE": "acl.json"},  # another file for each app
    ],
)
def test_settings_that_agree_or_are_not_known_do_not_differ(box, second):
    two(box, box.uvx(), box.uvx(**second))
    assert box.codes() == []


def test_two_spellings_of_one_file_are_one_store(box):
    if os.name == "nt":
        pytest.skip("making a link needs a privilege there")
    os.symlink(box.home, box.home / "link")
    two(box, box.uvx(), box.uvx(db=str(box.home / "link" / "m.db")))
    assert box.codes() == [] and len(box.told["stores"]) == 1
    assert box.told["stores"][0]["path"] == "~/m.db"  # as the first of them spells it


def test_service_settings_differ(box, listener):
    record(box, listener().port, env=box.uvx(CPERSONA_RECALL_MODE="rsf")["env"])
    two(box, box.uvx(), box.uvx())
    assert box.codes() == ["service_settings_differ"]
    found = box.found("service_settings_differ")
    assert "Claude Code and Codex give now: CPERSONA_RECALL_MODE differs." in found["says"]
    assert f"service stop {found['store']}`" in found["next"]


@pytest.mark.parametrize("name", ["CPERSONA_ACL_FILE", "CPERSONA_RECALL_MODE"])
def test_a_setting_only_the_service_has_is_one_it_refuses_for(box, listener, name):
    record(box, listener().port, env=box.uvx(**{name: "/x"})["env"])
    box.servers("cursor", {"cpersona": box.uvx()})
    assert box.codes() == ["service_settings_differ"] and box.found("service_settings_differ")["settings"] == [name]


@pytest.mark.parametrize("change", ["ended", "older", "elsewhere"])
def test_a_service_that_refuses_no_one_is_not_told_to(box, listener, change, tmp_path):
    other = box.uvx(CPERSONA_RECALL_MODE="rsf")["env"]
    server = box.uvx()
    if change == "ended":
        port = listener(token="another").port
        record(box, port, env=other)
    elif change == "older":  # a client of a later version replaces it
        record(box, listener().port, env=other, version="2.7.0a2")
    else:  # its service's files are in a folder this command does not look in
        server = box.uvx(CPERSONA_SERVICE_DIR=str(tmp_path / "svc"))
        record(box, listener(token="another").port, env=other)
    box.servers("cursor", {"cpersona": server})
    assert box.codes() == []
    state = box.told["stores"][0]["service"]
    assert state["refuses"] == [] and state["state"] == {"ended": "not_running", "older": "running", "elsewhere": "unknown"}[change]


@pytest.mark.parametrize("folder", [".a", ".z", ".cpersona/services"])  # listed before it, after it, and it
@pytest.mark.parametrize("asked_about", [False, True])
def test_a_service_is_not_told_of_when_an_entry_keeps_its_files_elsewhere(box, monkeypatch, folder, asked_about):
    root = str(box.home / "Documents") if asked_about else str(box.home)
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", f"{root}/.cpersona/services")
    box.servers("cursor", {"cpersona": box.uvx(CPERSONA_SERVICE_DIR=f"{root}/x/../{folder}")})
    box.answer(platform="darwin")
    assert box.told["stores"][0]["service"]["state"] == ("not_running" if folder == ".cpersona/services" else "unknown")


def test_one_entry_elsewhere_leaves_what_is_known_of_the_service_the_others_use(box, monkeypatch, listener):
    record(box, listener().port)
    two(box, box.uvx(), box.uvx(CPERSONA_SERVICE_DIR=str(box.home / "elsewhere")))
    box.answer()
    assert box.told["stores"][0]["service"]["state"] == "running"

    def prove(*a):
        raise httpx.ReadTimeout("x")

    monkeypatch.setattr(service_proof, "prove", prove)
    box.answer()
    assert box.told["stores"][0]["service"]["state"] == "not_answering"


def test_a_record_that_is_not_named_by_a_key_is_no_service(box, listener):
    # Its name would be told to the user in a command to run.
    port = listener().port
    fileperms.makedirs_private(service.service_dir())
    for name, store in ((f"0 {CANARY}", box.db), ("1x", None), ("2" * 16, "/a\x00b")):
        service._write_info(name, {"key": name, "store": store, "port": port, "pid": 1, "token": "t", "proof": 1})
    assert box.answer()["stores"] == []
    key = record(box, port)  # listed after them, and there all the same
    service._write_info("f" * 16, {"key": "f" * 16, "store": 5, "port": port, "pid": 1, "token": "t", "proof": 1})
    box.answer()
    assert [(row["key"], row["path"], row["there"], row["noted"]) for row in box.told["stores"]] == [
        (key, "~/m.db", True, False),
        ("f" * 16, None, None, False),
    ]
    assert "a store whose path is not known or not shown (key ffffffffffffffff)\n" in box.text


def test_a_store_with_two_records_is_told_by_the_service_that_runs(box, listener):
    # An earlier version gave the store another key, and its record can be left behind.
    current = record(box, listener().port)
    for legacy in ("0" * 16, "f" * 16):  # listed before the current one, and after it
        stale = {"key": legacy, "store": box.db, "port": listener(token="another").port, "pid": 1, "token": "t", "proof": 1}
        service._write_info(legacy, stale)
    box.servers("cursor", {"cpersona": box.uvx(CPERSONA_RECALL_MODE="rsf")})
    assert box.codes() == ["service_settings_differ"]
    (store,) = box.told["stores"]
    assert store["key"] == current and store["service"]["state"] == "running"
    assert f"service stop {current}`" in box.found("service_settings_differ")["next"]


@pytest.mark.parametrize("spec", ["cpersona==2.6.19", "cpersona@2.7.0a1"])
def test_no_service_answers_or_refuses_a_release_from_before_it(box, listener, spec):
    # Each of these writes the store itself, whatever its settings.
    two(box, box.uvx(spec), box.uvx(spec, CPERSONA_RECALL_MODE="rsf"))
    assert box.codes() == []
    # With a service of a later release, that is the problem, and not a refusal.
    record(box, listener().port)
    assert box.codes() == ["old_version_shares_store"] * 2
    assert box.told["stores"][0]["service"]["refuses"] == []
    two(box, box.uvx("cpersona@2.7.0a2"), box.uvx("cpersona@2.7.0a2", CPERSONA_RECALL_MODE="rsf"))
    assert box.codes() == ["store_settings_differ"]


def hold(box):
    key = service.service_key(box.db)
    fileperms.makedirs_private(service.service_dir())
    resident.write_record(service.hold_path(key), {"key": key, "store": box.db, "held_at": 1.0})
    return key


def test_a_release_that_does_not_know_the_hold_is_not_told_as_stopped(box):
    hold(box)
    for spec in ("cpersona==2.6.19", "cpersona@2.7.0b1"):
        box.servers("cursor", {"cpersona": box.uvx(spec)})
        assert box.codes() == ["store_held"]
        found = box.found("store_held")
        assert "This does not stop Cursor: CPersona 2." in found["says"] and "opens and writes it all the same" in found["says"]
        assert "gets an error" not in found["says"] and "have them close Cursor first" in found["next"]
        assert found["entries"] == ["cursor:user:cpersona"]
    # One that names a release that knows it, and one that names none.
    box.servers("cursor", {"cpersona": box.uvx("cpersona==2.7.0")})
    box.answer()
    assert box.found("store_held")["says"].endswith("Cursor gets an error instead of its memory.")
    assert "close" not in box.found("store_held")["next"]
    box.servers("cursor", {"cpersona": box.uvx()})
    box.answer()
    assert "gets an error instead of its memory, unless the release Cursor starts" in box.found("store_held")["says"]
    box.servers("cursor", {})
    two(box, box.uvx("cpersona==2.7.0"), box.uvx("cpersona@2.7.0b1"))
    box.answer()
    assert "Claude Code gets an error" in box.found("store_held")["says"] and "does not stop Codex" in box.found("store_held")["says"]
    assert box.found("store_held")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]


def test_store_held(box):
    key = hold(box)
    # A store no entry opens is listed as held, and is no problem for an app.
    box.servers("cursor", {"cpersona": box.uvx(db=str(box.home / "other.db"))})
    open(box.home / "other.db", "w").close()
    assert box.codes() == []
    assert [row["held"] for row in box.told["stores"] if row["key"] == key] == [True]
    box.servers("cursor", {"cpersona": box.uvx()})
    assert box.codes() == ["store_held"]
    assert f"cpersona service start {key}" in box.found("store_held")["next"] and "Only if they ask" in box.found("store_held")["next"]


def test_an_older_release_beside_a_service_that_cannot_be_asked_is_not_a_finding(box, listener):
    old, port = box.uvx("cpersona==2.6.19"), listener(token=None).port
    record(box, port, proof=None)
    box.servers("cursor", {"cpersona": old})
    assert box.codes() == [] and box.told["stores"][0]["service"]["state"] == "unknown"
    box.servers("cursor", {})
    two(box, old, box.uvx())
    box.answer()
    assert "or is refused by it" not in box.found("old_version_shares_store")["says"]


def test_old_version_shares_store(box, listener):
    two(box, box.uvx("cpersona@2.7.0a1"), box.uvx("cpersona@2.7.0b1"))
    assert box.codes() == ["old_version_shares_store"]
    assert "the newer CPersona that Codex uses" in box.found("old_version_shares_store")["says"]
    for first, second in (("cpersona@2.7.0a2", "cpersona@2.7.0b1"), ("cpersona@2.6.0", "cpersona@2.6.0")):
        two(box, box.uvx(first), box.uvx(second))
        assert box.codes() == []
    # An entry that names no release may start the same one, so it is not called newer.
    two(box, box.uvx("cpersona==2.6.19"), box.uvx())
    assert box.codes() == ["old_version_shares_store"]
    found = box.found("old_version_shares_store")
    assert "Codex opens ~/m.db too, and the release started there is not named" in found["says"]
    assert "newer" not in found["says"] and "the version the others use" not in found["next"] and "check_update" in found["next"]
    two(box, box.uvx("cpersona@2.6.0"), box.uvx("cpersona@2.6.0"))
    record(box, listener().port)
    assert box.codes() == ["old_version_shares_store"] * 2


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_service_record_unusable(box, listener):
    key = record(box, listener().port)
    box.servers("cursor", {"cpersona": box.uvx()})
    assert box.codes() == []
    os.chmod(service._info_path(key), 0o644)
    assert box.codes() == ["service_record_unusable"]
    assert box.told["stores"][0]["service"] == {"state": "unknown", "version": None, "refuses": []}


def test_services_that_do_not_answer_are_asked_at_the_same_time(box, monkeypatch):
    import socket
    import time

    monkeypatch.setattr(service, "QUIET_PROOF_SECS", 0.5)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        for name in "abcdef":
            record(box, silent.getsockname()[1], env=box.uvx(db=str(box.home / name))["env"])
        began = time.monotonic()
        assert [row["state"] for row in service.known_services(count_as_use=False)] == ["not_answering"] * 6
        assert time.monotonic() - began < 2


def test_service_not_answering(box, monkeypatch):
    import socket

    monkeypatch.setattr(service, "QUIET_PROOF_SECS", 0.3)
    box.servers("cursor", {"cpersona": box.uvx()})
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port = silent.getsockname()[1]
        record(box, port)
        assert box.codes() == ["service_not_answering"]
    assert box.codes() == []  # nothing listens there now: the service has ended


@pytest.mark.parametrize(
    ("url", "refused"),
    [
        ("https://a.example/mcp", False),
        ("  https://a.example/mcp ", False),
        ("${URL}", False),
        ("http://127.0.0.1:8402/mcp", True),
        ("a.example", True),
        ("", True),
        (None, True),
    ],
)
def test_relay_address_refused(box, url, refused):
    box.servers("cursor", {"m": words("python -m cpersona.proxy_stdio", env={"CPERSONA_REMOTE_URL": url})})
    assert box.codes() == (["relay_address_refused"] if refused else [])
    if refused:
        assert ("unless the app gets CPERSONA_REMOTE_URL" in box.found("relay_address_refused")["says"]) == (not url)


@pytest.mark.parametrize(
    ("env", "more", "refused"),
    [
        ({}, {"envFile": "/x/.env"}, False),
        ({"CPERSONA_REMOTE_URL": "http://a.example"}, {"envFile": "/x/.env"}, True),
        ({}, {"env_vars": ["CPERSONA_REMOTE_URL"]}, False),
        ({"CPERSONA_REMOTE_URL": 5}, {}, False),  # there, and not read as text
    ],
)
def test_a_relay_whose_address_may_come_from_elsewhere_is_not_judged(box, env, more, refused):
    box.servers("cursor", {"m": words("python -m cpersona.proxy_stdio", env=env) | more})
    assert box.codes() == (["relay_address_refused"] if refused else [])


@pytest.mark.parametrize(
    ("env", "code"),
    [
        ({"EMBEDDING_MODE": "onnx"}, "embedding_mode_unsupported"),
        ({"EMBEDDING_MODE": None}, "embedding_url_without_mode"),
        ({"EMBEDDING_MODE": "none"}, "embedding_off"),
        ({"EMBEDDING_MODE": "api"}, None),
    ],
)
def test_what_an_entry_says_about_embedding(box, env, code):
    box.servers("cursor", {"cpersona": box.uvx(**env)})
    assert box.codes() == ([code] if code else [])
    if code == "embedding_mode_unsupported":
        assert box.found(code)["settings"] == ["EMBEDDING_MODE"] and "onnx" not in box.text


# --- the relay to a server registered in CPersona+ ---------------------------------

REMOTE = "r_7f3a9c2e"


class Registered:
    """CPersona+'s list of servers in the box's home, and the program it names. The list
    holds the canary wherever no reader of the doctor's answer should see it."""

    def __init__(self, box):
        self.box, self.list = box, box.home / ".cpersona" / "remotes.json"
        self.program = box.write("CPersona+.app/cpersona-plus", f"#!/bin/sh\n: > '{box.home}/was-run'\n")
        self.program.chmod(0o700)
        self.urls = {REMOTE: f"https://{CANARY.lower()}.example/memory", "r_00000001": "https://b.example"}
        self.save()

    def save(self, **over):
        rows = [{"id": id, "label": CANARY, "base_url": url} for id, url in self.urls.items()]
        self.write(json.dumps({"version": 1, "helper": str(self.program), "remotes": rows} | over))

    def write(self, text):
        self.box.write(".cpersona/remotes.json", text)
        self.list.chmod(0o600)


@pytest.fixture
def registered(box, monkeypatch):
    connected = []
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: connected.append(address))
    registered = Registered(box)
    yield registered
    # It read the list, and asked neither the app nor the server.
    assert not (box.home / "was-run").exists() and connected == []
    assert CANARY.casefold() not in (box.text + json.dumps(box.told)).casefold() and ".example" not in box.text + json.dumps(box.told)


@pytest.mark.parametrize("app", [app.id for app in ai_apps.APPS])
def test_a_relay_to_a_registered_server_is_told_with_its_id_in_every_app(box, registered, app):
    box.servers(app, {"cpersona": words(f"{PLUS} proxy --remote {REMOTE}")})
    assert box.codes() == []
    told = box.entry(app)
    assert (told["connection"], told["remote_id"], told["started_by"], told["sure"]) == ("relay", REMOTE, "cpersona_plus", True)
    assert (told["store"], told["embedding"], told["carries_credentials"]) == (None, None, False)
    # That what is saved there is in no store of this computer is said with the entry.
    assert (
        f"    cpersona: relay to a remote server registered in CPersona+ as {REMOTE}, carries credentials: no\n"
        "      store: the server's own, not one of this computer\n"
        "      made by CPersona+: leave it as it is; change it in that app\n"
    ) in box.text


@pytest.mark.parametrize(
    ("line", "started_by", "version"),
    [
        (f"cpersona proxy --remote {REMOTE}", "command", None),
        (f"/opt/x/bin/cpersona proxy --remote {REMOTE}", "command", None),
        (f"uvx cpersona@2.7.0 proxy --remote {REMOTE}", "uvx", "2.7.0"),
        (f"uvx --from cpersona==2.7.0 cpersona proxy --remote {REMOTE}", "uvx", "2.7.0"),
        (f"uvx --from cpersona python -m cpersona proxy --remote {REMOTE}", "uvx", None),
        (f"uv --directory /src/cpersona run cpersona proxy --remote {REMOTE}", "uv", None),
        (f"uv run -m cpersona proxy --remote {REMOTE}", "uv", None),
        (f"pipx run cpersona proxy --remote {REMOTE}", "pipx", None),
        (f"python3 -m cpersona proxy --remote {REMOTE}", "python", None),
        (f"python -mcpersona.__main__ proxy --remote {REMOTE}", "python", None),
        (f"python /src/cpersona/__main__.py proxy --remote {REMOTE}", "checkout", None),
        (f"/src/cpersona/__main__.py proxy --remote {REMOTE}", "checkout", None),
        (f"cmd /c cpersona proxy --remote {REMOTE}", "command", None),
    ],
)
def test_that_relay_is_recognised_however_it_is_started(box, registered, line, started_by, version):
    box.servers("cursor", {"memory": words(line)})
    assert box.codes() == []
    told = box.entry("cursor")
    assert (told["connection"], told["remote_id"], told["started_by"], told["version"]) == ("relay", REMOTE, started_by, version)
    # The words may also be one that cmd splits itself.
    box.servers("cursor", {"memory": {"command": "cmd", "args": ["/c", line]}})
    assert box.codes() == [] and box.entry("cursor")["remote_id"] == REMOTE


@pytest.mark.parametrize(
    "line",
    [
        "cpersona proxy",
        "cpersona proxy --remote",
        "cpersona proxy --remote r_7F3A9C2E",
        "cpersona proxy --remote r_7f3a9c2",
        f"cpersona proxy --remote {REMOTE} more",
        f"cpersona proxy --local {REMOTE}",
        f"cpersona doctor --remote {REMOTE}",
        f"cpersona --remote {REMOTE}",
        f"cpersona stdio --remote {REMOTE}",
        "cpersona stdio more",
        f"uvx cpersona proxy {REMOTE}",
        "python -m cpersona proxy --remote x",
        f"python -m cpersona.server proxy --remote {REMOTE}",
        "python /src/cpersona/__main__.py proxy --remote x",
        "python /src/cpersona/__main__.py dashboard",
    ],
)
def test_another_form_of_it_is_not_understood(box, registered, line):
    box.servers("cursor", {"cpersona": words(line)})
    assert box.codes() == ["entry_not_understood"]
    assert (box.entry("cursor")["connection"], box.entry("cursor")["remote_id"]) == ("unknown", None)


def test_the_settings_that_relay_does_not_read_are_no_address(box, registered):
    def relay(url):
        return words(f"cpersona proxy --remote {REMOTE}", env={"CPERSONA_REMOTE_URL": url})

    box.servers("claude-code", {"cpersona": relay("http://127.0.0.1:1/mcp")})
    assert box.codes() == []
    # Nor when the list does not give one: two entries for one server are not two memories.
    registered.list.unlink()
    two(box, relay("https://a.example/mcp"), relay("https://b.example/mcp"))
    assert box.codes() == ["relay_not_ready", "relay_not_ready"]


def test_a_registered_server_is_another_memory_than_a_store_here(box, registered):
    relay = words(f"cpersona proxy --remote {REMOTE}")
    two(box, box.uvx(), relay)
    assert box.codes() == ["memories_apart"]
    found = box.found("memories_apart")
    assert "1 store on this computer and 1 connection to a remote server are in use" in found["says"]
    assert found["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]
    # Two apps with one server share its memory, by its id or by its address.
    two(box, relay, relay)
    assert box.codes() == []
    two(box, relay, {"url": f"{registered.urls[REMOTE]}/mcp"})
    assert box.codes() == []
    two(box, relay, words("cpersona proxy --remote r_00000001"))
    assert box.codes() == ["memories_apart"] and "connections to 2 remote addresses" in box.found("memories_apart")["says"]
    # Where the app was does not change where the servers are.
    registered.save(helper="/gone/cpersona-plus")
    assert box.codes() == ["relay_not_ready", "relay_not_ready", "memories_apart"]
    # One that opens a store here is passed over, and those after it are looked at.
    two(box, box.uvx(), relay)
    assert box.codes() == ["relay_not_ready", "memories_apart"]


RELAYS = "The entry in Claude Code relays to a remote server registered in CPersona+, but"


@pytest.mark.parametrize("how", ["no list", "another id"])
def test_sentences_relay_not_ready_when_the_server_is_not_registered(box, registered, told, how):
    if how == "no list":
        registered.list.unlink()
    else:
        del registered.urls[REMOTE]
        registered.save()
    assert told("relay_not_ready", words(f"cpersona proxy --remote {REMOTE}")) == (
        f"{RELAYS} no server is registered there under its id. It answers each request with an error.",
        "Ask the user to open CPersona+ and choose again what Claude Code connects to. Do not give the entry a store on this computer in "
        "its place unasked: that is another memory than the server's.",
    )
    found = box.found("relay_not_ready")
    assert (found["level"], found["entries"], found["store"], found["settings"]) == ("problem", ["claude-code:user:cpersona"], None, [])
    # The entry is changed in the app that made it.
    assert told("relay_not_ready", words(f"{PLUS} proxy --remote {REMOTE}"))[1].endswith("it is changed in that app only.")


@pytest.mark.parametrize("text", ["{", "[]", '{"version": 2, "remotes": []}', "[" * 100_000, "\udcff"])
def test_sentences_relay_not_ready_when_the_list_cannot_be_read(box, registered, told, text):
    registered.write("")
    registered.list.write_bytes(text.encode("utf-8", "surrogateescape"))
    assert told("relay_not_ready", words(f"cpersona proxy --remote {REMOTE}")) == (
        f"{RELAYS} the list of those servers, ~/.cpersona/remotes.json, cannot be read. It answers each request with an error.",
        "Ask the user to open CPersona+ and to bring it and CPersona up to date. Do not write to the file.",
    )


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_sentences_relay_not_ready_when_others_can_reach_the_list(box, registered, told):
    registered.list.chmod(0o644)
    assert told("relay_not_ready", words(f"cpersona proxy --remote {REMOTE}")) == (
        f"{RELAYS} the list of those servers, ~/.cpersona/remotes.json, is not the user's private file and so is not used. It answers "
        "each request with an error.",
        "Ask the user whether the file is their own. If it is, and only its permissions were widened, propose to narrow them again "
        "(`chmod 600 ~/.cpersona/remotes.json` on macOS and Linux). Do not do it unasked: the file names a program that is run.",
    )
    assert stat.S_IMODE(registered.list.stat().st_mode) == 0o644


@pytest.mark.parametrize("helper", ["/gone/cpersona-plus", "cpersona-plus", None])
def test_sentences_relay_not_ready_when_the_app_is_not_there(box, registered, told, helper):
    registered.save(helper=helper)
    assert told("relay_not_ready", words(f"cpersona proxy --remote {REMOTE}")) == (
        f"{RELAYS} CPersona+, which keeps the sign-in to it, is not where it was last opened. It answers each request with an error.",
        "Ask the user to open CPersona+ once, or to install it again if it was removed.",
    )


@pytest.mark.parametrize("url", ["http://b.example", "https://me:secret@b.example", "https://b.example?key=1", None])
def test_sentences_relay_address_refused_for_a_registered_server(box, registered, told, url):
    registered.urls[REMOTE] = url
    registered.save()
    assert told("relay_address_refused", words(f"cpersona proxy --remote {REMOTE}")) == (
        f"{RELAYS} the address registered there is not an https address alone, so it sends nothing.",
        "Ask the user to open CPersona+ and to register the server again with its https address.",
    )
    assert box.found("relay_address_refused")["settings"] == [] and "secret" not in box.text


def test_what_keeps_a_relay_from_its_server_is_told_only_of_an_entry_that_is_on(box, registered):
    registered.list.unlink()
    box.servers("codex", {"cpersona": words(f"cpersona proxy --remote {REMOTE}", enabled=False)})
    assert box.codes() == ["no_entry"] and box.entry("codex")["remote_id"] == REMOTE


def test_an_app_in_a_folder_the_system_would_ask_about_is_not_looked_for(box, registered, touched):
    program = box.write("Downloads/CPersona+.app/cpersona-plus", "")
    registered.save(helper=str(program))
    box.servers("cursor", {"cpersona": words(f"cpersona proxy --remote {REMOTE}")})
    touched.clear()
    assert box.codes(platform="darwin") == []
    assert touched and [path for path in touched if path.startswith(str(box.home / "Downloads"))] == []
    # Whether it is there is not known, so nothing is said of it.
    program.unlink()
    assert box.codes(platform="darwin") == [] and box.codes(platform="linux") == ["relay_not_ready"]


def test_embedding_not_set_up(box):
    own = {"EMBEDDING_MODE": None, "EMBEDDING_HTTP_URL": None}
    bare = box.uvx(**own)
    brings = bare | {"args": ["--with", "cembedding[onnx]", "cpersona"]}
    box.servers("cursor", {"cpersona": bare})
    box.servers("codex", {"cpersona": brings})
    assert box.codes() == ["embedding_not_set_up"]
    found = box.found("embedding_not_set_up")
    assert found["entries"] == ["cursor:user:cpersona"]  # the model is there, and Codex brings the package
    assert "does not bring the cembedding package" in found["says"] and "embedding install" not in found["next"]
    box.servers("cursor", {"cpersona": {"command": "cpersona", "env": bare["env"]}})  # its package is not known
    assert box.codes() == []
    os.remove(embedding_model.record_path())
    box.servers("cursor", {"cpersona": {"command": PLUS, "env": bare["env"]}})
    assert box.codes() == ["embedding_not_set_up"]
    found = box.found("embedding_not_set_up")
    assert len(found["entries"]) == 2 and "the model is absent." in found["says"]
    assert "embedding install --yes`" in found["next"] and "changed in that app only" in found["next"]
    # Only Codex may start a release without that service: CPersona+ brings its own.
    assert "The release Codex starts is not named: up to 2.7.0b1 it has no such service." in found["says"]
    assert found["next"].startswith("Make sure first that Codex starts a release after 2.7.0b1")


def test_the_model_is_needed_by_an_entry_that_is_on_and_names_no_server(box):
    own = box.uvx("cpersona==2.7.0", **OWN)
    for server, needed in ((box.uvx(), False), (own, True), (own | {"enabled": False}, False)):
        box.servers("cursor", {"cpersona": server})
        box.answer()
        assert ("No entry here needs it." in box.text) is not needed


def test_a_release_without_an_embedding_service_of_its_own_is_not_told_to_fetch_the_model(box):
    own = {"EMBEDDING_MODE": None, "EMBEDDING_HTTP_URL": None}
    for spec, version in (("cpersona==2.6.19", "2.6.19"), ("cpersona@2.7.0b1", "2.7.0b1")):
        box.servers("cursor", {"cpersona": box.uvx(spec, **own)})
        assert box.codes() == ["embedding_not_set_up"]  # though the model is there
        found = box.found("embedding_not_set_up")
        assert f"CPersona {version} has no embedding service of its own" in found["says"]
        assert "a release after 2.7.0b1" in found["next"] and "embedding install" not in found["next"] and "cpersona[" not in found["next"]
        assert box.entry("cursor")["embedding"] == "no_own_service"
        box.servers("cursor", {"cpersona": box.uvx(spec)})  # with a server of the user's own
        assert box.codes() == []
    box.servers("cursor", {"cpersona": box.uvx("cpersona==2.7.0", **own)})
    box.answer()
    found = box.found("embedding_not_set_up")
    assert "is not named" not in found["says"] and "cpersona[embedding]" in found["next"]


def test_the_next_step_stops_only_the_service_of_the_store_concerned(box):
    own = {"EMBEDDING_MODE": None, "EMBEDDING_HTTP_URL": None}
    other = str(box.home / "b.db")
    open(other, "w").close()
    two(box, box.uvx("cpersona==2.7.0", **own), box.uvx(db=other))
    box.answer()
    found = box.found("embedding_not_set_up")
    assert f"service stop {service.service_key(box.db)}` once" in found["next"] and service.service_key(other) not in found["next"]
    two(box, box.uvx("cpersona==2.7.0", **own), box.uvx("cpersona==2.7.0", db=other, **own))
    box.answer()
    found = box.found("embedding_not_set_up")
    assert all(f"service stop {service.service_key(db)}`" in found["next"] for db in (box.db, other))
    # The store of an entry without a whole path is not known, nor which service to stop.
    box.servers("codex", {})
    box.servers("claude-code", {"cpersona": box.uvx("cpersona==2.7.0", db="m.db", **own)})
    box.answer()
    assert "service stop" not in box.found("embedding_not_set_up")["next"]


def test_an_entry_of_cpersona_plus_is_left_to_that_app_in_every_next_step(box):
    plus = {"command": PLUS, "env": {"CPERSONA_DB_PATH": box.db}}
    leave = "The entry in Claude Code was made by CPersona+: leave it as it is here, it is changed in that app only."
    two(box, plus, box.uvx())
    box.answer()
    found = box.found("store_settings_differ")
    assert found["next"].startswith("Propose to change the entry in Codex to match the one in Claude Code") and found["next"].endswith(leave)
    assert "both entries" not in found["next"]
    for env, code in (({}, "store_path_not_fixed"), ({"CPERSONA_DB_PATH": box.db, "EMBEDDING_HTTP_URL": "x"}, "embedding_url_without_mode")):
        two(box, plus | {"env": env}, words("uvx files"))
        box.answer()
        assert box.found(code)["next"].endswith(leave)
    two(box, box.uvx(), box.uvx(CPERSONA_RECALL_MODE="rsf"))
    box.answer()
    assert "CPersona+" not in box.found("store_settings_differ")["next"]


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege there")
def test_an_entry_of_cpersona_plus_is_known_through_a_link(box):
    command = box.write(f"data/{ai_apps.CPERSONA_PLUS_COMMAND}", "")
    (box.home / "bin").mkdir()
    os.symlink(command, box.home / "bin" / "cpersona")
    box.servers("cursor", {"cpersona": {"command": str(box.home / "bin" / "cpersona")}})
    box.answer()
    assert box.entry("cursor")["started_by"] == "cpersona_plus"
    box.servers("cursor", {"cpersona": {"command": str(box.home / "bin" / "cpersona"), "args": ["dashboard"]}})
    box.answer()
    assert (box.entry("cursor")["sure"], box.entry("cursor")["started_by"]) == (False, "cpersona_plus")


def test_no_entry_and_no_app_found(box):
    assert box.codes() == ["no_app_found"]
    assert "Any app that takes MCP servers" in box.found("no_app_found")["next"]
    box.servers("cursor", {"files": words("uvx files")})
    assert box.codes() == ["no_entry"]
    assert "Found: Cursor." in box.found("no_entry")["says"]
    # One that could not be read may have it.
    box.write(CLAUDE, "{")
    assert box.codes() == ["settings_unreadable"]


def test_memories_apart(box):
    remote = {"url": "https://a.example"}
    two(box, box.uvx(), remote)
    assert box.codes() == ["memories_apart"]
    assert "1 store on this computer and 1 connection to a remote server are in use" in box.found("memories_apart")["says"]
    open(box.home / "b.db", "w").close()
    two(box, box.uvx(), box.uvx(db=str(box.home / "b.db")))
    assert box.codes() == ["memories_apart"] and "2 stores on this computer are" in box.found("memories_apart")["says"]
    two(box, remote, {"url": "https://A.example:443/"})  # one address, spelled in two ways
    assert box.codes() == []
    two(box, {"url": "http://a.example"}, {"url": "http://a.example:80"})
    assert box.codes() == []
    for unknown in ("a.example", "https://${HOST}", "https://a.example:port", "https://a.example/${PATH}"):  # not told apart from others
        two(box, remote, {"url": unknown})
        assert box.codes() == [], unknown
    two(box, {"url": "a.example"}, {"url": "b.example"})
    assert box.codes() == []
    two(box, remote, {"url": "https://a.example/other"})
    assert box.codes() == ["memories_apart"]
    found = box.found("memories_apart")
    assert "connections to 2 remote addresses are in use" in found["says"] and "can still lead to one server" in found["says"]
    assert "example" not in box.text + json.dumps(box.told)
    # One that comes from the app's environment is not known to be another.
    relay = words("python -m cpersona.proxy_stdio", env={"CPERSONA_REMOTE_URL": "${URL}"})
    two(box, remote, relay)
    assert box.codes() == []
    two(box, remote, relay | {"env": {"CPERSONA_REMOTE_URL": "https://b.example"}})
    assert box.codes() == ["memories_apart"]
    two(box, box.uvx(), relay)
    assert box.codes() == ["memories_apart"]
    # A store in memory is each app's own, and ends with it.
    two(box, box.uvx(), box.uvx(db=":memory:"))
    assert box.codes() == ["memories_apart"]
    assert "1 store on this computer and 1 store kept in memory only are in use" in box.found("memories_apart")["says"]
    assert box.found("memories_apart")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]
    two(box, box.uvx(db=":memory:"), box.uvx(db=":memory:"))
    assert box.codes() == ["memories_apart"]
    box.servers("codex", {})
    assert box.codes() == []


def test_several_entries(box):
    box.servers("cursor", {"cpersona": box.uvx(), "memory": box.uvx()})
    assert box.codes() == ["several_entries"]
    assert "Cursor starts CPersona 2 times: cpersona and memory." in box.found("several_entries")["says"]
    # In a project's folder the entry of the same name takes the wider one's place.
    box.servers("cursor", {"cpersona": box.uvx()})
    box.write("work/.cursor/mcp.json", {"mcpServers": {"cpersona": box.uvx()}})
    assert box.codes() == []
    box.write("work/.cursor/mcp.json", {"mcpServers": {"memory": box.uvx()}})
    assert box.codes() == ["several_entries"]
    os.remove(box.home / "work/.cursor/mcp.json")
    # Another folder's entry is not there together with it.
    for folder in ("other", "zother"):
        (box.home / folder).mkdir()
        box.servers("claude-code", {"cpersona": box.uvx()}, projects={str(box.home / folder): {"mcpServers": {"memory": box.uvx()}}})
        assert box.codes() == []


def test_store_not_there(box):
    os.remove(box.db)
    box.servers("cursor", {"cpersona": box.uvx()})
    assert box.codes() == ["store_not_there"]
    assert "~/m.db, which Cursor names," in box.found("store_not_there")["says"]
    assert not os.path.exists(box.db)


def test_plugin_without_entry_and_twice(box):
    settings = {"enabledPlugins": {"cpersona@cpersona": True, "cpersona@cpersona-plus": False, "other@cpersona": True}}
    box.write(".claude/settings.json", settings)
    box.servers("claude-code", {"cpersona": box.uvx()})
    assert box.codes() == [] and box.app("claude-code")["plugin"] == {"state": "on", "from": ["cpersona"]}
    box.write(".claude/settings.json", {"enabledPlugins": {"cpersona@cpersona@x": True}})
    box.answer()
    assert box.app("claude-code")["plugin"] == {"state": "on", "from": ["other"]}
    box.write(".claude/settings.json", {"enabledPlugins": {"cpersona@cpersona": False, "cpersona@cpersona-plus": False}})
    assert box.codes() == [] and box.app("claude-code")["plugin"] == {"state": "off", "from": ["cpersona", "cpersona-plus"]}
    settings["enabledPlugins"]["cpersona@cpersona-plus"] = True
    box.write(".claude/settings.json", settings)
    assert box.codes() == ["plugin_twice"]
    box.servers("claude-code", {})
    box.servers("codex", {"cpersona": box.uvx()}, toml='[plugins."cpersona@cpersona"]\nenabled = false')
    box.write(".claude/settings.json", {"enabledPlugins": {"cpersona@cpersona": True}})
    assert box.codes() == ["plugin_without_entry"]
    box.write(CLAUDE, "{")  # which may have one
    assert box.codes() == ["settings_unreadable"]
    box.servers("claude-code", {})
    assert box.app("codex")["plugin"] == {"state": "off", "from": ["cpersona"]}
    for row in ("", "enabled = true", "enabled = 0"):  # on unless it says false
        box.servers("codex", {"cpersona": box.uvx()}, toml=f'[plugins."cpersona@cpersona"]\n{row}')
        box.answer()
        assert box.app("codex")["plugin"] == {"state": "on", "from": ["cpersona"]}
    box.write(box.file("codex"), "{")
    box.servers("antigravity", {})
    box.answer()
    assert box.app("codex")["plugin"] == {"state": "unknown", "from": []} and box.app("antigravity")["plugin"] is None
    assert "    plugin: not known\n" in box.text
    os.remove(box.home / box.file("antigravity"))
    box.servers("codex", {"cpersona": box.uvx()})
    # An entry that may be CPersona gives the plugin its tools, if it is.
    box.servers("claude-code", {"cpersona": words("/home/me/start-memory.sh")})
    assert box.codes() == ["entry_not_understood"]
    box.servers("claude-code", {})
    box.write(".claude/settings.json", "{")
    assert box.codes() == [] and box.app("claude-code")["plugin"]["state"] == "unknown"


def test_the_stores_noted_are_listed_with_when_they_were_used(box):
    box.write(
        ".cpersona/stores.json",
        {"stores": [{"path": box.db, "last_used": "2026-12-01T00:00:00+00:00", "settings": {"EMBEDDING_API_KEY": CANARY}}, {"path": "/gone.db"}]},
    )
    told = box.answer()
    (store,) = told["stores"]
    assert (store["path"], store["noted"], store["there"], store["last_used"]) == ("~/m.db", True, True, "2026-12-01T00:00:00+00:00")
    assert "last noted 2026-12-01T00:00:00+00:00" in box.text and CANARY not in box.text


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("~/m.db", "not known (the path starts with ~)"),
        ("m.db", "not known (the path is not absolute)"),
        ("", "not known (no path is given)"),
        ("${X}", "not known (the path comes from the app or its environment)"),
        (":memory:", "in memory, for this app alone"),
        ("file:x", "named by a file: address"),
        ("//host/m.db", "on another computer"),
        ("C:\\a\u202eb.db", "a path that is not shown"),
        ("C:\\m.db", "C:\\m.db"),
    ],
)
def test_the_text_says_what_is_known_of_a_store_that_is_not_shown(box, path, line):
    box.servers("cursor", {"cpersona": {"command": "cpersona", "env": {"CPERSONA_DB_PATH": path}}})
    box.answer(platform="win32")
    assert f"\n    cpersona: on this computer, started by the cpersona command, version not named\n      store: {line}\n" in box.text


@pytest.mark.parametrize("fails", [OSError, ValueError])
def test_a_path_the_system_cannot_resolve_has_no_store(box, monkeypatch, fails):
    def service_key(path):
        raise fails(CANARY)

    monkeypatch.setattr(service, "service_key", service_key)
    box.servers("cursor", {"cpersona": box.uvx()})
    box.write(".cpersona/stores.json", {"stores": [{"path": box.db}]})
    assert box.codes() == [] and box.told["stores"] == []
    assert box.entry("cursor")["store"] == {"kind": "absolute", "path": "~/m.db", "key": None}


@pytest.mark.parametrize(("missing", "beside"), [(None, True), ("not installed", False)])
def test_whether_the_embedding_package_is_beside_this_command_is_told(box, monkeypatch, missing, beside):
    monkeypatch.setattr(embedding_model, "package_missing", lambda: missing)
    assert box.answer()["embedding"]["package_beside_this_command"] is beside


# --- each sentence, written out ------------------------------------------------------
#
# What an agent does next it takes from these words, so each finding is compared whole,
# for one entry and for more, where the wording follows their number.

FILES = {"command": "uvx", "args": ["files"]}  # another server, under its own name
OWN = {"EMBEDDING_MODE": None, "EMBEDDING_HTTP_URL": None}
LEAVE_ONE = " The entry in Claude Code was made by CPersona+: leave it as it is here, it is changed in that app only."
LEAVE_TWO = (
    " The entries in Claude Code and Codex were made by CPersona+: leave them as they are here, they are changed in that app only."
)


@pytest.fixture
def told(box, monkeypatch):
    """The one finding ``code`` about ``servers``, those of Claude Code, Codex and Cursor
    in this order: what it says, and the next step. ``cpersona`` names the command in it."""
    monkeypatch.setattr(update_check, "detect_install", lambda: {"method": "pip"})

    def finding(code, *servers, **places):
        for app, server in itertools.zip_longest(("claude-code", "codex", "cursor"), servers):
            if server is not None:
                box.servers(app, {"files" if server is FILES else "cpersona": server})
            elif (box.home / box.file(app)).exists():
                os.remove(box.home / box.file(app))
        box.answer(**places)
        found = box.found(code)
        return found["says"], found["next"]

    return finding


def test_sentences_settings_unreadable(box, told):
    box.write(box.file("antigravity"), "{")
    assert told("settings_unreadable") == (
        "The settings file of Antigravity is there but could not be read, so whether CPersona is connected in Antigravity is not known.",
        "Run this again in a moment: the app may have been writing the file. If it stays, ask the user to open the app and see whether "
        "it reports an error in its settings. Do not write to the file, and do not open it in the conversation: it can hold tokens.",
    )


def test_sentences_store_settings_differ(box, told, listener):
    key = service.service_key(box.db)
    after = f"When it is changed, restart the apps and run `cpersona service stop {key}` once. The values are not shown here."
    rsf = box.uvx(CPERSONA_RECALL_MODE="rsf")
    assert told("store_settings_differ", box.uvx(), rsf) == (
        "Claude Code and Codex open the same store with different settings: CPERSONA_RECALL_MODE differs. One CPersona service answers "
        "both, and it refuses the app whose settings are not its own.",
        f"Ask the user which value is meant, then give both entries the same one, or leave it out of both. {after}",
    )
    # The third agrees with the first, and the second differs from both in a setting the third does not have.
    record(box, listener().port)
    second = box.uvx(CPERSONA_RECALL_MODE="rsf", CPERSONA_FTS_ENABLED="false")
    assert told("store_settings_differ", box.uvx(), second, box.uvx()) == (
        "Claude Code, Codex and Cursor open the same store with different settings: CPERSONA_FTS_ENABLED and CPERSONA_RECALL_MODE "
        "differ. One CPersona service answers them all, and it refuses the app whose settings are not its own. The one running now "
        "refuses Codex.",
        f"Ask the user which value is meant, then give the entries the same one, or leave it out of all of them. {after}",
    )
    told("store_settings_differ", box.uvx(), rsf, second)
    assert box.found("store_settings_differ")["says"].endswith("The one running now refuses Codex and Cursor.")
    # Of those CPersona+ made, the others follow it.
    plus = {"command": PLUS, "env": box.uvx()["env"]}
    assert told("store_settings_differ", plus, rsf, second)[1] == (
        "Propose to change the entries in Codex and Cursor to match the one in Claude Code: a setting that is not among the names of the "
        f"one in Claude Code is left out. {after}{LEAVE_ONE}"
    )
    assert told("store_settings_differ", plus, plus, rsf)[1] == (
        "Propose to change the entry in Cursor to match those in Claude Code and Codex: a setting that is not among the names of those in "
        f"Claude Code and Codex is left out. {after}{LEAVE_TWO}"
    )
    assert told("store_settings_differ", plus, plus | {"env": rsf["env"]})[1] == (
        f"Ask the user which value is meant, then give both entries the same one, or leave it out of both. {after}{LEAVE_TWO}"
    )


def test_sentences_service_settings_differ(box, told, listener):
    key = record(box, listener().port, env=box.uvx(CPERSONA_RECALL_MODE="rsf", **{f"CPERSONA_{CANARY}": "1"})["env"])
    comes_back = "If it comes back, something else opens this store with other settings, such as an app this command does not know."
    assert told("service_settings_differ", box.uvx(**{f"CPERSONA_{CANARY}": "1"})) == (
        "The CPersona service running for ~/m.db was started with other settings than Claude Code gives now: CPERSONA_RECALL_MODE "
        "differs. As its entry is written, it refuses it.",
        f"If the entry holds what the user wants, restart the app and run `cpersona service stop {key}` once: the next use starts it "
        f"with the settings written there. {comes_back}",
    )
    assert told("service_settings_differ", box.uvx(CPERSONA_RECALL_MODE="rsf"))[0] == (
        "The CPersona service running for ~/m.db was started with other settings than Claude Code gives now: 1 setting whose name is not "
        "shown differs. As its entry is written, it refuses it."
    )
    # The third does not say what one of its settings is, so it is not compared.
    assert told("service_settings_differ", box.uvx(), box.uvx(), box.uvx(CPERSONA_RECALL_MODE="${MODE}")) == (
        "The CPersona service running for ~/m.db was started with other settings than Claude Code and Codex give now: "
        "CPERSONA_RECALL_MODE and 1 setting whose name is not shown differ. As their entries are written, it refuses them.",
        f"If the entries hold what the user wants, restart the apps and run `cpersona service stop {key}` once: the next use starts it "
        f"with the settings written there. {comes_back}",
    )
    assert box.found("service_settings_differ")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]
    more = {f"CPERSONA_{CANARY}{n}": "1" for n in "ab"} | {"CPERSONA_RECALL_MODE": "rsf"}
    record(box, listener().port, env=box.uvx(**more)["env"])
    assert "CPERSONA_RECALL_MODE and 2 settings whose names are not shown differ. " in told("service_settings_differ", box.uvx())[0]


def test_sentences_store_held(box, told):
    key = hold(box)
    stopped = "CPersona is stopped for ~/m.db: the user stopped it, and it stays stopped until they start it."
    start = f"Only if they ask for it, run `cpersona service start {key}`"
    knows, old, older = box.uvx("cpersona==2.7.0"), box.uvx("cpersona==2.7.0b1"), box.uvx("cpersona==2.6.19")
    assert told("store_held", knows) == (
        f"{stopped} Claude Code gets an error instead of its memory.",
        f"Tell the user. {start}, then reconnect CPersona in the app.",
    )
    assert told("store_held", knows, knows) == (
        f"{stopped} Claude Code and Codex get an error instead of their memory.",
        f"Tell the user. {start}, then reconnect CPersona in the apps.",
    )
    assert told("store_held", knows, box.uvx())[0] == (
        f"{stopped} Claude Code and Codex get an error instead of their memory, unless the release Codex starts, which the entry does not "
        "name, is 2.7.0b1 or earlier: such a one opens the store and writes it all the same."
    )
    assert told("store_held", box.uvx(), box.uvx())[0] == (
        f"{stopped} Claude Code and Codex get an error instead of their memory, unless the release Claude Code and Codex start, which the "
        "entries do not name, is 2.7.0b1 or earlier: such a one opens the store and writes it all the same."
    )
    assert told("store_held", old) == (
        f"{stopped} This does not stop Claude Code: CPersona 2.7.0b1 does not know that a store is kept stopped, and opens and writes it "
        "all the same.",
        f"Tell the user. If the store was stopped to copy or repair its file, have them close Claude Code first. {start}.",
    )
    assert told("store_held", old, old)[0] == (
        f"{stopped} This does not stop Claude Code and Codex: CPersona 2.7.0b1 does not know that a store is kept stopped, and opens and "
        "writes it all the same."
    )
    assert told("store_held", older, old, knows) == (
        f"{stopped} Cursor gets an error instead of its memory. This does not stop Claude Code and Codex: CPersona 2.6.19 and 2.7.0b1 do "
        "not know that a store is kept stopped, and open and write it all the same.",
        "Tell the user. If the store was stopped to copy or repair its file, have them close Claude Code and Codex first. "
        f"{start}, then reconnect CPersona in the app.",
    )


def test_sentences_old_version_shares_store(box, told, listener):
    old, new = box.uvx("cpersona==2.6.19"), box.uvx("cpersona==2.7.0")
    starts = "The entry in Claude Code starts CPersona 2.6.19, from before one service served a store."
    assert told("old_version_shares_store", old, new) == (
        f"{starts} It writes ~/m.db beside the newer CPersona that Codex uses, or is refused by it.",
        "Propose to the user to update the entry in Claude Code to the version the others use, then restart Claude Code.",
    )
    # The third names no release, so nothing is said of which it uses.
    assert told("old_version_shares_store", old, new, box.uvx())[0].endswith("the newer CPersona that Codex uses, or is refused by it.")
    assert told("old_version_shares_store", old, new, new)[0] == (
        f"{starts} It writes ~/m.db beside the newer CPersona that Codex and Cursor use, or is refused by it."
    )
    assert told("old_version_shares_store", old, box.uvx()) == (
        f"{starts} Codex opens ~/m.db too, and the release started there is not named: if it is a later one, both write the store at "
        "once.",
        "Find out which release Codex starts (the check_update tool says it there, as `running`), then propose to the user to name one "
        "release in every entry of the store and to restart the apps.",
    )
    assert told("old_version_shares_store", old, box.uvx(), box.uvx()) == (
        f"{starts} Codex and Cursor open ~/m.db too, and the release started there is not named: if it is a later one, both write the "
        "store at once.",
        "Find out which release Codex and Cursor start (the check_update tool says it there, as `running`), then propose to the user to "
        "name one release in every entry of the store and to restart the apps.",
    )
    record(box, listener().port)
    beside_service = (
        f"{starts} It writes ~/m.db beside the CPersona service that runs for it, or is refused by it.",
        "Propose to the user to update the entry in Claude Code to the version of that service, then restart Claude Code.",
    )
    assert told("old_version_shares_store", old) == beside_service
    assert told("old_version_shares_store", old, box.uvx()) == beside_service
    assert box.found("old_version_shares_store")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]


def test_sentences_about_the_record_of_a_service(box, told, monkeypatch):
    key, asked = record(box, 9), []

    def prove(*a):
        asked.append(a)
        raise httpx.ReadTimeout("x")

    monkeypatch.setattr(service_proof, "prove", prove)
    assert told("service_not_answering", box.uvx()) == (
        "The CPersona service recorded for ~/m.db did not answer in time. It may be busy.",
        f"Run this again in a minute. If it stays, ask the user before running `cpersona service stop {key}`; the next use starts it "
        "again.",
    )
    assert asked == [(9, "t", 4.0)]  # Windows takes 2 seconds to refuse a port nothing listens on

    def load_info(key):
        raise service._UnusableRecord("x")

    monkeypatch.setattr(service, "_load_info", load_info)
    assert told("service_record_unusable", box.uvx()) == (
        "The record of the CPersona service for ~/m.db cannot be trusted, so the apps do not use it, and whether the service runs is not "
        "known.",
        "Show the user the section on files in the local service guide (docs/local-service.md), and let them decide. Do not delete the "
        "record or change its permissions without asking.",
    )
    # An app whose service keeps its files elsewhere does not use that record.
    elsewhere = box.uvx(CPERSONA_SERVICE_DIR=str(box.home / "elsewhere"))
    told("service_record_unusable", box.uvx(), elsewhere)
    assert box.found("service_record_unusable")["entries"] == ["claude-code:user:cpersona"]
    box.servers("claude-code", {})
    assert box.codes() == []


def test_sentences_store_not_there(box, told):
    os.remove(box.db)
    after = (
        "After a new installation this is expected. Otherwise ask the user whether the path is right, and compare it with the stores "
        "listed above."
    )
    assert told("store_not_there", box.uvx()) == (
        "~/m.db, which Claude Code names, is not there yet. CPersona makes a new, empty store at the first use.",
        after,
    )
    assert told("store_not_there", box.uvx(), box.uvx()) == (
        "~/m.db, which Claude Code and Codex name, is not there yet. CPersona makes a new, empty store at the first use.",
        after,
    )
    # One whose path is not shown is told by its key.
    key = service.service_key(f"{box.home}/a\u202eb.db")
    assert told("store_not_there", box.uvx(db=f"{box.home}/a\u202eb.db"))[0].startswith(f"The store with key {key}, which Claude Code names,")


@pytest.mark.parametrize(
    ("path", "how", "unless"),
    [
        ("~/m.db", "names its store with ~, which CPersona does not expand", ""),
        ("m.db", "names its store by a path that is not absolute", ""),
        ("", "does not name its store", ", unless the app gets CPERSONA_DB_PATH from its environment"),
    ],
)
def test_sentences_store_path_not_fixed(box, told, path, how, unless):
    assert told("store_path_not_fixed", {"command": "cpersona", "env": {"CPERSONA_DB_PATH": path}}) == (
        f"The entry in Claude Code {how}. It opens a different, probably empty, store that depends on the folder the app starts "
        f"in{unless}.",
        "Ask the user which store Claude Code should open, and write its whole path in CPERSONA_DB_PATH. Do not delete any store that was "
        "made meanwhile: it can hold memories.",
    )
    found = box.found("store_path_not_fixed")
    assert (found["entries"], found["store"], found["settings"]) == (["claude-code:user:cpersona"], None, ["CPERSONA_DB_PATH"])


@pytest.mark.parametrize(("url", "unless"), [("http://a.example", ""), (None, ", unless the app gets CPERSONA_REMOTE_URL from its environment")])
def test_sentences_relay_address_refused(box, told, url, unless):
    assert told("relay_address_refused", words("python -m cpersona.proxy_stdio", env={"CPERSONA_REMOTE_URL": url} if url else {})) == (
        "The entry in Claude Code relays to a remote CPersona but gives no https address the relay can use, so it sends "
        f"nothing{unless}.",
        "Ask the user for the server's https address and have them put it in the entry's CPERSONA_REMOTE_URL themselves. For a server on "
        "this same computer, use the cpersona command in place of the relay.",
    )
    found = box.found("relay_address_refused")
    assert (found["entries"], found["store"], found["settings"]) == (["claude-code:user:cpersona"], None, ["CPERSONA_REMOTE_URL"])


def test_sentences_about_the_embedding_mode(box, told):
    for name in ("EMBEDDING_MODE", "CPERSONA_EMBEDDING_MODE"):
        assert told("embedding_mode_unsupported", box.uvx(**{name: "onnx"})) == (
            "The entry in Claude Code gives an embedding mode that CPersona does not have, so CPersona does not start there.",
            "Set the mode to http, api or none, or remove it together with the address so that CPersona runs its own embedding service, "
            "which a release after 2.7.0b1 has. Ask the user which.",
        )
        found = box.found("embedding_mode_unsupported")
        assert (found["entries"], found["store"], found["settings"]) == (["claude-code:user:cpersona"], service.service_key(box.db), [name])
    assert told("embedding_url_without_mode", box.uvx(EMBEDDING_MODE=None)) == (
        "The entry in Claude Code names an embedding server but no embedding mode, so the server is not used and search is by words "
        "only.",
        "Set CPERSONA_EMBEDDING_MODE to http (api for an OpenAI-compatible server), or remove the address and a CPersona after 2.7.0b1 "
        "can run a server itself. Every entry of the same store has to get the same change.",
    )
    found = box.found("embedding_url_without_mode")
    assert (found["store"], found["settings"]) == (service.service_key(box.db), ["CPERSONA_EMBEDDING_MODE"])
    after = "This is a supported choice. Tell the user what it costs and offer to turn it on; change nothing if they meant it."
    then = "CPersona then finds a memory only by the words it has in common with the question."
    off = box.uvx(EMBEDDING_MODE="none")
    assert told("embedding_off", off) == (f"Claude Code has search by meaning turned off. {then}", after)
    assert told("embedding_off", off, off) == (f"Claude Code and Codex have search by meaning turned off. {then}", after)


def test_sentences_embedding_not_set_up(box, told):
    key = service.service_key(box.db)
    leaves = "leaves search by meaning to CPersona's own embedding service, which is not ready"
    leave = "leave search by meaning to CPersona's own embedding service, which is not ready"
    entry = (
        'Have every uvx entry of the store run `uvx --from "cpersona[embedding]" cpersona`, with a release that the entry names '
        'written inside the quotes, as in `"cpersona[embedding]==2.7.0"`. Restart the apps'
    )
    put = f"{entry} and run `cpersona service stop {key}` once."
    fetch = "Ask the user to agree to the download (about 0.6 GB), then run `cpersona embedding install --yes`."
    bare = box.uvx("cpersona==2.7.0", **OWN)
    brings = bare | {"args": ["--from", "cpersona[embedding]==2.7.0", "cpersona"]}
    # The model is there and the package is not.
    assert told("embedding_not_set_up", bare) == (
        f"Claude Code {leaves}: the entry in Claude Code does not bring the cembedding package. Search is by words only.",
        put,
    )
    assert told("embedding_not_set_up", bare, bare) == (
        f"Claude Code and Codex {leave}: the entries in Claude Code and Codex do not bring the cembedding package. Search is by words "
        "only.",
        put,
    )
    assert told("embedding_not_set_up", bare | {"env": {}})[1] == f"{entry}."
    # The model is not there either.
    os.remove(embedding_model.record_path())
    assert told("embedding_not_set_up", brings) == (f"Claude Code {leaves}: the model is absent. Search is by words only.", fetch)
    assert told("embedding_not_set_up", brings, bare) == (
        f"Claude Code and Codex {leave}: the model is absent and the entry in Codex does not bring the cembedding package. Search is by "
        "words only.",
        f"{fetch} {put}",
    )
    # Which release starts is not known, and an earlier one has no such service.
    unnamed = brings | {"args": ["--with", "cembedding[onnx]", "cpersona"]}
    check = "The check_update tool says it there, as `running`. If not, propose to name a later one in every entry of the store."
    check = f"a release after 2.7.0b1: t{check[1:]}"
    assert told("embedding_not_set_up", unnamed) == (
        f"Claude Code {leaves}: the model is absent. Search is by words only. The release Claude Code starts is not named: up to 2.7.0b1 "
        "it has no such service.",
        f"Make sure first that Claude Code starts {check} {fetch}",
    )
    told("embedding_not_set_up", {"command": "cpersona", "env": bare["env"]})
    assert "The release Claude Code starts is not named" in box.found("embedding_not_set_up")["says"]
    assert told("embedding_not_set_up", unnamed, unnamed, brings) == (
        f"Claude Code, Codex and Cursor {leave}: the model is absent. Search is by words only. The release Claude Code and Codex start is "
        "not named: up to 2.7.0b1 it has no such service.",
        f"Make sure first that Claude Code and Codex start {check} {fetch}",
    )
    assert box.found("embedding_not_set_up")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona", "cursor:user:cpersona"]


def test_sentences_about_a_release_without_an_embedding_service(box, told):
    old, older = (box.uvx(f"cpersona=={version}", **OWN) for version in ("2.7.0b1", "2.6.19"))

    def after(releases):
        return (
            "Ask the user which they want: a release after 2.7.0b1, whose CPersona runs a server itself, or an embedding server of their "
            "own, named with CPERSONA_EMBEDDING_MODE and its address. Every entry of the same store has to get the same change. Do not "
            f"fetch the embedding model before that: CPersona {releases} not use it."
        )

    assert told("embedding_not_set_up", old) == (
        "Claude Code names no embedding server, and CPersona 2.7.0b1 has no embedding service of its own. Search is by words only.",
        after("2.7.0b1 does"),
    )
    assert told("embedding_not_set_up", old, old) == (
        "Claude Code and Codex name no embedding server, and CPersona 2.7.0b1 has no embedding service of its own. Search is by words "
        "only.",
        after("2.7.0b1 does"),
    )
    assert told("embedding_not_set_up", old, older) == (
        "Claude Code and Codex name no embedding server, and CPersona 2.7.0b1 and 2.6.19 have no embedding service of their own. Search "
        "is by words only.",
        after("2.7.0b1 and 2.6.19 do"),
    )
    assert box.found("embedding_not_set_up")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]


def test_sentences_no_app_found_and_no_entry(box, told):
    assert told("no_app_found") == (
        "None of the AI apps this command knows was found on this computer.",
        "Ask the user which AI app they use. Any app that takes MCP servers can use CPersona; the getting started guide has the entry.",
    )
    first = (
        "Ask the user first whether they use CPersona as a connector of their account or on another computer: this command cannot see "
        "that. "
    )
    last = (
        "If not, go on with the installation and ask which apps to connect. If stores are listed above, ask whether one of them is the "
        "memory to use, and do not start a new one unasked."
    )
    none = "No AI app found here has CPersona connected in its settings."
    off = box.uvx() | {"enabled": False}
    assert told("no_entry", FILES) == (f"{none} Found: Claude Code.", first + last)
    assert told("no_entry", words("docker run cpersona", enabled=False)) == (f"{none} Found: Claude Code.", first + last)
    assert told("no_entry", FILES, off) == (
        f"{none} Found: Claude Code and Codex. Codex has an entry that is turned off.",
        f"{first}Ask too whether the entry that is turned off should be turned on again. {last}",
    )
    assert told("no_entry", off, off) == (
        f"{none} Found: Claude Code and Codex. Claude Code and Codex have entries that are turned off.",
        f"{first}Ask too whether the entries that are turned off should be turned on again. {last}",
    )
    assert told("no_entry", FILES, FILES, FILES)[0] == f"{none} Found: Claude Code, Codex and Cursor."


def test_sentences_memories_apart(box, told):
    after = (
        "Ask the user whether that is meant. If not, agree on one of them before changing an entry, and move the memories of the others "
        "into it first."
    )

    def apart(what, seen=""):
        return (
            f"The AI apps do not share one memory: {what} are in use. What is saved through one is not found through another.{seen}",
            after,
        )

    other = str(box.home / "b.db")
    open(other, "w").close()
    remote, second = ({"url": f"https://{name}.example/mcp"} for name in "ab")
    here, there, memory = box.uvx(), box.uvx(db=other), box.uvx(db=":memory:")
    unseen = " Two addresses can still lead to one server, which this command cannot see."
    assert told("memories_apart", here, there) == apart("2 stores on this computer")
    assert told("memories_apart", here, remote) == apart("1 store on this computer and 1 connection to a remote server")
    assert told("memories_apart", here, remote, remote) == apart("1 store on this computer and 1 connection to a remote server")
    assert told("memories_apart", remote, second) == apart("connections to 2 remote addresses", unseen)
    assert told("memories_apart", here, remote, second) == apart("1 store on this computer and connections to 2 remote addresses")
    assert told("memories_apart", memory, memory) == apart("2 stores kept in memory only")
    assert told("memories_apart", memory, remote, second) == apart("1 store kept in memory only and connections to 2 remote addresses")
    assert told("memories_apart", here, memory, remote) == apart(
        "1 store on this computer, 1 store kept in memory only and 1 connection to a remote server"
    )
    assert box.found("memories_apart")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona", "cursor:user:cpersona"]
    # One whose store is not known is not counted.
    told("memories_apart", here, there, box.uvx(db="m.db"))
    assert box.found("memories_apart")["entries"] == ["claude-code:user:cpersona", "codex:user:cpersona"]


def test_sentences_entry_not_understood(box, told):
    says = (
        "Claude Code has an entry that may be CPersona, but it is started in a way this command does not know, so its version and its store "
        "are not known. It may not be CPersona."
    )
    after = "Ask the user what it is. Do not change or replace it, and do not add another CPersona to Claude Code until it is known."
    unsure = words("/home/me/start-memory.sh")
    assert told("entry_not_understood", unsure, box.uvx()) == (says, after)
    assert told("entry_not_understood", unsure) == (
        says,
        f"{after} Nothing else here is surely CPersona, so ask before anything is installed: it may hold the user's memories.",
    )
    assert box.found("entry_not_understood")["entries"] == ["claude-code:user:cpersona"]


def test_sentences_several_entries(box, told):
    box.servers("cursor", {"cpersona": box.uvx(), "a.b": box.uvx(), "memory": box.uvx()})
    box.answer()
    found = box.found("several_entries")
    assert found["says"] == (
        "Cursor starts CPersona 3 times: cpersona, (name not shown) and memory. The agent sees the same tools more than once and can save "
        "to the wrong one."
    )
    assert found["next"] == "Ask the user which entry to keep, and propose to remove the others with the app's own command."
    assert found["entries"] == ["cursor:user:cpersona", "cursor:user:#2", "cursor:user:memory"]


def test_sentences_about_the_plugin(box, told):
    box.write(".claude/settings.json", {"enabledPlugins": {"cpersona@cpersona": True}})
    assert told("plugin_without_entry", FILES, box.uvx()) == (
        "CPersona's plugin is on in Claude Code, but no CPersona entry was found there. Its reminders ask the agent to use tools it may not "
        "have.",
        "Ask the user whether CPersona reaches Claude Code another way, such as a connector or a remote server under another name. If not, "
        "propose to connect it.",
    )
    after = "Ask the user which one to keep. If one came with CPersona+, let that app decide."
    for names, often in ((("cpersona", "cpersona-plus"), "twice"), (("cpersona", "cpersona-plus", "x"), "more than twice")):
        box.write(".claude/settings.json", {"enabledPlugins": {f"cpersona@{name}": True for name in names}})
        assert told("plugin_twice", box.uvx()) == (
            f"CPersona's plugin is on {often} in Claude Code, so the agent gets every reminder that many times.",
            after,
        )


def test_the_entries_of_one_app_are_told_apart_by_name_and_folder(box, told):
    off = box.uvx(EMBEDDING_MODE="none")
    box.servers("claude-code", {"cpersona": off, "memory": off})
    box.answer()
    assert box.found("embedding_off")["says"].startswith("Claude Code (cpersona) and Claude Code (memory) have search by meaning turned off.")
    projects = {str(box.cwd): {"mcpServers": {"mine": off}}, "/Volumes/a\u202eb": {"mcpServers": {"x.y": off}}}
    box.servers("claude-code", {"cpersona": off}, projects=projects)
    box.servers("codex", {"cpersona": off})
    box.answer(platform="darwin")
    assert box.found("embedding_off")["says"].startswith(
        "Claude Code (cpersona), Claude Code (mine in ~/work), Claude Code (name not shown in a folder not shown) and Codex have search "
        "by meaning turned off."
    )
    assert box.found("embedding_off")["entries"] == [
        "claude-code:user:cpersona", "claude-code:local:mine@~/work", "claude-code:local:#3@#3", "codex:user:cpersona",
    ]  # fmt: skip


def rich(box, monkeypatch, listener):
    """The answer about a computer with nearly every kind of line the text can have."""
    monkeypatch.setattr(update_check, "detect_install", lambda: {"method": "pip"})
    box.places = dataclasses.replace(box.places, platform="darwin", cwd=None)
    # A service that refuses Codex, one that cannot be asked, two stores kept stopped,
    # one of them without its path, and one in a folder that is not looked in.
    old, held, asked = (str(box.home / path) for path in ("old.db", "held.db", "Documents/a.db"))
    open(old, "w").close()
    record(box, listener().port)
    record(box, listener(token=None).port, env=box.uvx(db=old)["env"], proof=None, version=None)
    for key, store in ((service.service_key(held), held), ("f" * 16, None)):
        resident.write_record(service.hold_path(key), {"key": key, "store": store, "held_at": 1.0})
    noted = [{"path": box.db, "last_used": "2026-12-01T00:00:00+00:00"}, {"path": old}, {"path": asked}]
    box.write(".cpersona/stores.json", {"stores": noted})
    for folder in ("other", "Documents", ".cursor"):
        (box.home / folder).mkdir()
    box.servers(
        "claude-code",
        {
            "cpersona": box.uvx("cpersona==2.7.0"),
            "mem.ory": words("docker run cpersona"),
            "old": words("python -m cpersona", enabled=False, env={"CPERSONA_DB_PATH": "~/m.db"}),
            "bridge": {"url": "https://a.example/mcp"},
        },
        projects={
            str(box.home / "other"): {"mcpServers": {"cpersona": {"command": PLUS, "env": {"CPERSONA_DB_PATH": box.db + "x"}}}},
            "/Volumes/a\u202eb": {"mcpServers": {"cpersona": words("uv run cpersona", enabled=False)}},
            str(box.home / "Documents"): {},
        },
    )
    box.write(".claude/settings.json", {"enabledPlugins": {"cpersona@cpersona": True}})
    box.servers("codex", {"cpersona": box.uvx(CPERSONA_RECALL_MODE="rsf")}, toml='[plugins."cpersona@cpersona"]\nenabled = false')
    box.write(box.file("claude-desktop"), "{")
    remotes = {"a": {"url": "https://a.example"}, "b": {"url": "https://b.example"}, "cpersona": {"url": "https://c.example/mcp"}}
    box.servers("vscode", remotes)
    token = {"CPERSONA_REMOTE_URL": "https://c.example/mcp", "CPERSONA_AUTH_TOKEN": "t"}
    box.servers("grok", {"cpersona": words("python -m cpersona.proxy_stdio", env=token)})
    return box.answer()


def test_the_whole_text_about_a_computer_with_much_to_say(box, monkeypatch, listener):
    rich(box, monkeypatch, listener)
    m, mx, old, asked, held = (
        service.service_key(str(box.home / path)) for path in ("m.db", "m.dbx", "old.db", "Documents/a.db", "held.db")
    )
    assert box.text == f"""\
CPersona {__version__}, started by an installed package. This is the version of this command; the apps may start another.

AI apps
  Claude Code (~/.claude.json)
    cpersona: on this computer, started by uvx, version 2.7.0
      store: ~/m.db
      settings: CPERSONA_DB_PATH, EMBEDDING_HTTP_URL, EMBEDDING_MODE
    (name not shown): started in a way this command does not know; may not be CPersona
    old, turned off: on this computer, started by python -m, version not named
      store: not known (the path starts with ~)
      settings: CPERSONA_DB_PATH
    cpersona (local, in ~/other): on this computer, started by CPersona+, version not named
      store: ~/m.dbx
      made by CPersona+: leave it as it is; change it in that app
      settings: CPERSONA_DB_PATH
    cpersona (local, in a folder not shown), turned off: on this computer, started by uv, version not named
      store: not known (no path is given)
    plugin: on
    1 other server here is reached by address under another name; it could be a CPersona.
  Codex (~/.codex/config.toml)
    cpersona: on this computer, started by uvx, version not named
      store: ~/m.db
      settings: CPERSONA_DB_PATH, CPERSONA_RECALL_MODE, EMBEDDING_HTTP_URL, EMBEDDING_MODE
    plugin: off
  Claude Desktop (~/Library/Application Support/Claude/claude_desktop_config.json)
    its settings could not be read
  Cursor (~/.cursor/mcp.json, not there)
    no CPersona entry
  VS Code (~/Library/Application Support/Code/User/mcp.json)
    cpersona: remote server, carries credentials: no
    2 other servers here are reached by address under another name; any of them could be a CPersona.
  Grok Build (~/.grok/config.toml)
    cpersona: relay to a remote server, carries credentials: yes
      settings: CPERSONA_AUTH_TOKEN, CPERSONA_REMOTE_URL
    also starts the servers in the settings of: Claude Code, Cursor
  Not found: Antigravity

Stores
  ~/m.db (key {m})
    service: running, version {__version__}; refuses Codex
    used by: Claude Code, Codex; last noted 2026-12-01T00:00:00+00:00
  ~/m.dbx (key {mx}), not there
    service: not running
    used by: Claude Code
  ~/old.db (key {old})
    service: not known
    used by: no entry found here
  ~/Documents/a.db (key {asked}), not looked for: the system could have asked for permission
    service: not running
    used by: no entry found here
  ~/held.db (key {held}), not there
    service: not running; kept stopped by the user
    used by: no entry found here
  a store whose path is not known or not shown (key ffffffffffffffff)
    service: not running; kept stopped by the user
    used by: no entry found here

Embedding model for CPersona's own embedding service
  bge-m3-int8: ready (~/.cembedding/models/bge-m3-int8).

Problems (2)
  [settings_unreadable] The settings file of Claude Desktop is there but could not be read, so whether CPersona is connected in Claude Desktop is not known.
    Next: Run this again in a moment: the app may have been writing the file. If it stays, ask the user to open the app and see whether it reports an error in its settings. Do not write to the file, and do not open it in the conversation: it can hold tokens.
  [store_settings_differ] Claude Code and Codex open the same store with different settings: CPERSONA_RECALL_MODE differs. One CPersona service answers both, and it refuses the app whose settings are not its own. The one running now refuses Codex.
    Next: Ask the user which value is meant, then give both entries the same one, or leave it out of both. When it is changed, restart the apps and run `cpersona service stop {m}` once. The values are not shown here.

Notices (3)
  [entry_not_understood] Claude Code has an entry that may be CPersona, but it is started in a way this command does not know, so its version and its store are not known. It may not be CPersona.
    Next: Ask the user what it is. Do not change or replace it, and do not add another CPersona to Claude Code until it is known.
  [memories_apart] The AI apps do not share one memory: 2 stores on this computer and 1 connection to a remote server are in use. What is saved through one is not found through another.
    Next: Ask the user whether that is meant. If not, agree on one of them before changing an entry, and move the memories of the others into it first. The entry in Claude Code was made by CPersona+: leave it as it is here, it is changed in that app only.
  [store_not_there] ~/m.dbx, which Claude Code names, is not there yet. CPersona makes a new, empty store at the first use.
    Next: After a new installation this is expected. Otherwise ask the user whether the path is right, and compare it with the stores listed above. The entry in Claude Code was made by CPersona+: leave it as it is here, it is changed in that app only.

What this cannot see
  - Connectors added in an account, such as those of claude.ai: they are kept there and not on this computer.
  - What is behind a remote connection, ssh, a container or a virtual machine: its version, its store and whether it answers. Also, 3 servers reached by address have other names, and any of them could be a CPersona.
  - Settings of project folders it did not look in: it looked in 1, and skipped 2 for which the system could have asked for permission or gone to another computer. Nor did it look at the files of 1 store for which the system could have asked for permission or gone to another computer. Run it in a project's folder to have that one read.
  - AI apps it does not know. It knows Claude Code, Codex, Claude Desktop, Cursor, VS Code, Antigravity and Grok Build.
  - Settings an app gets from the environment it was started in, and not from its settings file.
  - Whether an app is connected at this moment or has the server turned off in its own window, and whether search by meaning works: ask in that app, with the check_health tool.

Nothing was changed, started or stopped. No token or address is shown, and no setting's value but the path of a store."""


def test_a_settings_file_whose_path_is_not_shown_is_told_as_such(box):
    box.write("a\u202eb/config.toml", "")
    box.answer(environ={"PATH": "", "CODEX_HOME": str(box.home / "a\u202eb")})
    assert box.app("codex")["settings_file"] is None and "\n  Codex (a file whose path is not shown)\n" in box.text


def test_the_whole_text_about_an_empty_computer(box, monkeypatch):
    monkeypatch.setattr(update_check, "detect_install", lambda: {"method": "uvx"})
    monkeypatch.setattr(embedding_model, "status", lambda: {"model": "a-model", "state": "absent", "dir": "a-model"})
    box.answer(cwd=None)
    assert box.text == f"""\
CPersona {__version__}, started by uvx. This is the version of this command; the apps may start another.

AI apps
  Not found: Claude Code, Codex, Claude Desktop, Cursor, VS Code, Antigravity, Grok Build

Stores
  none known

Embedding model for CPersona's own embedding service
  a-model: absent (path not shown). No entry here needs it.

Problems (1)
  [no_app_found] None of the AI apps this command knows was found on this computer.
    Next: Ask the user which AI app they use. Any app that takes MCP servers can use CPersona; the getting started guide has the entry.

What this cannot see
  - Connectors added in an account, such as those of claude.ai: they are kept there and not on this computer.
  - What is behind a remote connection, ssh, a container or a virtual machine: its version, its store and whether it answers.
  - Settings of project folders it did not look in: it looked in 0. Run it in a project's folder to have that one read.
  - AI apps it does not know. It knows Claude Code, Codex, Claude Desktop, Cursor, VS Code, Antigravity and Grok Build.
  - Settings an app gets from the environment it was started in, and not from its settings file.
  - Whether an app is connected at this moment or has the server turned off in its own window, and whether search by meaning works: ask in that app, with the check_health tool.

Nothing was changed, started or stopped. No token or address is shown, and no setting's value but the path of a store."""


# --- the command -------------------------------------------------------------------


def test_the_shape_of_the_answer(box):
    box.servers("cursor", {"cpersona": box.uvx(EMBEDDING_MODE="none")})
    told = box.answer()
    assert told["format"] == 1
    assert set(told) == {"format", "cpersona", "apps", "apps_not_found", "stores", "embedding", "folders", "problems", "cannot_see"}
    assert set(told["cpersona"]) == {"version", "started_by", "managed_by"}
    assert set(told["apps"][0]) == {"id", "name", "settings", "settings_file", "entries", "other_remote_servers", "also_starts", "plugin"}
    assert set(box.entry("cursor")) == {
        "id", "name", "settings_file", "scope", "folder", "on", "recognised_by", "sure", "connection", "started_by", "version", "store",
        "settings", "settings_told", "embedding", "carries_credentials", "remote_id",
    }  # fmt: skip
    assert set(told["stores"][0]) == {"key", "path", "there", "noted", "last_used", "held", "service", "used_by"}
    assert set(told["embedding"]) == {"model", "state", "dir", "package_beside_this_command"}
    assert set(told["problems"][0]) == {"code", "level", "says", "next", "entries", "store", "settings"}
    assert [row["code"] for row in told["cannot_see"]] == [
        "connectors", "other_computers", "other_folders", "other_apps", "inherited_settings", "working_now",
    ]  # fmt: skip


def test_problems_come_before_notices_and_both_forms_tell_all(box, monkeypatch, capfd):
    os.remove(box.db)
    box.servers("cursor", {"cpersona": box.uvx(), "memory": box.uvx(db="m.db"), "x": words("docker run cpersona")})
    _, text, _ = run(monkeypatch, capfd, box=box)
    code, out, _ = run(monkeypatch, capfd, "--json", box=box)
    rows = json.loads(out)["problems"]
    assert code == 1
    assert [row["code"] for row in rows] == ["store_path_not_fixed", "entry_not_understood", "several_entries", "store_not_there"]
    assert all(f"[{row['code']}] {row['says']}\n    Next: {row['next']}" in text for row in rows)
    assert "Problems (1)" in text and "Notices (3)" in text


def test_the_json_answer_is_laid_out_to_be_read(box, monkeypatch, capfd):
    # Names are written as they are, and not as escapes.
    box.servers("cursor", {"cpersona": box.uvx(db=str(box.home / "m\u00e9moire.db"))})
    _, out, _ = run(monkeypatch, capfd, "--json", box=box)
    assert out.startswith('{\n  "format": 1,\n  "cpersona": {\n    "version": ') and '"path": "~/m\u00e9moire.db"' in out


def test_a_notice_alone_is_not_a_problem(box, monkeypatch, capfd):
    os.remove(box.db)
    box.servers("cursor", {"cpersona": box.uvx()})
    code, out, _ = run(monkeypatch, capfd, box=box)
    assert code == 0 and "[store_not_there]" in out


@pytest.mark.parametrize("argv", [[CANARY], ["--" + CANARY], ["--json", CANARY], ["--json=" + CANARY]])
def test_a_wrong_argument_looks_at_nothing_and_is_not_repeated(monkeypatch, capfd, argv):
    monkeypatch.setattr(doctor, "examine", lambda places: pytest.fail("looked"))
    code, out, err = run(monkeypatch, capfd, *argv)
    assert code == 2 and out == "" and err.count("\n") == 1 and CANARY not in err


def test_help_and_a_missing_home_folder(monkeypatch, capfd, box, tmp_path):
    monkeypatch.setattr(doctor, "examine", lambda places: pytest.fail("looked"))
    code, out, err = run(monkeypatch, capfd, "--help")
    assert code == 0 and out.startswith("usage: cpersona doctor [--json]") and err == ""
    box.places = dataclasses.replace(box.places, home=str(tmp_path / "none"))
    code, out, err = run(monkeypatch, capfd, box=box)
    assert (code, out, err) == (2, "", "cpersona doctor: there is no home folder to look in\n")


def test_the_logging_it_turns_off_is_on_again_after_it(monkeypatch, capfd, box):
    before = logging.root.manager.disable
    logging.disable(logging.DEBUG)  # a level of the caller's own, to tell it is put back
    seen = []
    monkeypatch.setattr(doctor, "examine", lambda places: seen.append(logging.root.manager.disable) or 1 / 0)
    try:
        assert run(monkeypatch, capfd, box=box)[0] == 2
        assert seen == [logging.CRITICAL] and logging.root.manager.disable == logging.DEBUG
    finally:
        logging.disable(before)


@pytest.mark.parametrize(
    ("method", "managed_by", "started", "command"),
    [
        ("uvx", "", "started by uvx", f"`uvx cpersona@{__version__}"),
        ("checkout", "", "started by a checkout", "`python -m cpersona"),
        ("pip", "", "started by an installed package", "`cpersona"),
        ("managed", "CPersona+", "started by CPersona+", "`cpersona"),
    ],
)
def test_the_next_steps_name_the_command_as_it_was_started(box, monkeypatch, method, managed_by, started, command):
    monkeypatch.setattr(update_check, "detect_install", lambda: {"method": method, "command": CANARY, "note": CANARY})
    monkeypatch.setattr(config, "MANAGED_BY", managed_by)
    two(box, box.uvx(), box.uvx(CPERSONA_RECALL_MODE="rsf"))
    box.answer()
    assert f"{command} service stop {service.service_key(box.db)}`" in box.found("store_settings_differ")["next"]
    assert started in box.text.splitlines()[0]
    assert box.told["cpersona"] == {"version": __version__, "started_by": method, "managed_by": managed_by or None}


def test_every_code_has_a_test_that_finds_it():
    # A code nothing here raises would be a promise no test keeps.
    with open(__file__, encoding="utf-8") as file:
        text = file.read()
    assert [code for code in doctor.CODES if text.count(f'"{code}"') == 0] == []
