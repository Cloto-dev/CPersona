"""The desktop shortcut writes the store's path into a file another program parses (2.7.0a2).

Each check reads the shortcut back the way its reader does, so a path that ends
a value early, starts a new key or group, or puts the interpreter where a planted
file can shadow CPersona turns the test red. The readers are modelled on their
own rules: the freedesktop desktop entry format (one key per line, the string
escapes, then the Exec quoting) and PowerShell's single-quoted string.
"""

import os
import sqlite3
import subprocess
import unicodedata

import pytest
import pytest_asyncio

from cpersona import database
from cpersona.dashboard import shortcut
from cpersona.dashboard.__main__ import main as dashboard_main

INTERP = "/opt/py/bin/python3"


@pytest_asyncio.fixture(autouse=True)
async def _schema():
    await database.get_db()


@pytest.fixture
def py(monkeypatch):
    monkeypatch.setattr(shortcut, "interpreter", lambda windowless=False: INTERP)


# ---- a desktop entry as its reader reads it


def _entry_groups(entry: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """The groups and keys of a desktop entry: a line per newline, a group per [header]."""
    groups: list[tuple[str, list[tuple[str, str]]]] = []
    for line in entry.split("\n"):
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            groups.append((line, []))
            continue
        key, sep, value = line.partition("=")
        assert sep, f"a line that is neither a key nor a group: {line!r}"
        groups[-1][1].append((key, value))
    return groups


def _unescape(value: str) -> str:
    """The string escapes, as GLib reads them: an unknown escape makes the value unreadable."""
    out, i = [], 0
    while i < len(value):
        c = value[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        nxt = value[i + 1] if i + 1 < len(value) else ""
        mapped = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}.get(nxt)
        assert mapped is not None, f"an invalid escape sequence \\{nxt} in {value!r}"
        out.append(mapped)
        i += 2
    return "".join(out)


def _exec_argv(command: str) -> list[str]:
    """The Exec quoting, applied after the string escapes: in quotes a backslash escapes " ` $ \\."""
    args, cur, quoted, started, i = [], [], False, False, 0
    while i < len(command):
        c = command[i]
        if quoted:
            if c == "\\" and i + 1 < len(command) and command[i + 1] in '"`$\\':
                cur.append(command[i + 1])
                i += 2
                continue
            if c == '"':
                quoted = False
            else:
                cur.append(c)
            i += 1
            continue
        if c == '"':
            quoted = started = True
        elif c == " ":
            if started:
                args.append("".join(cur))
            cur, started = [], False
        else:
            cur.append(c)
            started = True
        i += 1
    assert not quoted, f"an unclosed quote in {command!r}"
    if started:
        args.append("".join(cur))
    return [a.replace("%%", "%") for a in args]


def _read_entry(entry: str) -> dict[str, str]:
    groups = _entry_groups(entry)
    assert [name for name, _ in groups] == ["[Desktop Entry]"], groups
    keys = groups[0][1]
    assert [k for k, _ in keys] == ["Type", "Name", "Comment", "Exec", "Icon", "Terminal", "Categories"], keys
    # A reader that splits on every Unicode line break sees the same lines.
    assert entry.splitlines() == entry.split("\n")[:-1]
    return {k: _unescape(v) for k, v in keys}


@pytest.mark.parametrize(
    "parts",
    [
        ("notes\nExec=/bin/false\n[X-a]\nX=.db",),
        ("shared\nExec=/bin/false\n[X-b]\nX=", "s.db"),
        ("cr\rExec=/bin/false\r.db",),
        ("tab\tin\tit.db",),
    ],
    ids=["file-name", "folder", "carriage-return", "tab"],
)
def test_bug_990_a_line_break_in_the_store_path_starts_no_key_or_group(tmp_path, py, parts):
    db = os.path.join(str(tmp_path), *parts)
    entry = shortcut.linux_entry(db)
    read = _read_entry(entry)
    stem = os.path.splitext(os.path.basename(db))[0]
    assert read["Name"] == f"CPersona Dashboard ({stem})"
    assert read["Comment"] == f"Open the CPersona dashboard of {os.path.abspath(db)}"
    assert _exec_argv(read["Exec"]) == [INTERP, *shortcut.arguments(db)]


def test_bug_990_backslashes_and_quotes_in_the_path_reach_the_command_unchanged(tmp_path, py):
    # The string escapes come first, so a backslash the Exec quoting needs is written twice.
    db = str(tmp_path / 'it\\" --port 1 \\"s $HOME `x` 100% \\n.db')
    read = _read_entry(shortcut.linux_entry(db, 48800))
    assert _exec_argv(read["Exec"]) == [INTERP, *shortcut.arguments(db, 48800)]
    assert read["Comment"].endswith(os.path.abspath(db))
    assert read["Name"] == f"CPersona Dashboard ({os.path.splitext(os.path.basename(db))[0]})"


# chr(0xDCFF) is how Python holds a file name byte that is not UTF-8, which a launcher cannot hold either.
@pytest.mark.parametrize("odd", ["\x0b", "\x0c", "\x1b", "\x7f", "\x85", "\u2028", "\u2029", chr(0xDCFF)])
def test_bug_990_a_path_with_another_control_or_line_separator_gets_no_launcher(tmp_path, py, monkeypatch, odd):
    assert unicodedata.category(odd) in ("Cc", "Cs", "Zl", "Zp")
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(shortcut, "_linux_desktop_dir", lambda h: os.path.join(h, "Desktop"))
    db = str(tmp_path / f"a{odd}b.db")
    with pytest.raises(ValueError):
        shortcut.install(db, home=str(home), system="linux")
    assert not (tmp_path / "data").exists() and os.listdir(home / "Desktop") == []


@pytest.mark.skipif(os.name == "nt", reason="Windows file names cannot hold a control character")
def test_bug_990_the_command_line_reports_the_refusal_and_makes_nothing(tmp_path, py, monkeypatch, capsys):
    db = str(tmp_path / "a\x0bb.db")
    src, dst = sqlite3.connect(database.DB_PATH), sqlite3.connect(db)
    src.backup(dst)
    src.close()
    dst.close()
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(tmp_path / "stores.json"))
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(shortcut, "_linux_desktop_dir", lambda h: os.path.join(h, "Desktop"))
    install = shortcut.install
    monkeypatch.setattr(shortcut, "install", lambda path, port: install(path, port, home=str(home), system="linux"))
    assert dashboard_main(["--db", db, "--install-shortcut"]) == 2
    assert "Could not make the shortcut" in capsys.readouterr().err
    assert not (tmp_path / "data").exists() and os.listdir(home / "Desktop") == []


# ---- the Windows shortcut


def _script_value(script: str, key: str) -> str:
    """The PowerShell literal assigned to ``$s.<key>`` in the shortcut script."""
    line = [ln for ln in script.splitlines() if ln.strip().startswith(f"$s.{key} = ")][0]
    start = line.index("= ") + 2
    value, end = _ps_read(line, start)
    assert line[end:].strip() == "", f"code after the literal: {line[end:]!r}"
    return value


def test_bug_991_the_windows_shortcut_starts_in_the_interpreters_folder_and_never_imports_from_it(tmp_path, monkeypatch):
    monkeypatch.setattr(shortcut, "interpreter", lambda windowless=False: "/opt/py/bin/pythonw.exe")
    shared = tmp_path / "shared" / "data"
    db = str(shared / "cpersona.db")
    script = shortcut.windows_script(db)
    folder = _script_value(script, "WorkingDirectory")
    assert folder != str(shared) and folder == "/opt/py/bin"
    # -P keeps the working directory off sys.path, so a planted package cannot shadow CPersona.
    assert _script_value(script, "Arguments").startswith("-P -m cpersona dashboard --db ")
    assert shortcut.arguments(db)[:3] == ["-P", "-m", "cpersona"]


_PS_QUOTES = "'\u2018\u2019\u201a\u201b"


def _ps_read(src: str, start: int) -> tuple[str, int]:
    """Read the single-quoted literal at ``src[start]`` as PowerShell's tokenizer does:
    any of its five single quotes ends it, and two in a row stand for the second."""
    assert src[start] in _PS_QUOTES
    out, i = [], start + 1
    while i < len(src):
        c = src[i]
        if c in _PS_QUOTES:
            if i + 1 < len(src) and src[i + 1] in _PS_QUOTES:
                out.append(src[i + 1])
                i += 2
                continue
            return "".join(out), i + 1
        out.append(c)
        i += 1
    raise AssertionError(f"an unterminated literal: {src[start:]!r}")


def _join_path_names(script: str) -> dict[str, str]:
    """The shortcut's file name each Join-Path of ``$paths`` gets, by the folder it joins."""
    line = [ln for ln in script.splitlines() if ln.startswith("$paths = ")][0]
    names = {}
    for folder in ("Desktop", "Programs"):
        head = f"Join-Path ([Environment]::GetFolderPath('{folder}')) "
        value, end = _ps_read(line, line.index(head) + len(head))
        assert line[end] == ")", f"code after the literal: {line[end:]!r}"
        names[folder] = value
    return names


@pytest.mark.parametrize("quote", list(_PS_QUOTES), ids=["U+0027", "U+2018", "U+2019", "U+201A", "U+201B"])
def test_bug_995_every_powershell_single_quote_in_a_path_stays_inside_its_literal(tmp_path, monkeypatch, quote):
    text = f"team{quote}+(Get-Date)+{quote}{quote}x.db"
    literal = shortcut._ps(text)
    assert _ps_read(literal, 0) == (text, len(literal))
    # Every literal of both scripts is read back, so no value may skip the quoting.
    python = f"C:/Py{quote}thon/pythonw.exe"
    monkeypatch.setattr(shortcut, "interpreter", lambda windowless=False: python)
    monkeypatch.setattr(shortcut, "_icon", lambda name: f"C:/Ic{quote}ons/{name}")
    db = str(tmp_path / text)
    script = shortcut.windows_script(db)
    assert _script_value(script, "TargetPath") == python
    assert _script_value(script, "Arguments") == subprocess.list2cmdline(shortcut.arguments(db))
    _script_value(script, "WorkingDirectory")  # one literal; which folder it names is bug-991's test
    assert _script_value(script, "IconLocation") == f"C:/Ic{quote}ons/cpersona.ico"
    assert _script_value(script, "Description") == "Open the CPersona dashboard of " + os.path.abspath(db)
    # Removing reads the shortcut's file name back from the same kind of literal.
    lnk = shortcut._name(db) + ".lnk"
    for each in (script, shortcut.windows_script(db, remove=True)):
        assert _join_path_names(each) == {"Desktop": lnk, "Programs": lnk}
