"""The sockets the local service and the dashboard listen on (cpersona/_vendored_mcp_common/listen.py):
one port, held on 127.0.0.1 and on ::1, since a browser looks a ``*.localhost``
name up on ::1 first and would send the page's sign-in to whatever listens there."""

from __future__ import annotations

import errno
import socket

import pytest

from cpersona._vendored_mcp_common import listen


def _has_v6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


def _close(socks):
    for sock in socks:
        sock.close()


@pytest.mark.skipif(not _has_v6_loopback(), reason="this machine has no ::1")
def test_the_port_is_held_on_both_loopback_addresses():
    socks, serves_page = listen.loopback()
    try:
        assert serves_page
        assert [s.family for s in socks] == [socket.AF_INET, socket.AF_INET6]
        port = socks[0].getsockname()[1]
        assert socks[0].getsockname() == ("127.0.0.1", port)
        assert socks[1].getsockname()[:2] == ("::1", port)
        # No other program takes the port on ::1, where a browser looks first.
        other = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            with pytest.raises(OSError):
                other.bind(("::1", port))
        finally:
            other.close()
    finally:
        _close(socks)


class _Opened:
    """Stands in for ``open_socket``: real sockets on 127.0.0.1, and on ::1 the
    errors a test gives, in order."""

    def __init__(self, v6_errors):
        self.v6_errors = list(v6_errors)
        self.v4 = []
        self.exclusive = []

    def __call__(self, family, host, port, exclusive):
        self.exclusive.append(exclusive)
        if family == socket.AF_INET6:
            if self.v6_errors:
                code = self.v6_errors.pop(0)
                if code is not None:
                    raise OSError(code, "test")
            return _Fake(port)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        self.v4.append(sock)
        return sock


class _Fake:
    family = socket.AF_INET6

    def __init__(self, port):
        self.port = port

    def getsockname(self):
        return ("::1", self.port, 0, 0)

    def close(self):
        pass


def test_a_port_whose_v6_is_taken_is_let_go_for_another(monkeypatch):
    opened = _Opened([errno.EADDRINUSE, None])
    monkeypatch.setattr(listen, "open_socket", opened)
    socks, serves_page = listen.loopback()
    try:
        assert serves_page and len(socks) == 2
        first, second = opened.v4
        # The first port could not be held on ::1: its 127.0.0.1 socket was closed,
        # and the port given is the one held on both.
        assert first.fileno() == -1
        assert socks[0] is second and socks[1].port == second.getsockname()[1]
    finally:
        _close(opened.v4)


def test_a_machine_without_v6_is_served_on_127_0_0_1_alone(monkeypatch):
    # No program can listen on a ::1 the machine does not have.
    for code in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
        opened = _Opened([code])
        monkeypatch.setattr(listen, "open_socket", opened)
        socks, serves_page = listen.loopback()
        try:
            assert serves_page and socks == opened.v4 and len(socks) == 1
        finally:
            _close(opened.v4)


def test_when_v6_is_never_held_no_page_is_served(monkeypatch):
    opened = _Opened([errno.EADDRINUSE] * listen.ATTEMPTS)
    monkeypatch.setattr(listen, "open_socket", opened)
    socks, serves_page = listen.loopback()
    try:
        assert not serves_page
        # Still a socket on 127.0.0.1, for what reaches the service by its address;
        # every earlier one is closed.
        assert socks == [opened.v4[-1]] and len(opened.v4) == listen.ATTEMPTS + 1
        assert all(sock.fileno() == -1 for sock in opened.v4[:-1])
    finally:
        _close(opened.v4)


class _Recorder:
    """A socket that records the options set on it and the address it is bound to."""

    def __init__(self, family, _kind):
        self.family, self.options, self.bound, self.backlog = family, [], None, None

    def setsockopt(self, level, option, value):
        self.options.append((level, option, value))

    def bind(self, address):
        self.bound = address

    def listen(self, backlog):
        self.backlog = backlog

    def close(self):
        pass


def test_on_windows_each_socket_takes_its_port_for_itself(monkeypatch):
    # bug-985: a socket that allows sharing (SO_REUSEADDR, which uvicorn and the
    # standard library's HTTP server set) is shared on Windows with another that asks.
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", 0x7FFF, raising=False)
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        for exclusive in (True, False):
            sock = listen.open_socket(family, host, 4321, exclusive, make=_Recorder)
            options = {option for _level, option, _value in sock.options}
            assert (socket.SO_EXCLUSIVEADDRUSE in options) is exclusive
            assert socket.SO_REUSEADDR not in options
            assert sock.bound == (host, 4321) and sock.backlog == listen.BACKLOG


def test_the_exclusive_bind_is_the_default_only_on_windows(monkeypatch):
    # The rule is asked of both platforms here, so it is checked wherever the
    # suite runs, not only on Windows.
    assert listen.exclusive_by_default("nt") is True
    assert listen.exclusive_by_default("posix") is False
    for default in (True, False):
        opened = _Opened([None])
        monkeypatch.setattr(listen, "open_socket", opened)
        monkeypatch.setattr(listen, "exclusive_by_default", lambda default=default: default)
        socks, _ = listen.loopback()
        _close(opened.v4)
        assert opened.exclusive == [default, default]


def test_the_sockets_queue_as_many_connections_as_uvicorns_own():
    # The service binds its sockets itself and hands them to uvicorn, which then
    # does not choose their backlog; they keep the one uvicorn would have chosen.
    import inspect

    import uvicorn

    assert listen.BACKLOG == inspect.signature(uvicorn.Config.__init__).parameters["backlog"].default
