"""Regression tests for recipes and configuration the project ships (2.7.0a2).

These files are run as written: an agent follows the plugin's command and the skill's
recipes word for word, and an operator runs the compose file as it is. So each is
pinned by reading the shipped file, the way the structural gates read the skills.

  bug-977   The plugin's dashboard command, and the remote open_dashboard text, told
            the agent to pass the secret-bearing dashboard address to a command
            (open / xdg-open / start). Other accounts on the machine can read a
            process's arguments.
  bug-978   The compose file published the plain-HTTP port on every host interface,
            so the bearer token crossed the network in clear text, and no shipped
            page said to put TLS in front of it.
  bug-1013  The skill's join check wrote its slug lists to fixed names in /tmp,
            which another local account can create first.
  bug-1014  The skill's backup recipe wrote a full copy of the database to a path
            relative to the working directory, at the default (world-readable) mode.
            `.backup` also writes into a file already at its destination, keeping
            its mode and its open readers, so neither umask nor chmod makes a
            refreshed copy private: the earlier copy has to go first.
"""

import os
import re
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
SKILLS = PLUGIN / "skills"
DOCS = ROOT / "docs"

_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_FENCE = re.compile(r"^[ \t]*```[a-z]*\n(.*?)^[ \t]*```", re.S | re.M)
# A program that opens or fetches an address, wherever it sits in a code span: the
# platform openers and the usual browser launchers. Each takes the address as an
# argument, which other local accounts can read.
_LAUNCHER = re.compile(
    r"(?<![\w-])(?:open|xdg-open|gio\s+open|kde-open\d*|gnome-open|exo-open|start|"
    r"Start-Process|explorer(?:\.exe)?|rundll32|wslview|sensible-browser|x-www-browser|"
    r"www-browser|webbrowser|firefox|google-chrome|chromium(?:-browser)?|chrome|msedge|"
    r"brave(?:-browser)?|safari|curl|wget)(?![\w-])",
    re.I,
)
# The same launchers named in plain prose. `open`, `start`, `explorer` and the browser
# names that are ordinary words show only inside a code span, so they are left out.
_LAUNCHER_NAME = re.compile(
    r"(?<![\w-])(?:xdg-open|gio\s+open|kde-open\d*|gnome-open|exo-open|Start-Process|"
    r"rundll32|wslview|sensible-browser|x-www-browser|www-browser|webbrowser|firefox|"
    r"google-chrome|chromium(?:-browser)?|msedge|curl|wget)(?![\w-])",
    re.I,
)
# Words a sentence uses to have the agent run a program.
_RUNS = re.compile(r"\b(?:run|launch|execute|command|shell|terminal)\b", re.I)
# A shell line that goes on to the next one.
_CONTINUED = re.compile(r"(?:\\|&&|\|\|?)\s*$")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _shipped_markdown() -> list[Path]:
    """Every page a reader or an agent is handed: the plugin, the skills, the docs and
    the README the package carries."""
    pages = sorted(PLUGIN.rglob("*.md")) + sorted(DOCS.rglob("*.md")) + [ROOT / "README.md"]
    names = {p.relative_to(ROOT).as_posix() for p in pages}
    # A glob that matched fewer would turn the checks below into passes over nothing.
    assert {
        "plugin/commands/dashboard.md",
        "plugin/skills/cpersona-memory/SKILL.md",
        "plugin/skills/cpersona-setup/SKILL.md",
        "plugin/skills/cpersona-setup/references/always-loaded-index.md",
        "docs/operations.md",
        "docs/getting-started.md",
        "docs/upgrading-to-2.6.md",
    } <= names, names
    return pages


def _shell_lines(block: str) -> list[str]:
    """A fenced block's commands, one per entry, with continued lines joined."""
    commands, pending = [], ""
    for line in block.splitlines():
        pending = f"{pending} {line.strip()}" if pending else line
        if _CONTINUED.search(line):
            pending = re.sub(r"\s*\\\s*$", "", pending)
            continue
        commands.append(pending)
        pending = ""
    return commands + ([pending] if pending else [])


def _commands(text: str) -> list[str]:
    """The shell text of a page: its fenced blocks, command by command, and its code spans."""
    lines = [line for block in _FENCE.findall(text) for line in _shell_lines(block)]
    return lines + _CODE_SPAN.findall(_FENCE.sub("", text))


# ---- bug-977: the dashboard address stays off command lines


def test_bug_977_dashboard_command_never_passes_the_url_to_a_command():
    text = _read(PLUGIN / "commands" / "dashboard.md")
    spans = _CODE_SPAN.findall(text)
    openers = [s for s in spans if _LAUNCHER.search(s)]
    with_url = [s for s in spans if "<url>" in s or (s in openers and "url" in s.lower())]
    assert not with_url, (
        "the dashboard command gives the agent a command template carrying the returned "
        f"address, whose secret other accounts can read on a command line: {with_url}"
    )
    # The browser is still opened for the person (the command's purpose), but on a
    # forwarding file in a folder only the owner can read, written without a shell.
    # Any other program it names, a fallback launcher included, would be handed the
    # address itself.
    assert openers and all("open.html" in s for s in openers), (
        f"the dashboard command names a program that would be given the address: {openers}"
    )
    assert "mktemp -d" in text, "the forwarding file is not in a folder only the owner can read"
    assert re.search(r"file-writing tool[^.]*not through the shell", text), (
        "the command does not keep the address out of the shell that writes the file"
    )
    # The fallback hands the link to the person and still keeps it off command lines.
    fallback = text.split("\n4. ", 1)[1].split("\n\n", 1)[0]
    assert "do not pass it to a command" in fallback.lower(), fallback
    assert not [s for s in _CODE_SPAN.findall(fallback) if _LAUNCHER.search(s)], fallback
    # Prose counts too: with the clauses that forbid a command cut out, no sentence
    # has the agent run a program unless it is the one opening open.html, or the
    # person's own `cpersona dashboard`, which carries no secret.
    prose = text
    for clause in (
        "without putting the `url` on a command line: other accounts on this machine can "
        "read a command's arguments",
        "not through the shell",
        "do not pass it to a command",
    ):
        assert clause in prose, f"the dashboard command no longer says: {clause}"
        prose = prose.replace(clause, "")
    runs = [
        s
        for s in re.split(r"(?<=[.!?])\s+", prose)
        if _RUNS.search(s) and "open.html" not in s and "cpersona dashboard" not in s
    ]
    assert not runs, f"the dashboard command has the agent run a program on the address: {runs}"
    for span in set(openers):
        prose = prose.replace(f"`{span}`", "")
    named = _LAUNCHER_NAME.findall(prose)
    assert not named, f"the dashboard command names a program that would be given the address: {named}"


# The remote texts' one clause that names a command, and only to forbid it.
_REMOTE_NO_COMMAND = re.compile(
    r"[Dd]o not pass it to a command[^:]*: other accounts on a machine can read a "
    r"command's arguments\."
)


def test_bug_977_remote_dashboard_text_never_suggests_a_command_with_the_url(monkeypatch):
    from cpersona import config, server
    from cpersona.dashboard import remote

    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://memory.example.com")
    try:
        hint = server._open_remote_dashboard()["hint"]
    finally:
        remote.clear()
    for text in (server._OPEN_REMOTE_DASHBOARD_DESCRIPTION, hint):
        assert "<url>" not in text and "open the url yourself" not in text.lower(), text
        assert "yourself if you can" not in text, text
        assert _REMOTE_NO_COMMAND.search(text), (
            f"the remote dashboard text does not keep the link off command lines: {text}"
        )
        # With that clause cut out, the text offers only the person or the forwarding
        # file, and names no program and no way to run one.
        rest = _REMOTE_NO_COMMAND.sub("", text)
        assert "open it in their browser through a file only they can read that forwards to it" in rest, rest
        assert not [s for s in _CODE_SPAN.findall(rest) if _LAUNCHER.search(s)], rest
        assert not _LAUNCHER_NAME.search(rest), rest
        assert not _RUNS.search(rest), rest


# ---- bug-978: the published port is loopback, and remote use is behind TLS


def _compose_ports(text: str) -> dict[str, list[str]]:
    """Each service's published ports, read off the shipped file's own layout."""
    services = text.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    ports: dict[str, list[str]] = {}
    service = None
    in_ports = False
    for line in services.splitlines():
        if re.match(r"^  [a-z][\w-]*:\s*$", line):
            service, in_ports = line.strip().rstrip(":"), False
            ports[service] = []
        elif re.match(r"^    ports:\s*$", line):
            in_ports = True
        elif in_ports and (m := re.match(r'^      - "?([^"#]+?)"?\s*$', line)):
            ports[service].append(m.group(1))
        elif re.match(r"^    \S", line):
            in_ports = False
    return ports


def test_bug_978_compose_publishes_the_http_port_on_loopback_only():
    text = _read(ROOT / "compose.yaml")
    # The host's own network would bind the image's 0.0.0.0 on every host interface,
    # with no ports list to read.
    assert not re.search(r"^\s+network_mode:", text, re.M), "a service shares the host's network"
    ports = _compose_ports(text)
    assert set(ports) == {"embedding", "cpersona"}, ports
    assert ports["cpersona"], "the compose file no longer publishes CPersona's port"
    assert not ports["embedding"], ports
    wide = [p for p in ports["cpersona"] if not p.startswith("127.0.0.1:")]
    assert not wide, (
        "compose publishes the plain-HTTP transport on every host interface, so the "
        f"bearer token crosses the network in clear text: {wide}"
    )


def test_bug_978_shipped_pages_publish_on_loopback_and_put_tls_in_front():
    for page in ("getting-started.md", "getting-started.ja.md"):
        text = _read(DOCS / page)
        published = re.findall(r"-p\s+(\S+:8402)\b", text)
        assert published and all(p.startswith("127.0.0.1:") for p in published), (page, published)
    # Each place that publishes the port says so where it is given, in English and in
    # Japanese: getting-started's docker run and compose sections, and the TLS section
    # of the HTTP guide (the paragraph moved there from the configuration page).
    proxy = {".md": r"TLS-terminating reverse proxy", ".ja.md": r"TLS ?(?:を ?終端する|終端を行う) ?リバースプロキシ"}
    sections = {
        ".md": (
            ("getting-started", "<summary>In a container</summary>", "</details>"),
            ("getting-started", "<summary>In containers, with an embedding server</summary>", "</details>"),
            ("http", "## Put TLS in front", "\n## "),
        ),
        ".ja.md": (
            ("getting-started", "<summary>コンテナで実行</summary>", "</details>"),
            ("getting-started", "<summary>コンテナで実行 (埋め込みサーバー付き)</summary>", "</details>"),
            ("http", "{ #put-tls-in-front }", "\n## "),
        ),
    }
    for suffix, places in sections.items():
        for page, start, end in places:
            text = _read(DOCS / f"{page}{suffix}")
            assert start in text, (page + suffix, start)
            section = re.sub(r"\s+", " ", text.split(start, 1)[1].split(end, 1)[0])
            assert re.search(proxy[suffix], section) and "127.0.0.1" in section, (
                f"{page}{suffix} ({start}) does not say the port is on loopback and that "
                "TLS goes in front of it before another machine reaches it"
            )


# ---- bug-1013: no recipe writes to a fixed name in /tmp


def test_bug_1013_join_check_uses_a_private_temporary_folder():
    text = _read(SKILLS / "cpersona-setup" / "references" / "always-loaded-index.md")
    recipe = text.split("## Keeping the two in step", 1)[1].split("\n## ", 1)[0]
    shell = "\n".join(_FENCE.findall(recipe))
    assert "comm -23" in shell and "comm -13" in shell, "the join check recipe moved"
    fixed = re.findall(r"/tmp/[\w.-]+", shell)
    assert not fixed, (
        "the join check writes its slug lists to names in /tmp another account can "
        f"create first: {fixed}"
    )
    assert re.search(r'^d=\$\(mktemp -d\)', shell, re.M), shell
    assert re.search(r'> "\$d/index-slugs"', shell) and '"$d/store-slugs"' in shell, shell


# A shared temporary directory every local account can write to, named bare (`cd /tmp`,
# `d=/tmp`) or with a file in it (`/tmp/x`); not one under a home or a variable.
_SHARED_TMP = re.compile(r"(?<![\w$}./~-])(?:/private/tmp|/var/tmp|/tmp|/dev/shm)(?![\w.-])")


def test_bug_1013_no_shipped_recipe_uses_a_fixed_name_in_tmp():
    fixed = [
        f"{page.relative_to(ROOT).as_posix()}: {command.strip()}"
        for page in _shipped_markdown()
        for command in _commands(_read(page))
        # A shell comment runs nothing, so one that names /tmp is not a recipe.
        if _SHARED_TMP.search(re.sub(r"(?:^|\s)#.*$", "", command))
    ]
    assert not fixed, (
        "a shipped recipe names a fixed path in /tmp, which another local account can "
        f"create first: {fixed}"
    )


def test_bug_1013_getting_started_clones_the_skills_into_a_private_folder():
    for page in ("getting-started.md", "getting-started.ja.md"):
        text = _read(DOCS / page)
        assert re.search(r"^d=\$\(mktemp -d\)", text, re.M), (
            f"{page}: the skill copy does not clone into a new folder only the user can use"
        )
        assert re.search(r'^git clone [^\n]*"\$d/cpersona" &&$', text, re.M), page
        assert re.search(r'cp -r "\$d/cpersona/plugin/skills/cpersona-memory" "\$d/cpersona/', text), page


# ---- bug-1014: a backup is owner-only and lands at an absolute path


# A copy the sqlite3 shell writes: `.backup [DB] FILE` (`.save` is its alias) or
# `VACUUM [SCHEMA] INTO FILE`, with FILE single-quoted, double-quoted or bare.
_BACKUP = re.compile(
    r"""(?:\.(?:backup|save)(?:\s+\w+)?|\bVACUUM(?:\s+\w+)?\s+INTO)\s+"""
    r"""(?:'([^']+)'|"([^"]+)"|([^\s'")]+))""",
    re.I,
)
# `.backup` writes into a file already at its destination: the copy keeps that file's
# mode, and an account holding it open reads the copy even after a chmod. umask 077
# covers only a file the command creates, so every recipe removes the earlier copy
# first and the snapshot goes into a new file.
_KEEPS_MODE = re.compile(r"\.(?:backup|save)\b", re.I)


def _destination(command: str) -> str:
    return next(g for g in _BACKUP.search(command).groups() if g is not None)


def _backup_commands(text: str) -> list[str]:
    # An elided form (`sqlite3 ... ".backup ..."`) names no file; it points to a recipe.
    return [c.strip() for c in _commands(text) if _BACKUP.search(c) and _destination(c) != "..."]


def _unsafe_backups(text: str) -> list[str]:
    unsafe = []
    for command in _backup_commands(text):
        destination = _destination(command)
        absolute = destination.startswith(("/", "$HOME/", "${HOME}/"))
        # Inside the umask 077 subshell, the earlier copy is removed and only then is
        # the new one written.
        path = r"""["']?""" + re.escape(destination) + r"""["']?"""
        private = bool(re.search(rf"\(umask 077;\s*rm -f\s+{path}\s*&&\s*sqlite3\b[^()]*\)", command))
        if not (absolute and private):
            unsafe.append(command)
    return unsafe


def test_bug_1014_skill_backup_recipe_is_owner_only_at_an_absolute_path():
    text = _read(SKILLS / "cpersona-memory" / "SKILL.md")
    assert _backup_commands(text), "the skill's backup recipe moved"
    unsafe = _unsafe_backups(text)
    assert not unsafe, (
        "the skill's backup recipe writes a full copy of the database relative to the "
        "working directory, at the default world-readable mode, or into an earlier copy "
        f"that keeps its mode and its open readers: {unsafe}"
    )


def test_bug_1014_no_shipped_backup_recipe_is_relative_or_world_readable():
    unsafe = [
        f"{page.relative_to(ROOT).as_posix()}: {command}"
        for page in _shipped_markdown()
        for command in _unsafe_backups(_read(page))
    ]
    assert not unsafe, (
        "a shipped backup recipe writes a full copy of the database relative to the "
        "working directory, at the default world-readable mode, or into an earlier copy "
        f"that keeps its mode and its open readers: {unsafe}"
    )


def _store(path: Path, note: str) -> None:
    db = sqlite3.connect(path)
    with db:
        db.execute("CREATE TABLE notes (body TEXT)")
        db.execute("INSERT INTO notes VALUES (?)", (note,))
    db.close()


def _notes(path: Path) -> list[str]:
    if not path.is_file():
        return []
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return [row[0] for row in db.execute("SELECT body FROM notes")]
    except sqlite3.DatabaseError:
        return []
    finally:
        db.close()


@pytest.mark.skipif(
    os.name == "nt" or not (shutil.which("bash") and shutil.which("sqlite3")),
    reason="needs bash, the sqlite3 shell and POSIX file modes",
)
def test_bug_1014_shipped_backup_recipes_leave_only_an_owner_only_copy(tmp_path):
    """Each shipped recipe, run as written under the usual umask 022: into a home with no
    copy yet, and into one where an earlier recipe left a copy every account can read
    and another account still has that copy open."""
    recipes = sorted({c for page in _shipped_markdown() for c in _backup_commands(_read(page))})
    assert any(_KEEPS_MODE.search(r) for r in recipes), recipes
    assert any(re.search(r"VACUUM\b.*\bINTO", r) for r in recipes), recipes
    leaks, failed = [], []
    for n, recipe in enumerate(recipes):
        for earlier in (False, True):
            home = tmp_path / f"{n}-{int(earlier)}"
            project = home / "project"
            project.mkdir(parents=True)
            live = home / "live.db"
            _store(live, "every memory")
            copy = home / "cpersona-backup.db"
            held = None
            if earlier:
                _store(copy, "an earlier copy")
                copy.chmod(0o644)
                # Opened while it was readable; a later chmod does not take it back.
                held = os.open(copy, os.O_RDONLY)
            run = subprocess.run(
                ["bash", "-c", "umask 022; " + recipe.replace("/absolute/path/cpersona.db", str(live))],
                cwd=project,
                env={**os.environ, "HOME": str(home), "CPERSONA_DB_PATH": str(live)},
                capture_output=True,
                text=True,
                timeout=60,
            )
            for written in (copy, *sorted(project.iterdir())):
                if "every memory" not in _notes(written):
                    continue
                mode = stat.S_IMODE(written.stat().st_mode)
                if written.parent == project or mode & 0o077:
                    leaks.append(f"{recipe} (earlier copy: {earlier}) -> {written.name} {oct(mode)}")
            if held is not None:
                seen = b""
                try:
                    while chunk := os.pread(held, 65536, len(seen)):
                        seen += chunk
                finally:
                    os.close(held)
                if b"every memory" in seen:
                    leaks.append(f"{recipe} (earlier copy: {earlier}) -> read through the earlier copy held open")
            if not (run.returncode == 0 and _notes(copy) == ["every memory"]):
                failed.append(f"{recipe} (earlier copy: {earlier}): {run.stderr.strip()}")
    assert not leaks, (
        "a shipped backup recipe, run as written, left a copy of every memory in the "
        f"working directory or where other local accounts can read it: {leaks}"
    )
    assert not failed, f"a shipped backup recipe does not make the copy it names: {failed}"
