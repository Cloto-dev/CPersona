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

import dataclasses
import json
import logging
import os
import stat
import subprocess
import sys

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
        "version": "2.7.0b1",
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
        (words("uvx cpersona>=2.6"), "local", "uvx", None),
        (words("uvx --from cpersona==2.7.0a2 cpersona"), "local", "uvx", "2.7.0a2"),
        (words("uvx --from=cpersona@2.7.0a2 --python 3.13 cpersona"), "local", "uvx", "2.7.0a2"),
        (words("uvx --from git+https://example.com/x/cpersona cpersona"), "local", "uvx", None),
        (words("uvx --with cembedding[onnx]==1.0 -p3.13 -q cpersona"), "local", "uvx", None),
        (words("uvx --from cpersona python -m cpersona"), "local", "uvx", None),
        (words("/x/uv tool run cpersona@2.7.0b1"), "local", "uvx", "2.7.0b1"),
        (words("uv --directory /src/cpersona run --frozen cpersona"), "local", "uv", None),
        (words("uv run -m cpersona"), "local", "uv", None),
        (words("uv run python -m cpersona.proxy_stdio"), "relay", "uv", None),
        (words("pipx run --spec cpersona==2.7.0b1 cpersona"), "local", "pipx", "2.7.0b1"),
        (words("python3 -m cpersona"), "local", "python", None),
        (words("/venv/bin/python3.13 -X utf8 -P -m cpersona"), "local", "python", None),
        (words("py -3.13 -m cpersona"), "local", "python", None),
        (words("python /src/cpersona/server.py"), "local", "checkout", None),
        (words("python C:\\src\\cpersona\\server.py"), "local", "checkout", None),
        (words("python -m cpersona.proxy_stdio"), "relay", "python", None),
        (words("python /src/cpersona/cpersona/proxy_stdio.py"), "relay", "checkout", None),
        (words("cmd /c uvx cpersona@2.7.0b1"), "local", "uvx", "2.7.0b1"),
        ({"command": "cmd.exe", "args": ["/d", "/c", "uvx cpersona"]}, "local", "uvx", None),
        (words(PLUS), "local", "cpersona_plus", None),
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
        "npx -y @x/server-filesystem /home/me/repos/cpersona",
        "python -m http.server",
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
    ],
)
def test_an_entry_that_is_not_sure_is_told_and_nothing_is_said_about_its_store(box, name, server, recognised_by):
    box.servers("cursor", {name: server})
    codes = box.codes()
    told = box.entry("cursor")
    assert (told["recognised_by"], told["sure"], told["connection"]) == (recognised_by, False, "unknown")
    assert told["store"] is None and told["embedding"] is None and told["carries_credentials"] is None
    # Neither connected (so there is no entry) nor compared.
    assert codes == ["no_entry", "entry_not_understood"]
    assert "may not be CPersona" in box.text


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
    box.servers("cursor", {"cpersona": box.uvx(CPERSONA_TRANSPORT="stdio")})
    assert "entry_not_understood" not in box.codes() and box.entry("cursor")["connection"] == "local"


@pytest.mark.parametrize(
    ("app", "off"),
    [("codex", {"enabled": False}), ("antigravity", {"disabled": True}), ("grok", {"enabled": False})],
)
def test_an_entry_that_is_off_is_listed_and_raises_nothing(box, app, off):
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
        ("a" * 21, False),
        ("a-" * 32, True),
        ("a-" * 32 + "a", False),
        ("\ud800", False),
    ],
)
def test_a_name_is_shown_only_when_it_is_plainly_one(name, shown):
    assert ai_apps.shown_name(name) == (name if shown else None)


@pytest.mark.parametrize(
    ("platform", "home", "path", "shown"),
    [
        ("linux", "/home/me", "/home/me/a.db", "~/a.db"),
        ("linux", "/home/me", "/home/me", "~"),
        ("linux", "/home/me", "/home/meg/a.db", "/home/meg/a.db"),
        ("linux", "/", "/data/a.db", "/data/a.db"),
        ("linux", "/home/me", "a.db", None),
        ("linux", "/home/me", "https://host/a", None),
        ("linux", "/home/me", "/a\u202eb", None),
        ("linux", "/home/me", None, None),
        ("win32", "C:\\Users\\Me", "c:/users/me/a.db", "~/a.db"),
        ("win32", "C:\\Users\\Me", "C:\\Users\\Me\\a.db", "~\\a.db"),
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
    assert told["~/m.db"]["service"] == {"state": "running", "version": "2.7.0b1", "refuses": []}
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
    ["", "{", "[]", "5", "null", '"text"', "\x00\x01", '{"mcpServers": []}', '{"mcpServers": "x"}', '{"a": ' + "[" * 200_000, '{"a": ' + "9" * 5000 + "}"],
    ids=lambda content: content[:20],
)
def test_a_file_that_is_no_settings_file_is_unreadable(box, content):
    box.write(CLAUDE, content)
    assert box.codes() == ["settings_unreadable"]


def test_a_file_that_cannot_be_opened_or_is_too_large_is_unreadable(box, monkeypatch):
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
    assert box.codes() == ["no_entry", "entry_not_understood"]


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
    assert "service: running, version 2.7.0b1\n" in out and "used by: Claude Code, Codex\n" in out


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


def test_service_settings_differ(box, listener):
    record(box, listener().port, env=box.uvx(CPERSONA_RECALL_MODE="rsf")["env"])
    two(box, box.uvx(), box.uvx())
    assert box.codes() == ["service_settings_differ"]
    found = box.found("service_settings_differ")
    assert "Claude Code and Codex give now: CPERSONA_RECALL_MODE differs." in found["says"]
    assert f"service stop {found['store']}`" in found["next"]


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


def test_store_held(box):
    key = service.service_key(box.db)
    fileperms.makedirs_private(service.service_dir())
    resident.write_record(service.hold_path(key), {"key": key, "store": box.db, "held_at": 1.0})
    # A store no entry opens is listed as held, and is no problem for an app.
    box.servers("cursor", {"cpersona": box.uvx(db=str(box.home / "other.db"))})
    open(box.home / "other.db", "w").close()
    assert box.codes() == []
    assert [row["held"] for row in box.told["stores"] if row["key"] == key] == [True]
    box.servers("cursor", {"cpersona": box.uvx()})
    assert box.codes() == ["store_held"]
    assert f"cpersona service start {key}" in box.found("store_held")["next"] and "Only if they ask" in box.found("store_held")["next"]


def test_old_version_shares_store(box, listener):
    two(box, box.uvx("cpersona@2.7.0a1"), box.uvx("cpersona@2.7.0b1"))
    assert box.codes() == ["old_version_shares_store"]
    assert "the newer CPersona that Codex uses" in box.found("old_version_shares_store")["says"]
    for first, second in (("cpersona@2.7.0a2", "cpersona@2.7.0b1"), ("cpersona@2.6.0", "cpersona@2.6.0")):
        two(box, box.uvx(first), box.uvx(second))
        assert box.codes() == []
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
    two(box, remote, remote)  # one server or two cannot be told
    assert box.codes() == []
    two(box, box.uvx(), box.uvx(db=":memory:"))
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
    (box.home / "other").mkdir()
    box.servers("claude-code", {"cpersona": box.uvx()}, projects={str(box.home / "other"): {"mcpServers": {"memory": box.uvx()}}})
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
    settings["enabledPlugins"]["cpersona@cpersona-plus"] = True
    box.write(".claude/settings.json", settings)
    assert box.codes() == ["plugin_twice"]
    box.servers("claude-code", {})
    box.servers("codex", {"cpersona": box.uvx()}, toml='[plugins."cpersona@cpersona"]\nenabled = false')
    box.write(".claude/settings.json", {"enabledPlugins": {"cpersona@cpersona": True}})
    assert box.codes() == ["plugin_without_entry"]
    assert box.app("codex")["plugin"] == {"state": "off", "from": ["cpersona"]}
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


# --- the command -------------------------------------------------------------------


def test_the_shape_of_the_answer(box):
    box.servers("cursor", {"cpersona": box.uvx(EMBEDDING_MODE="none")})
    told = box.answer()
    assert told["format"] == 1
    assert set(told) == {"format", "cpersona", "apps", "apps_not_found", "stores", "embedding", "folders", "problems", "cannot_see"}
    assert set(told["cpersona"]) == {"version", "started_by", "managed_by"}
    assert set(told["apps"][0]) == {"id", "name", "settings", "settings_file", "entries", "other_remote_servers", "also_starts", "plugin"}
    assert set(box.entry("cursor")) == {
        "id", "name", "scope", "folder", "on", "recognised_by", "sure", "connection", "started_by", "version", "store",
        "settings", "settings_told", "embedding", "carries_credentials",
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
