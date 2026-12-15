"""The sockets the local service and the dashboard listen on: one port the system
picks, held on 127.0.0.1 and on ::1.

A browser resolves a ``*.localhost`` name, which is how the dashboard's page is
reached, to ::1 as well as to 127.0.0.1, and tries ::1 first. A port held on
127.0.0.1 alone leaves the same port on ::1 to any program on the machine,
another account's included, and the browser would send that program the page's
sign-in code and its session. So the port is held on both addresses, and a port
whose ::1 is already taken is let go and another one picked. On a machine with
no ::1, no program can listen there, and 127.0.0.1 is enough.

On Windows each socket takes its port for itself (``SO_EXCLUSIVEADDRUSE``),
because a socket that allows sharing (``SO_REUSEADDR``, which the standard
library's HTTP server sets, and uvicorn when it binds for ``--reload`` or
``--workers``) is shared there with another socket that asks for it, even another
account's. Elsewhere no option is needed: without
``SO_REUSEADDR`` no other socket can bind the same address and port while this
one is open.
"""

from __future__ import annotations

import errno
import os
import socket

#: How many ports to try before giving up on holding one on both addresses.
ATTEMPTS = 16
#: How many connections wait to be accepted: uvicorn's own default, which the
#: service's sockets would have had had uvicorn bound them.
BACKLOG = 2048

# The errors that say this machine has no ::1, so that no program can listen there.
_NO_V6 = frozenset(
    code
    for code in (
        errno.EADDRNOTAVAIL,
        errno.EAFNOSUPPORT,
        getattr(errno, "WSAEADDRNOTAVAIL", None),
        getattr(errno, "WSAEAFNOSUPPORT", None),
    )
    if code is not None
)


def exclusive_by_default(platform_name: str = os.name) -> bool:
    """Whether a socket takes its port for itself unless told: on Windows only."""
    return platform_name == "nt"


def open_socket(family: int, host: str, port: int, exclusive: bool, make=socket.socket) -> socket.socket:
    """A socket listening at ``host`` and ``port``."""
    sock = make(family, socket.SOCK_STREAM)
    try:
        if exclusive:
            # bug-985: on Windows the port is taken for this socket alone.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((host, port))
        sock.listen(BACKLOG)
    except BaseException:
        sock.close()
        raise
    return sock


def loopback(exclusive: bool | None = None) -> tuple[list[socket.socket], bool]:
    """Sockets listening at one port: on 127.0.0.1, and on ::1 where the machine
    has one. Also returns whether a ``*.localhost`` page can be served at that port:
    False only when ::1 exists but no port could be held there, in which case the
    127.0.0.1 socket is still returned, for what reaches the port by its address.
    """
    exclusive = exclusive_by_default() if exclusive is None else exclusive
    for _ in range(ATTEMPTS):
        v4 = open_socket(socket.AF_INET, "127.0.0.1", 0, exclusive)
        try:
            v6 = open_socket(socket.AF_INET6, "::1", v4.getsockname()[1], exclusive)
        except OSError as exc:
            if exc.errno in _NO_V6:
                return [v4], True
            # Taken: try another port.
            v4.close()
            continue
        return [v4, v6], True
    return [open_socket(socket.AF_INET, "127.0.0.1", 0, exclusive)], False
