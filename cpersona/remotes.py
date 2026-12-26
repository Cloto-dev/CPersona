"""``cpersona proxy --remote ID``: an AI app's way to a remote server, with no token in its settings.

The stdio proxy (cpersona/proxy_stdio.py) takes a server's address and token from its
environment, so the token stands in the settings file of every AI app that uses it, and
a token that expires cannot be renewed there. This is the same proxy for a server
registered in the desktop app CPersona+: the AI app's settings hold the server's id
alone, CPersona+ keeps what it signed in with in the system's credential store, and its
executable is run for a token when the proxy needs one.

The servers registered are listed in ``~/.cpersona/remotes.json``. CPersona+ writes the
list and this module only reads it; it holds no secret::

    {"version": 1, "helper": "/path/to/cpersona-plus",
     "remotes": [{"id": "r_7f3a9c2e", "base_url": "https://host[/sub]", ...}]}

``helper --credential-for ID`` prints one line of JSON: ``{"url": ..., "token": ...}``
with exit code 0, or ``{"error": ..., "message": ...}`` with exit code 1. ``--refresh``
is added when the server refused the token it gave last.

What keeps the token where it belongs:

- The list names the program that is run and the address that is trusted, so it is used
  only from this user's private file, like a local service's record. On Windows, where a
  file's mode does not say who can reach it, that rests on the access control of the
  user's own folder.
- The token is sent only to the https address the list has for the server. The helper
  gives the address too, from beside the token, and the two have to be the same: a list
  that was changed does not take the token elsewhere.
- Nothing said to the client or logged holds the token, not even where the server
  repeats it in place of an answer. The helper's ``message`` and what it writes to its
  standard error are not repeated either, as they might.
- No failure falls back to the local service, whose store is another memory.
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable

import httpx

from cpersona import proxy_stdio, service
from cpersona._vendored_mcp_common import fileperms

logger = logging.getLogger("cpersona-proxy")

REMOTES_PATH = "~/.cpersona/remotes.json"
#: The one form of the list this module reads.
LIST_VERSIONS = (1,)

#: How long the helper has to answer. It may renew a token over the network first.
HELPER_TIMEOUT_SECS = 20.0
#: When its answer is given up on whatever became of it: on Windows a program it started
#: can hold its output open once it was ended, and reading that has no time limit.
ASKING_TIMEOUT_SECS = 25.0

_ID = re.compile(r"r_[0-9a-f]{8}")
#: What may stand in an Authorization header. Another character would make the HTTP
#: client refuse the header, in an error that repeats it.
_TOKEN = re.compile(r"[!-~]+")

USAGE = """\
usage: cpersona proxy --remote ID

Relays a client that speaks MCP over stdio to a remote CPersona server registered in
CPersona+, which writes this command into the AI apps it connects. ID is the server's
id there: r_ and eight hexadecimal digits."""

EXPIRED = "Remote authentication expired; sign in again in CPersona+."
UNKNOWN = "This remote server is no longer registered in CPersona+; open CPersona+ and choose again what this AI app connects to."
NO_APP = "CPersona+, which keeps the sign-in to this remote server, was not found; open CPersona+ once, then try again."
NO_ANSWER = "CPersona+ did not give what is needed to reach this remote server; open CPersona+, bring it and CPersona up to date, then try again."
OTHER_ADDRESS = (
    "CPersona+ has the sign-in for another address than the one registered for this remote server, so nothing was sent; "
    "open CPersona+ and register the server again."
)
NOT_HTTPS = (
    "The address registered for this remote server is not an https address alone, so nothing was sent; "
    "open CPersona+ and register the server with its https address."
)

#: What the client is told for each error the helper names.
_TOLD = {
    "auth_expired": EXPIRED,
    "unknown_remote": UNKNOWN,
    "keychain_unavailable": (
        "CPersona+ could not open the system's credential store, which keeps the sign-in to this remote server; "
        "unlock it, then try again."
    ),
    "offline": (
        "CPersona+ could not reach the network to renew the sign-in to this remote server; check the connection, then try again."
    ),
}


def _too_slow() -> str:
    return (
        f"CPersona+ did not answer within {HELPER_TIMEOUT_SECS:g} seconds; open CPersona+, "
        "see whether the system is asking for your permission, then try again."
    )


class RemoteError(Exception):
    """The remote server cannot be used now; the message is what the client is told.

    ``why`` says in one word what is wrong with the list or with what it names, for
    ``cpersona doctor``, which tells it in words of its own; empty for the rest."""

    def __init__(self, message: str, why: str = "") -> None:
        super().__init__(message)
        self.why = why


def asked_for(args: list[str]) -> str | None:
    """The id in ``--remote ID``, what ``cpersona proxy`` takes; None for anything else."""
    return args[1] if len(args) == 2 and args[0] == "--remote" and _ID.fullmatch(args[1]) else None


def _writing() -> tuple[int, ...] | None:
    """What tells one writing of the list from the next, without reading it; None while
    there is none. CPersona+ puts a new file in its place for each change."""
    try:
        st = os.stat(os.path.expanduser(REMOTES_PATH), follow_symlinks=False)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def listed(remote_id: str) -> tuple[object, str]:
    """The helper as the list names it, and the MCP address of the server registered as
    ``remote_id``."""
    path = os.path.expanduser(REMOTES_PATH)
    unreadable = RemoteError(
        f"The list of remote servers at {REMOTES_PATH} cannot be read; open CPersona+ and bring it and CPersona up to date.",
        "list_unreadable",
    )
    try:
        # Named: a label in it may be in any language, and Windows would not read UTF-8.
        text = fileperms.read_private(path, encoding="utf-8")
    except FileNotFoundError:
        raise RemoteError(UNKNOWN, "not_registered") from None
    except UnicodeDecodeError:
        raise unreadable from None
    except (OSError, ValueError):
        raise RemoteError(
            f"The list of remote servers at {REMOTES_PATH} is not this user's private file, so it is not used; "
            "quit CPersona+ and open it again, which writes the list anew, then try again.",
            "list_not_private",
        ) from None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise unreadable from None
    if not isinstance(data, dict) or data.get("version") not in LIST_VERSIONS or not isinstance(data.get("remotes"), list):
        raise unreadable
    row = next((row for row in data["remotes"] if isinstance(row, dict) and row.get("id") == remote_id), None)
    if row is None:
        raise RemoteError(UNKNOWN, "not_registered")
    url = f"{row.get('base_url')}/mcp"
    # Read as the request will read it. A user or a password in it would be sent in
    # place of the token.
    if proxy_stdio._refused_remote_url(url) is not None or any(
        (httpx.URL(url).userinfo, httpx.URL(url).query, httpx.URL(url).fragment)
    ):
        raise RemoteError(NOT_HTTPS, "address_refused")
    return data.get("helper"), url


def is_program(helper: object, is_there: Callable[[str], bool] | None = None) -> bool:
    """Whether ``helper`` names a file by its whole path: another path would be looked up
    from the folder the AI app starts in. ``is_there`` answers for a path instead of a
    look at the disk, for a caller that does not look everywhere."""
    return isinstance(helper, str) and os.path.isabs(helper) and (is_there or os.path.isfile)(helper)


def credential(remote_id: str, refresh: bool) -> tuple[str, str]:
    """The address and the token of the server registered as ``remote_id``, a token
    that is renewed first with ``refresh``.

    The list is read each time, since CPersona+ may have moved, or the server have been
    removed or given another address, while the AI app stayed open. ``_Credential`` asks
    again as soon as the list was written anew.
    """
    helper, url = listed(remote_id)
    if not is_program(helper):
        raise RemoteError(NO_APP)
    try:
        ended = subprocess.run(
            [helper, "--credential-for", remote_id, *(["--refresh"] if refresh else [])],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=HELPER_TIMEOUT_SECS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # only Windows has it
        )
    except subprocess.TimeoutExpired:
        # Not chained, here and below: the exception holds what the helper had written.
        raise RemoteError(_too_slow()) from None
    except OSError as e:
        logger.error("CPersona+ could not be started: %s", e.strerror)
        raise RemoteError(NO_APP) from None
    try:
        [line] = ended.stdout.splitlines()
        answer = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):  # more lines than one or none, too
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if ended.returncode != 0:
        logger.error("CPersona+ ended with code %d when it was asked for the sign-in", ended.returncode)
        error = answer.get("error") if ended.returncode == 1 else None
        raise RemoteError(_TOLD.get(error, NO_ANSWER) if isinstance(error, str) else NO_ANSWER)
    given, token = answer.get("url"), answer.get("token")
    if not isinstance(given, str) or not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise RemoteError(NO_ANSWER)
    if given != url:
        raise RemoteError(OTHER_ADDRESS)
    return url, token


class _Credential:
    """What ``Target.recover`` and ``Target.stale`` are for a registered server."""

    def __init__(self, remote_id: str) -> None:
        self.remote_id = remote_id
        self.asking: asyncio.Task | None = None
        self.renewing = False
        #: The writing of the list the token in use was asked for with.
        self.asked_with: tuple[int, ...] | None = None

    def stale(self) -> bool:
        """Whether the list was written since: the server may have been removed, or the
        user have signed out of it, and the token would go on being used until it ends."""
        return _writing() != self.asked_with

    async def ask(self, target: proxy_stdio.Target, refresh: bool) -> str | None:
        before, writing = (target.url, target.token), _writing()
        try:
            given = await asyncio.wait_for(asyncio.to_thread(credential, self.remote_id, refresh), ASKING_TIMEOUT_SECS)
        except (RemoteError, TimeoutError) as e:
            # The next message asks anew, and none is sent with what there was before.
            target.url = target.token = ""
            told = str(e) or _too_slow()
            logger.error("%s", told)
            return told
        (target.url, target.token), self.asked_with = given, writing
        # The server refused just that.
        return EXPIRED if refresh and given == before else None

    async def recover(self, target: proxy_stdio.Target, sent_with: str | None) -> str | None:
        """Awaited for a token: before a message while there is none to use (``sent_with``
        None), and once for a message the server refused with 401.

        The messages waiting at one time share one run of the helper and its answer, a
        failure included. A message refused with a token that has been renewed since goes
        again with the new one, and one that comes after a failure asks again: the person
        may have signed in meanwhile.
        """
        if sent_with is not None and self.asking is not None and not (self.renewing or self.asking.done()):
            # Asked for because the list was written: that may give the refused token again.
            refusal = await self.asking
            if refusal is not None:
                return refusal
        if target.url and target.token != sent_with and not self.stale():
            return None
        if self.asking is None or self.asking.done():
            # Another token than the refused one is there when only the list is newer.
            self.renewing = sent_with is not None and (not target.url or target.token == sent_with)
            self.asking = asyncio.create_task(self.ask(target, self.renewing))
        return await self.asking


def main(args: list[str]) -> int:
    """``cpersona proxy``: 0 once the client has closed its end, 2 for other arguments."""
    remote_id = asked_for(args)
    if remote_id is None:
        print(USAGE, file=sys.stderr)
        return 2
    # No address yet: the first message asks for it, so that whatever is wrong is the
    # answer to that message. A process that exits instead shows up as a server that
    # failed to start, with the reason in a log the person may never open.
    credentials = _Credential(remote_id)
    target = proxy_stdio.Target(
        url="",
        token="",
        headers=service.tool_surface_headers(),
        recover=credentials.recover,
        expired=EXPIRED,
        stale=credentials.stale,
    )
    # It logs each answer's status line, whose text is the server's to choose.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(proxy_stdio.main(target))
    return 0
