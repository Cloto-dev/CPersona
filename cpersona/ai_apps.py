"""The AI apps on this computer and the CPersona entries in their settings.

``cpersona doctor`` (cpersona/doctor.py) reads the settings files of the AI apps it
knows, so that an agent does not have to open them: such a file holds the tokens of
every server the person uses, and an agent that opens one has them in its
conversation. What is read here therefore stays here. An :class:`Entry` keeps the
values CPersona's own settings have, because comparing two entries needs them, and
says which of its parts may be shown.

Everything is worked out from a :class:`Places`, which says where the home folder is,
on which system, and with which environment, so a test looks at a folder of its own.
Files are only read. Nothing is run: a command is looked for on the PATH, not started.

How an entry is recognised
--------------------------
In this order:

1. By its command: the ``cpersona`` command, ``uvx`` / ``uv`` / ``pipx`` running it,
   ``python -m cpersona``, a checkout's ``server.py``, or the relay to a remote server
   (``python -m cpersona.proxy_stdio``, ``cpersona proxy --remote ID``).
   The command line is read up to the word that is run, so ``uvx --with cpersona
   other-tool`` is not CPersona.
2. By its name: the entry is called ``cpersona``.
3. By an argument: another program (docker, ssh, a shell) is given the word cpersona.

Only the first is sure, and the second when the entry is a server reached by address.
Taking somebody else's server for CPersona would have an agent change it, and missing
one would have it set up a second memory, so whatever is not sure is told as such, and
servers reached by address under other names are counted.
"""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
import shutil
import stat
import sys
import tomllib
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

#: The largest settings file read. Claude Code's grows with every project it is used in.
MAX_FILE_BYTES = 64 * 1024 * 1024

#: The end of the command CPersona+ writes into the apps' settings: the ``cpersona``
#: of the environment that app keeps in its own data folder.
CPERSONA_PLUS_COMMAND = "dev.cloto.cpersona-plus/bin/cpersona"


#: The folders in the home folder for which macOS asks the person first, or which are
#: kept on another computer.
_ASKED_ABOUT = (
    ("Desktop",),
    ("Documents",),
    ("Downloads",),
    ("Library", "CloudStorage"),
    ("Library", "Mobile Documents"),
    ("Library", "Containers"),
    ("Library", "Group Containers"),
)


@dataclass(frozen=True)
class Places:
    """Where to look: one user's home folder on one computer."""

    home: str
    platform: str  # as sys.platform names it: darwin, win32, linux
    cwd: str | None
    environ: Mapping[str, str] = field(repr=False)
    #: Where macOS keeps apps, whose folders say that an app is installed.
    applications: tuple[str, ...] = ()
    #: The home folder of the account, where HOME may name another: macOS asks about the
    #: folders in this one too.
    account: str | None = None

    @classmethod
    def here(cls) -> Places:
        home = os.path.expanduser("~")
        try:
            cwd = os.getcwd()
        except OSError:  # the folder has been removed
            cwd = None
        applications = ("/Applications", os.path.join(home, "Applications")) if sys.platform == "darwin" else ()
        return cls(home, sys.platform, cwd, os.environ, applications)

    def config(self) -> str:
        """The folder the desktop apps keep theirs in."""
        if self.platform == "darwin":
            return os.path.join(self.home, "Library", "Application Support")
        if self.platform == "win32":
            return self.environ.get("APPDATA") or os.path.join(self.home, "AppData", "Roaming")
        named = self.environ.get("XDG_CONFIG_HOME") or ""
        return named if os.path.isabs(named) else os.path.join(self.home, ".config")

    def moved(self, name: str) -> str | None:
        """The folder the environment variable ``name`` moves an app's files to."""
        value = self.environ.get(name) or ""
        return value if os.path.isabs(value) else None

    def command(self, name: str) -> str | None:
        return shutil.which(name, path=self.environ.get("PATH") or "")

    def is_absolute(self, path: str) -> bool:
        if self.platform != "win32":
            return posixpath.isabs(path)
        # A path that starts at the root of whichever drive is current is not whole;
        # ntpath.isabs accepts it before Python 3.13.
        return ntpath.isabs(path) and bool(ntpath.splitdrive(path)[0])

    def is_network(self, path: str) -> bool:
        """Whether ``path`` is a share's, which starts with the name of a computer."""
        return self.platform == "win32" and path.replace("/", "\\").startswith("\\\\")

    def beyond(self, path: str, allowed: str | None = None) -> tuple[str, str] | None:
        """Where ``path`` leads into a folder this command does not go into: that
        folder, and the rest of the path. None when it leads into none.

        To look at anything in such a folder could make the system ask the person for
        permission, or wait for another computer. So links are followed one part of the
        path at a time, up to that folder and not into it: the rest is as written.
        ``allowed`` is such a folder that is gone into all the same.
        """
        if self.is_network(path):
            share, rest = ntpath.splitdrive(path)
            share, rest = (share, rest.lstrip("/\\")) if share else (path, "")
            return (share, rest) if share != allowed else None
        if self.platform != "darwin":
            return None
        guarded = {os.path.join(os.sep, "volumes"): os.path.join(os.sep, "Volumes")}
        for spelled in filter(None, (self.account, self.home)):
            home = os.path.realpath(spelled)
            for name in _ASKED_ABOUT:
                for base in (spelled, home):
                    guarded[os.path.join(base, *name).casefold()] = os.path.join(home, *name)
        # Each of them has a second name, below the volume that macOS keeps them on.
        guarded |= {"/system/volumes/data" + folder: known for folder, known in guarded.items()}

        def parts(text: str) -> list[str]:
            return text.replace(os.altsep or os.sep, os.sep).split(os.sep)[::-1]

        drive, rest = os.path.splitdrive(os.path.normpath(os.path.join(self.cwd or self.home, path)))
        found, left, links = drive + os.sep, parts(rest), 0
        while left:
            part = left.pop()
            if part in ("", os.curdir, os.pardir):
                found = os.path.dirname(found) if part == os.pardir else found
                continue
            here = os.path.join(found, part)
            folder = guarded.get(here.casefold())
            if folder is not None and folder != allowed:
                return folder, os.sep.join(left[::-1])
            try:
                target = os.readlink(here)
            except (OSError, ValueError):  # no link, not there, or no name a file can have
                found = here
                continue
            links += 1
            if links > 40:  # they lead to one another
                return None
            drive, rest = os.path.splitdrive(target)
            found = drive + os.sep if rest.startswith(os.sep) else found
            left += parts(rest)
        return None

    def asks_first(self, folder: str) -> bool:
        """Whether ``folder`` is one a command that only looks does not go into."""
        return self.beyond(folder) is not None


# --- what may be shown -------------------------------------------------------------


def shown_name(name: str) -> str | None:
    """``name`` when it is plainly a name: letters, digits, spaces, ``_`` and ``-``, up
    to 64 characters, and no unbroken run longer than a word. None otherwise: a name
    with a dot in it may be a host's, and a long run may be a key."""
    if len(name) > 64 or not name.strip() or not all(char.isalnum() or char in " _-" for char in name):
        return None
    return name if max(map(len, re.split(r"[ _-]", name))) <= 20 else None


def shown_path(path: str | None, places: Places) -> str | None:
    """``path`` with the home folder written ``~``; None when it is not absolute, is
    another computer's, or holds a character that does not print."""
    if path is None or not places.is_absolute(path) or places.is_network(path):
        return None
    if any(unicodedata.category(char)[0] == "C" for char in path):
        return None
    home = places.home.rstrip("/\\")
    if not home:  # "/", as in a container
        return path
    same = (lambda text: text.replace("\\", "/").lower()) if places.platform == "win32" else (lambda text: text)
    if same(path) == same(home):
        return "~"
    # Only a whole folder name: /home/me is not the start of /home/meg.
    if same(path).startswith(same(home) + "/"):
        return "~" + path[len(home) :]
    return path


def shown_version(version: object) -> str | None:
    """``version`` when it reads as one. Not with a local part (``1.0+anything``),
    which is free text."""
    from cpersona.update_check import _parse_version

    if not isinstance(version, str) or len(version) > 40 or not version.isascii() or "+" in version:
        return None
    return version.strip() if _parse_version(version) is not None else None


_SETTING_NAME = re.compile(r"(CPERSONA|EMBEDDING)_[A-Z0-9_]{1,64}")


def shown_settings(names) -> list[str]:
    return sorted(name for name in names if _SETTING_NAME.fullmatch(name))


# --- reading a file ----------------------------------------------------------------

READ, NONE, UNREADABLE = "read", "none", "unreadable"


def _without_comments(text: str) -> str:
    """``text`` as plain JSON: VS Code's files may hold comments and a comma after the
    last item. What is inside a string is left alone."""
    string = r'"(?:\\.|[^"\\])*"'
    text = re.sub(rf"({string})|//[^\r\n]*|/\*.*?\*/", lambda m: m.group(1) or " ", text, flags=re.DOTALL)
    return re.sub(rf"({string})|,(?=\s*[}}\]])", lambda m: m.group(1) or "", text)


def read_file(path: str, kind: str) -> tuple[str, dict]:
    """The settings in ``path``: ``(READ, them)``, ``(NONE, {})`` when there is no such
    file, or ``(UNREADABLE, {})`` for one that cannot be opened or understood. Why is
    not said, since a parser's message quotes what it stopped at."""
    try:
        # Only a regular file is opened: opening a named pipe waits for its writer.
        if not stat.S_ISREG(os.stat(path).st_mode):
            return UNREADABLE, {}
        with open(path, "rb") as file:
            raw = file.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return UNREADABLE, {}
        text = raw.decode("utf-8-sig")
        if kind == "toml":
            data = tomllib.loads(text)
        else:
            try:
                # An app can leave an empty file where it has no servers.
                data = json.loads(text) if text.strip() else {}
            except ValueError:
                if kind != "jsonc":
                    raise
                data = json.loads(_without_comments(text))
    except (FileNotFoundError, NotADirectoryError):
        return NONE, {}
    except (OSError, ValueError, RecursionError):
        return UNREADABLE, {}
    return (READ, data) if isinstance(data, dict) else (UNREADABLE, {})


def _table(value: object) -> dict:
    return value if isinstance(value, dict) else {}


# --- reading a command -------------------------------------------------------------

SERVER, RELAY, OTHER, UNCLEAR = "server", "relay", "other", "unclear"


@dataclass(frozen=True)
class Run:
    """What a command line starts. ``OTHER`` is another program for certain;
    ``UNCLEAR`` is one that could not be told."""

    what: str
    started_by: str | None = None
    version: str | None = None
    #: Settings come from a file named on the command line.
    env_file: bool = False
    #: Whether the cembedding package comes with it; None when that cannot be told.
    brings_model_package: bool | None = None
    #: The id of the server registered in CPersona+ that a relay leads to, when it is
    #: started for one (cpersona/remotes.py).
    remote_id: str | None = None


# uv's options (uv 0.11), which are read past to find the command it runs. One not
# listed here could take the next word as its value, so the line is then not clear.
_UV_VALUES = frozenset(
    "--from --with -w --with-editable --with-requirements --constraints -c --build-constraints -b --overrides "
    "--env-file --python-platform --torch-backend --index --default-index --index-url -i --extra-index-url "
    "--find-links -f --index-strategy --keyring-provider --upgrade-package -P --upgrade-group --resolution "
    "--prerelease --fork-strategy --exclude-newer --exclude-newer-package --no-sources-package "
    "--reinstall-package --link-mode --config-setting -C --config-settings-package --no-build-isolation-package "
    "--no-build-package --no-binary-package --cache-dir --refresh-package --python -p --color "
    "--allow-insecure-host --directory --project --config-file --extra --no-extra --group --no-group "
    "--only-group --no-editable-package --package --python-preference --python-fetch".split()
)
_UV_FLAGS = frozenset(
    "--isolated --no-env-file --lfs --no-index --upgrade -U --no-sources --reinstall --compile-bytecode "
    "--no-build-isolation --no-build --no-binary --no-cache -n --refresh --managed-python --no-managed-python "
    "--no-python-downloads --quiet -q --verbose -v --system-certs --native-tls --offline --no-progress "
    "--no-config --all-extras --no-dev --no-default-groups --all-groups --only-dev --no-editable --exact "
    "--active --no-sync --locked --frozen --all-packages --no-project -qq -vv".split()
)
_UV_MODULE = frozenset({"--module", "-m"})
_PIPX_VALUES = frozenset("--spec --index-url -i --pip-args --python --with".split())
_PIPX_FLAGS = frozenset("--no-cache --verbose --editable -e --system-site-packages --quiet -q".split())

#: Programs that run what they are given, somewhere else or in another way, so a word
#: that ends in cpersona may be the program they start.
_CARRIERS = frozenset(
    "docker podman nerdctl container ssh wsl sh bash zsh dash fish pwsh powershell cmd env sudo nohup".split()
)


def _program(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].casefold()
    return re.sub(r"\.(exe|cmd|bat|com)$", "", name)


def _package(spec: str) -> tuple[str, str | None]:
    """The package a requirement names, and the one version it names for it."""
    match = re.fullmatch(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:(?:===?|@)\s*([^\s,;/]+))?(.*)", spec, re.DOTALL)
    if match is None:
        return "", None
    name = re.sub(r"[-_.]+", "-", match.group(1)).casefold()
    return name, None if match.group(3).strip() else match.group(2)


def _with_model_package(spec: str) -> bool:
    """Whether a requirement is cpersona with the extra that brings the cembedding package."""
    extras = re.match(r"\s*cpersona\s*\[([^\]]*)\]", spec, re.IGNORECASE)
    return extras is not None and "embedding" in [name.strip().casefold() for name in extras.group(1).split(",")]


def _options(words: list[str], values: frozenset, flags: frozenset) -> tuple[list[tuple[str, str]], list[str]] | None:
    """The options before the first word that is none, each with its value, and the
    rest; None when an option is not known."""
    found = []
    words = list(words)
    while words and words[0].startswith("-") and words[0] != "-":
        word = words.pop(0)
        if word == "--":
            break
        name, equals, value = word.partition("=")
        if name in flags and not equals:
            found.append((name, ""))
        elif name in values and (equals or words):
            found.append((name, value if equals else words.pop(0)))
        elif not word.startswith("--") and word[:2] in values and len(word) > 2:
            found.append((word[:2], word[2:]))
        else:
            return None
    return found, words


def _through(options: list[tuple[str, str]], words: list[str], started_by: str, module: bool = False) -> Run:
    """What a package runner starts, given its options and the command it was given."""
    if not words:
        return Run(UNCLEAR)
    version, model_package = None, False
    for name, value in options:
        if name in ("--from", "--spec", "--with", "-w"):
            for spec in re.split(r",(?![^\[]*\])", value):
                package, pinned = _package(spec)
                version = pinned if package == "cpersona" else version
                model_package = model_package or package == "cembedding" or _with_model_package(spec)
        elif name in ("--with-requirements", "--with-editable") and not model_package:
            model_package = None
    env_file = any(name == "--env-file" for name, _ in options)
    package, pinned = _package(words[0])
    if module:
        inner = read_command(["python", "-m", *words])
    elif package == "cpersona" and not re.search(r"[\\/]", words[0]):
        inner = _given(words[1:])
        version = pinned or version
        if _with_model_package(words[0]):
            model_package = True
    else:
        inner = read_command(words)
    if inner.what == UNCLEAR and not _names_cpersona(words):
        # What it runs is another program, whatever is installed beside it.
        return Run(OTHER)
    if inner.what not in (SERVER, RELAY):
        return inner
    return replace(
        inner, started_by=started_by, version=version, env_file=env_file or inner.env_file, brings_model_package=model_package
    )


def _given(args: list[str]) -> Run:
    """What the ``cpersona`` command is with ``args``: the server without any or with
    ``stdio``, and with ``proxy --remote ID`` the relay to a server registered in CPersona+."""
    if not args or args == ["stdio"]:
        return Run(SERVER)
    from cpersona import remotes

    remote_id = remotes.asked_for(args[1:]) if args[0] == "proxy" else None
    return Run(UNCLEAR) if remote_id is None else Run(RELAY, remote_id=remote_id)


def _module(name: str, rest: list[str]) -> Run:
    if name in ("cpersona", "cpersona.__main__"):
        return replace(_given(rest), started_by="python")
    if name == "cpersona.server":
        return Run(UNCLEAR if rest else SERVER, "python")
    if name == "cpersona.proxy_stdio":
        return Run(RELAY, "python")
    return Run(OTHER)


def _script(path: str, args: list[str]) -> Run | None:
    """A checkout's own files, run as scripts; None for any other file."""
    parts = [part.casefold() for part in re.split(r"[\\/]", path)]
    if parts[-1] == "proxy_stdio.py":
        return Run(RELAY, "checkout")
    if parts[-2:] == ["cpersona", "__main__.py"] and args[:1] == ["proxy"]:
        return replace(_given(args), started_by="checkout")
    if parts[-2:] in (["cpersona", "server.py"], ["cpersona", "__main__.py"]):
        return Run(SERVER, "checkout")
    return None


def _python(words: list[str]) -> Run:
    while words:
        word = words.pop(0)
        if word == "-m":
            return _module(words[0], words[1:]) if words else Run(UNCLEAR)
        if word.startswith("-m"):
            return _module(word[2:], words)
        if word in ("-X", "-W"):
            words = words[1:]
        elif re.fullmatch(r"-[bBdEhiIOPqsSuvVx]+|-[XW].+|-[23V][\w.:/-]*", word):
            continue
        elif word.startswith("-"):
            return Run(UNCLEAR)
        else:
            return _script(word, words) or Run(OTHER)
    return Run(OTHER)


def _is_cpersona_plus(command: str) -> bool:
    """Whether ``command`` is the one CPersona+ keeps. That app writes and removes its
    entries itself."""
    return re.sub(r"\.exe$", "", command.replace("\\", "/").casefold()).endswith("/" + CPERSONA_PLUS_COMMAND)


def read_command(words: list[str]) -> Run:
    """What the command line ``words`` starts."""
    if not words or not words[0]:
        return Run(UNCLEAR)
    program, rest = _program(words[0]), list(words[1:])
    if program == "cpersona":
        plus = _is_cpersona_plus(words[0])
        return replace(_given(rest), started_by="cpersona_plus" if plus else "command")
    if program == "cmd":
        while rest and re.fullmatch(r"/[a-zA-Z](:\w+)?", rest[0]):
            rest.pop(0)
        run = read_command(rest)
        # The command may be one word that cmd splits itself.
        return read_command(rest[0].split()) if run.what == UNCLEAR and len(rest) == 1 and " " in rest[0].strip() else run
    if program in ("uvx", "uv"):
        read = _options(rest, _UV_VALUES, _UV_FLAGS)
        if read is None:
            return Run(UNCLEAR)
        options, rest = read
        if program == "uvx":
            return _through(options, rest, "uvx")
        tool = rest[:2] == ["tool", "run"]
        if not tool and rest[:1] != ["run"]:
            return Run(OTHER)
        read = _options(rest[2 if tool else 1 :], _UV_VALUES, _UV_FLAGS if tool else _UV_FLAGS | _UV_MODULE)
        if read is None:
            return Run(UNCLEAR)
        module = any(name in _UV_MODULE for name, _ in read[0])
        return _through(options + read[0], read[1], "uvx" if tool else "uv", module)
    if program == "pipx":
        read = _options(rest[1:], _PIPX_VALUES, _PIPX_FLAGS) if rest[:1] == ["run"] else None
        return Run(UNCLEAR) if read is None else _through(*read, "pipx")
    if re.fullmatch(r"(python|pypy)w?[\d.]*t?|pyw?", program):
        return _python(rest)
    return _script(words[0], rest) or Run(UNCLEAR)


def _names_cpersona(words: list[str]) -> bool:
    """Whether a program that is not known is given the word cpersona."""
    carrier = _program(words[0]) in _CARRIERS if words else False
    for word in (part for whole in words for part in re.split(r"[\s;&|\"'()]+", whole)):
        if carrier:  # the last part of a path or an image, whatever its tag
            word = re.split(r"[\\/]", word)[-1]
        if re.fullmatch(r"cpersona(?:\.exe)?(?:(?:\[[^\]]*\])?(?:@|==|:).*)?|cpersona\.(?:server|proxy_stdio)", word, re.IGNORECASE):
            return True
    return False


# --- an entry ----------------------------------------------------------------------


@dataclass
class Entry:
    """One CPersona entry of one app. ``env`` and ``url`` are never shown."""

    app: str
    name: str
    file: str  # the settings file it is in
    scope: str  # user, local or project
    folder: str | None
    on: bool
    recognised_by: str
    sure: bool
    connection: str  # local, relay, remote or unknown
    started_by: str | None
    version: str | None
    brings_model_package: bool | None
    env: dict[str, str] = field(repr=False)
    url: str | None = field(repr=False)
    #: Names of its settings, those whose value could not be read as text included.
    names: list[str]
    #: Whether every setting's value is known, so that it may be compared.
    settings_told: bool
    #: Whether settings also come from a file or the app's own environment.
    more_settings: bool
    carries_credentials: bool | None
    #: The id under which CPersona+ has the server that a relay leads to, for a relay that
    #: takes its address from that app and not from its settings.
    remote_id: str | None = None


#: Headers that say how to talk and not who is asking.
_PLAIN_HEADERS = frozenset({"accept", "content-type", "user-agent", "mcp-protocol-version"})


def _in_url(url: str) -> bool:
    """Whether ``url`` carries what lets its bearer in: a user, a query, a value
    put in from elsewhere, or a part of its path that could be a key. A path cannot say
    which it is, so one with an unbroken run longer than a plain word, or of letters and
    digits mixed, counts."""
    host, _, path = url.split("//", 1)[-1].partition("/")
    runs = re.findall(r"[^\W_]+", path)
    keys = (run for run in runs if len(run) >= 12 or len(run) >= 6 and re.search(r"\d", run) and re.search(r"[^\W\d]", run))
    return "?" in url or "@" in host or "${" in path or any(keys)


def _carries_credentials(server: dict, url: str) -> bool:
    for key in ("headers", "http_headers", "env_http_headers"):
        if any(name.strip().casefold() not in _PLAIN_HEADERS for name in _table(server.get(key))):
            return True
    if any(server.get(key) for key in ("bearer_token_env_var", "bearer_token_file", "headersHelper")):
        return True
    return bool(_table(server.get("auth")).get("CLIENT_SECRET")) or _in_url(url)


def _address(server: dict) -> str | None:
    """The address of a server that is reached by one, or None."""
    if isinstance(server.get("command"), str) and server["command"]:
        return None
    return next((server[key] for key in ("url", "serverUrl", "httpUrl") if isinstance(server.get(key), str)), None)


def _words(server: dict) -> list[str]:
    command, args = server.get("command"), server.get("args")
    args = [args] if isinstance(args, str) else args if isinstance(args, list) else []
    return ([command] if isinstance(command, str) else []) + [str(arg) for arg in args if isinstance(arg, (str, int, float))]


def _encodes(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # half of a character, which JSON can write
        return False
    return True


def _settings(server: dict, env_file: bool, places: Places) -> tuple[dict[str, str], list[str], bool, bool]:
    """CPersona's settings in an entry: those told, the names of all, whether every one
    is told, and whether more come from somewhere else."""
    from cpersona import service

    mine = {name: value for name, value in _table(server.get("env")).items() if name.startswith(service.SETTING_PREFIXES)}
    # null is how VS Code writes a setting that is not set.
    mine = {name: value for name, value in mine.items() if value is not None}
    env = {name: value for name, value in mine.items() if isinstance(value, str) and _encodes(value)}
    passed = server.get("env_vars")  # Codex: names taken from its own environment
    passed = [name.get("name") if isinstance(name, dict) else name for name in passed] if isinstance(passed, list) else []
    more = env_file or bool(server.get("envFile")) or any(str(name).startswith(service.SETTING_PREFIXES) for name in passed)
    more = more or not isinstance(server.get("env") or {}, dict)

    def told(name: str, value: str) -> bool:
        if "${" in value:
            return False
        # A relative path is another file for each app, by the folder it starts in.
        # The store's own path is told apart by its kind (store_kind).
        a_path = name.endswith(("_PATH", "_FILE", "_DIR")) and name != "CPERSONA_DB_PATH"
        return not a_path or value.startswith("~") or not value or places.is_absolute(value)

    compared = {name for name in mine if name not in service.CONNECTION_SETTINGS}
    all_told = not more and all(name in env and told(name, env[name]) for name in compared)
    return env, sorted(mine), all_told, more


def _entry(app: str, name: str, server: dict, file: str, scope: str, folder: str | None, on: bool, places: Places) -> Entry | None:
    """The CPersona entry ``server`` is, or None when it is another server."""
    called = name.strip().casefold() == "cpersona"
    url = _address(server)
    words = _words(server)
    # Cut, so that a line of runners running runners ends: no real one is as long.
    run = Run(UNCLEAR) if url is not None else read_command(words[:64])
    if run.started_by == "command" and places.is_absolute(words[0]) and places.beyond(words[0]) is None:
        if _is_cpersona_plus(os.path.realpath(words[0])):  # reached through a link
            run = replace(run, started_by="cpersona_plus")
    connection = {SERVER: "local", RELAY: "relay"}.get(run.what, "unknown")
    if connection != "unknown":
        recognised_by, sure = "command", True
    elif called:
        recognised_by, sure = "name", url is not None
        connection = "remote" if url is not None else "unknown"
    elif url is None and run.what == UNCLEAR and _names_cpersona(words):
        recognised_by, sure = "argument", False
    else:
        return None
    env, names, told, more = _settings(server, run.env_file, places)
    if connection == "local" and env.get("CPERSONA_TRANSPORT", "stdio") != "stdio":
        # It serves HTTP in that process, which an app that speaks stdio cannot use.
        sure, connection = False, "unknown"
    credentials = None
    if connection == "remote":
        credentials = _carries_credentials(server, url)
    elif connection == "relay":
        credentials = bool(env.get("CPERSONA_AUTH_TOKEN")) or _in_url(env.get("CPERSONA_REMOTE_URL", ""))
    return Entry(
        app=app,
        name=name,
        file=file,
        scope=scope,
        folder=folder,
        on=on and server.get("enabled") is not False and server.get("disabled") is not True,
        recognised_by=recognised_by,
        sure=sure,
        connection=connection,
        started_by=run.started_by,
        version=shown_version(run.version),
        brings_model_package=run.brings_model_package if run.started_by == "uvx" else None,
        env=env,
        # A relay to a registered server does not read the setting: its address is in
        # CPersona+'s list, from where cpersona/doctor.py adds it.
        url=url if connection != "relay" else None if run.remote_id else env.get("CPERSONA_REMOTE_URL"),
        names=names,
        settings_told=told,
        more_settings=more,
        carries_credentials=credentials,
        remote_id=run.remote_id,
    )


def store_kind(entry: Entry, places: Places) -> str:
    """How a local entry names its store; ``absolute`` is the one that is one file."""
    value = entry.env.get("CPERSONA_DB_PATH", "")
    if not value:
        unread = entry.more_settings or "CPERSONA_DB_PATH" in entry.names and "CPERSONA_DB_PATH" not in entry.env
        return "variable" if unread else "not_set"
    if "${" in value:
        return "variable"
    if value == ":memory:":
        return "memory"
    if value.startswith("file:"):
        return "uri"
    if value.startswith("~"):
        return "tilde"
    if places.is_network(value):
        return "network"
    return "absolute" if places.is_absolute(value) else "relative"


def address(entry: Entry) -> str | None:
    """The server a remote connection leads to, in one spelling, to compare it by and
    never to show; None when the address is not known here."""
    try:
        url = urlsplit((entry.url or "").strip())
        port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    except ValueError:
        return None
    if not url.hostname or "${" in (entry.url or ""):
        return None
    return f"{url.hostname}:{port}{url.path.rstrip('/')}"


#: The last release without an embedding service of its own: one that names no server
#: searches by words only.
LAST_WITHOUT_OWN_EMBEDDING = "2.7.0b1"


def is_up_to(entry: Entry, version: str) -> bool:
    """Whether ``entry`` names a release, and it is ``version`` or an earlier one."""
    from cpersona import service

    return entry.version is not None and not service._older(version, entry.version)


#: The settings that name an embedding server, for the modes `http` and `api`.
EMBEDDING_URLS = ("CPERSONA_EMBEDDING_URL", "EMBEDDING_HTTP_URL", "CPERSONA_EMBEDDING_API_URL", "EMBEDDING_API_URL")


def embedding(entry: Entry) -> str:
    """Which embedding a local entry asks for, in this module's own words, read in the
    order cpersona/config.py reads the settings: the CPERSONA_ name before the
    EMBEDDING_ one, and an empty value as unset."""
    from cpersona import config

    names = {"mode": ("CPERSONA_EMBEDDING_MODE", "EMBEDDING_MODE"), "url": EMBEDDING_URLS}
    mode = next((entry.env[name] for name in names["mode"] if entry.env.get(name)), "")
    unread = entry.more_settings or any(name in entry.names and name not in entry.env for name in (*names["mode"], *names["url"]))
    if "${" in mode or (not mode and unread):
        return "not_told"
    if mode:
        if mode not in config.SUPPORTED_EMBEDDING_MODES:
            return "unsupported_mode"
        return "off" if mode == "none" else "server"
    if any(entry.env.get(name) for name in names["url"]):
        return "url_without_mode"
    # Asks a server of the person's own to search, which leaves the own service out.
    if entry.env.get("CPERSONA_VECTOR_SEARCH_MODE") == "remote":
        return "not_told"
    return "no_own_service" if is_up_to(entry, LAST_WITHOUT_OWN_EMBEDDING) else "own_service"


# --- the apps ----------------------------------------------------------------------


@dataclass(frozen=True)
class App:
    id: str
    name: str
    kind: str  # json, jsonc (with comments) or toml
    key: str  # the table its servers are in
    file: Callable[[Places], str]
    #: Its settings file in a project's folder.
    project_file: tuple[str, ...]
    #: What else says that it is installed: a command, a folder of its own, an app.
    commands: tuple[str, ...] = ()
    folders: Callable[[Places], tuple[str, ...]] = lambda places: ()
    bundles: tuple[str, ...] = ()


def _claude_file(places: Places) -> str:
    return os.path.join(places.moved("CLAUDE_CONFIG_DIR") or places.home, ".claude.json")


def _claude_settings(places: Places) -> str:
    return os.path.join(places.moved("CLAUDE_CONFIG_DIR") or os.path.join(places.home, ".claude"), "settings.json")


def _claude_package(places: Places) -> str:
    """The folder Windows gives Claude Desktop when it is installed as a package (MSIX)."""
    local = places.environ.get("LOCALAPPDATA") or os.path.join(places.home, "AppData", "Local")
    return os.path.join(local, "Packages", "Claude_pzs8sxrjxfjjc")


def _claude_desktop_file(places: Places) -> str:
    name = "claude_desktop_config.json"
    if places.platform == "win32":
        # What a packaged app writes to APPDATA is kept in its own folder, and the app
        # reads the file there before one of the same name in APPDATA.
        own = os.path.join(_claude_package(places), "LocalCache", "Roaming", "Claude", name)
        if os.path.isfile(own):
            return own
    return os.path.join(places.config(), "Claude", name)


def _claude_desktop_folders(places: Places) -> tuple[str, ...]:
    package = (_claude_package(places),) if places.platform == "win32" else ()
    return (os.path.join(places.config(), "Claude"), *package)


def _codex_folder(places: Places) -> str:
    return places.moved("CODEX_HOME") or os.path.join(places.home, ".codex")


def _in_home(*parts: str) -> Callable[[Places], str]:
    return lambda places: os.path.join(places.home, *parts)


APPS = (
    App("claude-code", "Claude Code", "json", "mcpServers", _claude_file, (".mcp.json",), ("claude",)),
    App(
        "codex",
        "Codex",
        "toml",
        "mcp_servers",
        lambda places: os.path.join(_codex_folder(places), "config.toml"),
        (".codex", "config.toml"),
        ("codex",),
        lambda places: (_codex_folder(places),),
        (os.path.join("ChatGPT.app", "Contents", "Resources", "codex"),),
    ),
    App(
        "claude-desktop",
        "Claude Desktop",
        "json",
        "mcpServers",
        _claude_desktop_file,
        (),
        (),
        _claude_desktop_folders,
        ("Claude.app",),
    ),
    App(
        "cursor",
        "Cursor",
        "json",
        "mcpServers",
        _in_home(".cursor", "mcp.json"),
        (".cursor", "mcp.json"),
        ("cursor",),
        lambda places: (os.path.join(places.home, ".cursor"),),
        ("Cursor.app",),
    ),
    App(
        "vscode",
        "VS Code",
        "jsonc",
        "servers",
        lambda places: os.path.join(places.config(), "Code", "User", "mcp.json"),
        (".vscode", "mcp.json"),
        ("code",),
        lambda places: (os.path.join(places.config(), "Code", "User"),),
        ("Visual Studio Code.app",),
    ),
    App(
        # A .gemini folder alone is Gemini CLI's.
        "antigravity",
        "Antigravity",
        "json",
        "mcpServers",
        _in_home(".gemini", "config", "mcp_config.json"),
        (".agents", "mcp_config.json"),
        ("antigravity", "agy"),
        lambda places: (os.path.join(places.home, ".gemini", "antigravity"),),
        ("Antigravity.app",),
    ),
    App(
        "grok",
        "Grok Build",
        "toml",
        "mcp_servers",
        _in_home(".grok", "config.toml"),
        (".grok", "config.toml"),
        ("grok",),
        lambda places: (os.path.join(places.home, ".grok"),),
    ),
)


@dataclass
class Found:
    """An app that is on this computer."""

    app: App
    file: str
    settings: str  # READ, NONE or UNREADABLE
    entries: list[Entry]
    other_remote_servers: int
    also_starts: list[str]
    plugin: dict | None


@dataclass
class Look:
    """What :func:`look` found."""

    apps: list[Found]
    not_found: list[App]
    folders_looked_in: int
    folders_skipped: int


def _installed(app: App, places: Places) -> bool:
    return (
        any(os.path.isdir(folder) for folder in app.folders(places))
        or any(os.path.exists(os.path.join(root, bundle)) for root in places.applications for bundle in app.bundles)
        or any(places.command(command) for command in app.commands)
    )


def _names(value: object) -> set[str]:
    return {name for name in value if isinstance(name, str)} if isinstance(value, list) else set()


def _plugin(on: dict[str, object]) -> dict:
    """The state of CPersona's plugin, from ``plugin@marketplace`` and whether it is on.
    A marketplace of another name is told as ``other``."""
    mine = {key.split("@", 1)[1]: bool(value) for key, value in on.items() if key.startswith("cpersona@")}
    told = [name for name, is_on in sorted(mine.items()) if is_on or not any(mine.values())]
    return {
        "state": "on" if any(mine.values()) else "off" if mine else "absent",
        "from": [name if name in ("cpersona", "cpersona-plus") else "other" for name in told],
    }


class _Reader:
    """Reads one computer's settings into :class:`Look`, each folder counted once."""

    def __init__(self, places: Places):
        self.places = places
        self.looked_in: set[str] = set()
        self.skipped: set[str] = set()

    def servers(
        self, found: Found, servers: object, scope: str, folder: str | None, off: set[str] = frozenset(), file: str | None = None
    ) -> None:
        for name, server in _table(servers).items():
            if not isinstance(server, dict):
                continue
            entry = _entry(found.app.id, name, server, file or found.file, scope, folder, name not in off, self.places)
            if entry is not None:
                found.entries.append(entry)
            elif _address(server) is not None or any(_program(word).startswith("mcp-remote") for word in _words(server)):
                found.other_remote_servers += 1

    def may_open(self, folder: str) -> bool:
        """Whether the files in ``folder`` are read, noting it either way."""
        here = self.places.cwd is not None and os.path.normpath(folder) == os.path.normpath(self.places.cwd)
        if not here and self.places.asks_first(folder):
            self.skipped.add(os.path.normpath(folder))
            return False
        if not os.path.isdir(folder):
            return False
        self.looked_in.add(os.path.normpath(folder))
        return True

    def may_read(self, path: str, folder: str) -> bool:
        """Whether ``path``, a file of a ``folder`` that may be opened, is read too: a
        link can lead out of it. Run in a folder the system asks about, the command
        reads that folder's own files."""
        own = self.places.beyond(folder)
        if self.places.beyond(path, allowed=own[0] if own is not None else None) is None:
            return True
        self.skipped.add(os.path.normpath(folder))
        return False

    def project(self, found: Found, folder: str, off: set[str] = frozenset()) -> None:
        """The entries of ``found``'s settings file in ``folder``. One that cannot be
        read is passed over: it says nothing about the app elsewhere."""
        if not found.app.project_file or not self.may_open(folder):
            return
        path = os.path.join(folder, *found.app.project_file)
        if os.path.normpath(path) == os.path.normpath(found.file):  # run in the home folder
            return
        if not self.may_read(path, folder):
            return
        state, data = read_file(path, found.app.kind)
        if state == READ:
            self.servers(found, data.get(found.app.key), "project", folder, off, path)

    def claude_code(self, found: Found, data: dict) -> None:
        """Claude Code's own folder settings, the files of the projects it lists, and
        the plugin, which is in another file."""
        state, settings = read_file(_claude_settings(self.places), "json")
        turned_off = _names(settings.get("disabledMcpjsonServers"))
        cwd = self.places.cwd
        projects = {folder: _table(row) for folder, row in _table(data.get("projects")).items()}
        folders = {os.path.normpath(folder): folder for folder in projects}
        if cwd is not None:
            projects.setdefault(folders.get(os.path.normpath(cwd), cwd), {})
        for folder, row in projects.items():
            off = _names(row.get("disabledMcpServers"))
            if not self.places.asks_first(folder) and not os.path.isdir(folder):
                continue  # what was set for a folder that is gone starts nothing
            self.servers(found, row.get("mcpServers"), "local", folder, off)
            off = off | turned_off | _names(row.get("disabledMcpjsonServers"))
            if self.may_open(folder):
                for name in ("settings.json", "settings.local.json"):
                    path = os.path.join(folder, ".claude", name)
                    here = read_file(path, "json")[1] if self.may_read(path, folder) else {}
                    off = off | _names(here.get("disabledMcpjsonServers"))
                self.project(found, folder, off)
        found.plugin = {"state": "unknown", "from": []} if state == UNREADABLE else _plugin(_table(settings.get("enabledPlugins")))

    def app(self, app: App) -> Found | None:
        # The app's own file is read wherever it leads: it is what this looks for.
        path = app.file(self.places)
        state, data = read_file(path, app.kind)
        if state == NONE and not _installed(app, self.places):
            return None
        servers = data.get(app.key)
        if servers is not None and not isinstance(servers, dict):
            state, data = UNREADABLE, {}
        found = Found(app, path, state, [], 0, [], None)
        self.servers(found, data.get(app.key), "user", None)
        if app.id == "claude-code":
            self.claude_code(found, data)
        elif self.places.cwd is not None:
            self.project(found, self.places.cwd)
        if app.id == "codex":
            plugins = {name: _table(row).get("enabled") is not False for name, row in _table(data.get("plugins")).items()}
            found.plugin = {"state": "unknown", "from": []} if state == UNREADABLE else _plugin(plugins)
        if app.id == "grok":
            # It also starts the servers in these apps' settings unless told not to.
            compat = _table(data.get("compat"))
            sources = {"claude": "claude-code", "cursor": "cursor"}
            found.also_starts = [
                other for vendor, other in sources.items() if _table(compat.get(vendor)).get("mcps") is not False
            ]
        return found


def look(places: Places) -> Look:
    """The apps on this computer and their CPersona entries."""
    reader = _Reader(places)
    found = [(app, reader.app(app)) for app in APPS]
    return Look(
        [row for _, row in found if row is not None],
        [app for app, row in found if row is None],
        len(reader.looked_in - reader.skipped),
        len(reader.skipped),
    )
