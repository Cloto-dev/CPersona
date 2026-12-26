"""A store kept stopped (cpersona/service.py, ``hold``): ``cpersona service hold``
stops its service and keeps it stopped, ``cpersona service start`` lifts the hold
and starts it, and ``cpersona service stop`` stays the pause the next use undoes.

What has to hold:

- no way a service comes up starts a held store: a relay's first attempt and its
  recovery, the dashboard and the importer (all through ``ensure``), and the
  service process itself, which looks for the hold once it holds its lock;
- a held store's clients are told why, in words an AI assistant can pass on;
- the hold is a file whose presence is the state, private, lasting, written and
  removed under the store's start lock, and written before the liveness lock is
  looked at, so a service starting at that moment is either told or stopped;
- ``start`` lifts it and starts the service with the settings the store's clients
  use, through ``ensure``;
- ``service list`` shows held stores, the ones whose record has gone included.

Most tests run a stand-in for the service (tests/test_local_service.py,
``_STAND_IN``) that honours the hold as the service does; one runs real services.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time

import httpx
import pytest

from cpersona import checks, config, entry, known_stores, proxy_stdio, server, service, tool_cli
from cpersona._vendored_mcp_common import fileperms, resident, service_proof
from cpersona.dashboard import client
from cpersona.importer import write
from tests import test_local_service as local
from tests.test_local_service import _STAND_IN, _Client, _found, _has_ended, _start_2_7_0a1

# The fixtures of the local service's tests, used here as they are there.
isolated, no_spawn, stand_in = local.isolated, local.no_spawn, local.stand_in


def _edited(code: str, find: str, add: str, before: bool = False) -> str:
    assert code.count(find) == 1, find
    return code.replace(find, add + find if before else find + add)


# The stand-in, honouring the hold as the service does (server._hold_service_liveness):
# once it holds its liveness lock it exits if its store is held. It also marks the
# moment it holds the lock (STAND_IN_LOCKED), records itself only after
# STAND_IN_RECORD_AFTER seconds, and writes down whether its store was held when it
# was asked to stop (STAND_IN_SAW_HOLD).
_HOLDING_STAND_IN = _edited(
    _STAND_IN,
    "held = service.hold_liveness(key)\nif held is None:\n    sys.exit(1)\n",
    "if service.is_held(service.service_key(service.store_path())):\n    sys.exit(3)\n"
    "if os.environ.get('STAND_IN_LOCKED'):\n    open(os.environ['STAND_IN_LOCKED'], 'w').close()\n",
)
_HOLDING_STAND_IN = _edited(
    _HOLDING_STAND_IN,
    "        self.do_GET()\n        if stops:\n",
    "        if os.environ.get('STAND_IN_SAW_HOLD'):\n"
    "            with open(os.environ['STAND_IN_SAW_HOLD'], 'a') as fh:\n"
    "                fh.write(str(service.is_held(key)) + '\\n')\n",
    before=True,
)
_HOLDING_STAND_IN = _edited(
    _HOLDING_STAND_IN,
    'httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)\n',
    "time.sleep(float(os.environ.get('STAND_IN_RECORD_AFTER', '0')))\n",
    before=True,
)


@pytest.fixture
def held_env(isolated, tmp_path, monkeypatch):
    """``isolated``, with the store's list of settings in a scratch file and the
    process's own environment naming no store (a terminal's)."""
    stores = str(tmp_path / "stores.json")
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", stores)
    monkeypatch.setattr(config, "DASHBOARD_STORES", True)
    monkeypatch.delenv("CPERSONA_DB_PATH", raising=False)
    monkeypatch.delenv("CPERSONA_MAX_MEMORIES", raising=False)
    fileperms.makedirs_private(service.service_dir())
    return isolated | {"CPERSONA_DASHBOARD_STORES_PATH": stores}


def _key(env) -> str:
    return service.service_key(service.store_path(env))


def _hold_file(env, content: str | None = None) -> str:
    """Keep ``env``'s store stopped by writing its hold directly, as another process would."""
    key = _key(env)
    if content is None:
        resident.write_record(service.hold_path(key), {"key": key, "store": service.store_path(env), "held_at": 1.0})
    else:
        with open(service.hold_path(key), "w") as fh:
            fh.write(content)
    return key


def _as_this_process(monkeypatch, env) -> None:
    """Give this process ``env``'s store settings and no others, as an AI app gives
    the server it launches."""
    for name in list(os.environ):
        if name.startswith(service.SETTING_PREFIXES):
            monkeypatch.delenv(name)
    for name, value in env.items():
        if name.startswith(service.SETTING_PREFIXES):
            monkeypatch.setenv(name, value)


def _with_a_neighbour(env, tmp_path, beside: str) -> tuple[dict, dict]:
    """The environments of two stores: one to act on, and another whose key sorts
    before (``"smaller"``) or after (``"larger"``) its key. Keys are hashes of paths
    in a scratch folder, so which comes first is looked up, not left to the run."""
    envs = sorted((env | {"CPERSONA_DB_PATH": str(tmp_path / f"{n}.db")} for n in ("k", "l", "m")), key=_key)
    return envs[1], envs[0] if beside == "smaller" else envs[2]


class _Clock:
    """Stands in for the ``time`` module of cpersona/service.py: only a sleep moves
    it, and by exactly what was asked, so a test can stand on the moment a wait ends."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.naps = 0
        self.during_nap = lambda: None
        monkeypatch.setattr(service, "time", self)

    def monotonic(self) -> float:
        return self.now

    time = monotonic

    def sleep(self, secs: float) -> None:
        if secs < 0:
            raise ValueError("sleep length must be non-negative")
        self.now = round(self.now + secs, 6)
        self.naps += 1
        assert self.now < 1200.0, "still waiting long after the wait should have ended"
        self.during_nap()


def _command(*args, capsys) -> tuple[int, str, str]:
    code = entry._service_command(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


# --- no service of a held store is started ------------------------------------------


def test_a_held_store_starts_no_service_and_its_client_is_told_why(held_env, no_spawn):
    key = _hold_file(held_env)
    with pytest.raises(service.ServiceHeld) as held:
        service.ensure(held_env)
    store = service.store_path(held_env)
    assert str(held.value) == service.held_message(store, key)
    assert store in str(held.value) and f"`cpersona service start {key}`" in str(held.value)
    assert "tell the user" in str(held.value)
    assert no_spawn == []
    # A reader that takes any running service is refused too.
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env, any_settings=True, patient=False)
    # So is a command that only looks for one, rather than told that none runs.
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env, any_settings=True, start=False)
    assert no_spawn == []


def test_the_list_command_prints_the_services_as_json_and_says_when_there_are_none(monkeypatch, capsys):
    # As the shell hands it over: equal to the literal in the code, and not the same object.
    command = "".join(["li", "st"])
    rows = [{"key": "k1", "running": True}]
    monkeypatch.setattr(service, "known_services", lambda: rows)
    assert _command(command, capsys=capsys) == (0, '[\n {\n  "key": "k1",\n  "running": true\n }\n]\n', "")
    rows.clear()
    assert _command(command, capsys=capsys) == (0, "No local services recorded.\n", "")


@pytest.mark.parametrize("noted", [True, False])
def test_a_tool_command_on_a_held_store_is_refused_and_says_why(held_env, no_spawn, capsys, noted):
    # With the settings its clients ran it with noted, or none: neither starts it.
    key, store = _hold_file(held_env), service.store_path(held_env)
    open(store, "w").close()
    if noted:
        known_stores.remember(store, service.store_settings(held_env))
    assert (known_stores.settings_of(store) is not None) is noted
    assert tool_cli.call_tool(["store", "x", "--agent_id", "a"], held_env) == 2
    out, err = capsys.readouterr()
    assert (out, err) == ("", f"cpersona store: {service.held_message(store, key)}\n")
    assert no_spawn == []


def test_a_held_store_leaves_another_version_s_service_alone(held_env, stand_in, monkeypatch):
    # Neither stopped for a service of this version, which would not start, nor
    # joined: a client of an earlier version keeps it, and this one is refused.
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    legacy = _start_2_7_0a1(held_env)
    older = service.ensure(held_env | {"STAND_IN_VERSION": "2.6.0", "CPERSONA_DB_PATH": held_env["CPERSONA_DB_PATH"] + "-b"})
    _hold_file(held_env)
    _hold_file(held_env | {"CPERSONA_DB_PATH": held_env["CPERSONA_DB_PATH"] + "-b"})
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env)
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env | {"CPERSONA_DB_PATH": held_env["CPERSONA_DB_PATH"] + "-b"})
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env, any_settings=True, start=False)
    time.sleep(0.3)
    assert len(children) == 2 and all(child.alive() for child in children)
    assert service._liveness_held(legacy) and service._read_info(legacy) is not None
    assert service._liveness_held(older.key)


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"key": "another"}'])
def test_a_hold_that_cannot_be_read_still_holds(held_env, no_spawn, content):
    key = _hold_file(held_env, content)
    assert service.is_held(key)
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env)
    assert no_spawn == []


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_a_hold_whose_permissions_were_widened_still_holds(held_env, no_spawn):
    key = _hold_file(held_env)
    os.chmod(service.hold_path(key), 0o644)
    assert service.is_held(key)
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env)
    # Its store is not taken from a file others can write.
    assert service._hold_info(key) == {}


def test_the_hold_is_private_and_outlives_the_process_that_wrote_it(held_env):
    store = service.store_path(held_env)
    assert service.hold(store) is False  # no service was running
    key = _key(held_env)
    if fileperms.mode_bits_are_enforced():
        assert oct(os.stat(service.hold_path(key)).st_mode & 0o777) == "0o600"
    # Asked again by a process that never saw it written, as after a restart.
    done = subprocess.run(
        [sys.executable, "-c", "import sys; from cpersona import service; print(service.is_held(sys.argv[1]))", key],
        env=held_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.stdout.strip() == "True", done.stderr
    assert service._hold_info(key)["store"] == store


# --- hold ---------------------------------------------------------------------------


def test_hold_writes_the_hold_before_it_asks_the_service_to_stop(held_env, stand_in, tmp_path):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    saw = tmp_path / "saw"
    running = service.ensure(held_env | {"STAND_IN_SAW_HOLD": str(saw)})
    assert service.hold(service.store_path(held_env)) is True
    assert _has_ended(children[0])
    assert saw.read_text().split() == ["True"]
    assert service.is_held(running.key) and not service._liveness_held(running.key)


def _start_outside_a_relay(env, extra) -> str:
    """Start the stand-in as the store's service the way a relay does, but without the
    start lock, as one a relay killed after starting it is left: it runs on alone."""
    key = _key(env)
    service._spawn(
        env
        | extra
        | {
            "CPERSONA_SERVICE_KEY": key,
            "CPERSONA_SERVICE_TOKEN": "late-token",
            "CPERSONA_SERVICE_SALT": "s",
            "CPERSONA_SERVICE_SETTINGS": "{}",
        },
        service.log_path(key),
    )
    return key


@pytest.mark.parametrize("left_behind", [False, True], ids=["no-record", "a-record-left-behind"])
def test_hold_stops_a_service_that_records_itself_only_later(held_env, stand_in, tmp_path, monkeypatch, left_behind):
    # It took its liveness lock before the hold was written, so it does not look for
    # the hold again; it has no record yet to be asked through. Where a service that
    # ended left its record behind, that one is asked first, to no effect: the
    # running service is asked again once its own record, with its own token,
    # replaces it.
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 8.0)
    key = _key(held_env)
    if left_behind:
        service._write_info(
            key,
            {
                "key": key,
                "store": service.store_path(held_env),
                "port": 1,
                "pid": os.getpid(),
                "token": "left-behind",
                "proof": service_proof.VERSION,
            },
        )
    locked = tmp_path / "locked"
    assert _start_outside_a_relay(held_env, {"STAND_IN_LOCKED": str(locked), "STAND_IN_RECORD_AFTER": "1.0"}) == key
    deadline = time.monotonic() + 30
    while not locked.exists():
        assert time.monotonic() < deadline and children[0].alive(), service._log_tail(key)
        time.sleep(0.02)
    if left_behind:
        assert service._read_info(key)["token"] == "left-behind"
    else:
        assert service._read_info(key) is None
    started = time.monotonic()
    assert service.hold(service.store_path(held_env)) is True
    assert time.monotonic() - started < 6.0
    assert _has_ended(children[0])


def test_hold_stops_the_services_earlier_versions_run_for_the_store(held_env, stand_in, monkeypatch):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    legacy = _start_2_7_0a1(held_env)
    assert service.hold(service.store_path(held_env)) is True
    assert _has_ended(children[0]) and not service._liveness_held(legacy)


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_a_running_service_whose_record_cannot_be_used_is_reported_not_raised(held_env, monkeypatch):
    # Its record is not this user's private file, so it is not followed: the
    # service is not asked, and the hold says so once the wait is over.
    key = _key(held_env)
    service._write_info(key, {"key": key, "port": 1, "pid": os.getpid(), "token": "t", "proof": 1})
    os.chmod(service._info_path(key), 0o644)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 0.3)
    alive = service.hold_liveness(key)
    try:
        with pytest.raises(service.ServiceError, match="has no record it can be asked through"):
            service.hold(service.store_path(held_env))
    finally:
        os.close(alive)
    assert service.is_held(key)


def test_a_service_that_does_not_stop_is_reported_and_the_store_stays_held(held_env, stand_in, monkeypatch, capsys):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    running = service.ensure(held_env | {"STAND_IN_STOPS": "0"})
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 0.5)
    code, out, err = _command("hold", service.store_path(held_env), capsys=capsys)
    assert code == 1 and "has not stopped within 0.5 seconds" in err and "kept stopped" in err
    assert service.is_held(running.key) and children[0].alive()
    # No client of this version starts or joins it meanwhile.
    with pytest.raises(service.ServiceHeld):
        service.ensure(held_env)


def _record_a_running_service(env) -> tuple[str, int]:
    """Record a service for ``env``'s store and hold its liveness lock as that service
    would; return its key and the lock, which the caller closes."""
    key = _key(env)
    service._write_info(
        key,
        {
            "key": key,
            "store": service.store_path(env),
            "port": 1,
            "pid": os.getpid(),
            "token": "running-token",
            "proof": service_proof.VERSION,
        },
    )
    return key, service.hold_liveness(key)


def test_hold_asks_a_service_once_and_waits_no_longer_than_it_says(held_env, monkeypatch):
    # A service finishing a long request is not sent the request to stop again at
    # every look, and the user has an answer once the time the message names is over.
    key, alive = _record_a_running_service(held_env)
    asked = []
    monkeypatch.setattr(service, "_ask_to_stop", lambda *args: asked.append(args))
    clock = _Clock(monkeypatch)
    try:
        with pytest.raises(service.ServiceError, match="was asked to stop and has not stopped within 60 seconds"):
            service.hold(service.store_path(held_env))
    finally:
        os.close(alive)
    assert clock.now == 1060.0
    assert asked == [(1, "running-token", True)]
    assert service.is_held(key)


@pytest.mark.parametrize(
    "late, at", [(0.0, [1000.0, 1001.0, 1002.0]), (0.01, [1000.0, 1001.02, 1002.04])], ids=["on time", "overslept"]
)
def test_a_request_to_stop_that_got_no_answer_is_sent_again(held_env, monkeypatch, late, at):
    # A process that is swapped out or just waking may never have had the first one.
    _, alive = _record_a_running_service(held_env)
    clock, locks, asked = _Clock(monkeypatch), [alive], []

    def send(method, port, route, token, **kwargs):
        asked.append((route, clock.now))
        if len(asked) < 3:
            raise httpx.ReadTimeout("not in time")
        return httpx.Response(200)

    def end_a_while_after_the_answer():
        clock.now = round(clock.now + late, 6)  # a sleep lasts a little longer than it was asked to
        if asked and clock.now >= asked[-1][1] + 5 and len(asked) == 3 and locks:
            os.close(locks.pop())

    monkeypatch.setattr(service, "_send", send)
    clock.during_nap = end_a_while_after_the_answer
    try:
        assert service.hold(service.store_path(held_env)) is True
    finally:
        for fd in locks:
            os.close(fd)
    # Not at every look, and not once it has answered.
    assert [route for route, _ in asked] == ["stop"] * 3
    assert [when for _, when in asked] == at


def test_a_service_that_takes_the_place_of_one_that_answered_is_asked_too(monkeypatch):
    # One held the lock whenever it was looked at, and never the same one for long.
    _Clock(monkeypatch)
    asked = []

    def ask(port, token, proven):
        asked.append(token)
        return True

    monkeypatch.setattr(service, "_ask_to_stop", ask)
    looks = iter(["first", "first", "second", "second"])
    held = iter([True] * 4 + [False])
    done = service.stop_and_wait(lambda: next(held), lambda: {"port": 1, "token": next(looks)}, 1060.0)
    assert done == (True, True) and asked == ["first", "second"]


def test_hold_returns_within_moments_of_the_service_ending(held_env, monkeypatch):
    _, alive = _record_a_running_service(held_env)
    monkeypatch.setattr(service, "_ask_to_stop", lambda *args: None)
    clock, locks = _Clock(monkeypatch), [alive]

    def end_during_the_second_nap():
        if clock.naps == 2:
            os.close(locks.pop())

    clock.during_nap = end_during_the_second_nap
    try:
        assert service.hold(service.store_path(held_env)) is True
    finally:
        for fd in locks:
            os.close(fd)
    assert clock.naps == 2 and clock.now - 1000.0 < 0.5


# --- the service process ------------------------------------------------------------


def test_a_service_of_a_held_store_exits_and_lets_go_of_its_locks(monkeypatch, tmp_path, caplog):
    # Asked by the store's own key, whatever key its relay passed ("k1" here).
    store = str(tmp_path / "a.db")
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("CPERSONA_DB_PATH", store)
    monkeypatch.setenv("CPERSONA_SERVICE_KEY", "k1")
    monkeypatch.setattr(server, "_liveness_fd", None)
    monkeypatch.setattr(server, "_legacy_liveness_fds", [])
    key = service.service_key(store)
    resident.write_record(service.hold_path(key), {"key": key, "store": store, "held_at": 1.0})
    try:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exited:
            server._hold_service_liveness()
    finally:
        for fd in [server._liveness_fd, *server._legacy_liveness_fds]:
            if fd is not None:
                os.close(fd)
    assert exited.value.code == 1 and server._liveness_fd is None
    assert service.held_message(store, key) in caplog.text
    assert not service._liveness_held("k1")
    assert not any(service._liveness_held(legacy) for legacy in service.legacy_keys(store))
    os.remove(service.hold_path(key))
    server._hold_service_liveness()
    for fd in [server._liveness_fd, *server._legacy_liveness_fds]:
        os.close(fd)


def test_a_service_looks_for_the_hold_only_once_it_holds_its_lock(monkeypatch, tmp_path, caplog):
    # `cpersona service hold` writes the hold, then looks at the liveness lock. Here
    # the hold is written the moment this service has taken that lock, as a hold run
    # between the two would write it: it then finds the lock held and asks the
    # service to stop. A service that had looked for the hold before taking the lock
    # would find none and serve a store the user was told is stopped, the hold having
    # found the lock still free and reported no service running.
    store = str(tmp_path / "a.db")
    key = service.service_key(store)
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("CPERSONA_DB_PATH", store)
    monkeypatch.setenv("CPERSONA_SERVICE_KEY", key)
    monkeypatch.setattr(server, "_liveness_fd", None)
    monkeypatch.setattr(server, "_legacy_liveness_fds", [])
    real_hold_liveness = service.hold_liveness

    def hold_liveness(each):
        fd = real_hold_liveness(each)
        if each == key and fd is not None:
            resident.write_record(service.hold_path(key), {"key": key, "store": store, "held_at": 1.0})
        return fd

    monkeypatch.setattr(service, "hold_liveness", hold_liveness)
    try:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exited:
            server._hold_service_liveness()
    finally:
        for fd in [server._liveness_fd, *server._legacy_liveness_fds]:
            if fd is not None:
                os.close(fd)
    assert exited.value.code == 1 and server._liveness_fd is None and server._legacy_liveness_fds == []
    assert service.held_message(store, key) in caplog.text
    assert not any(service._liveness_held(each) for each in (key, *service.legacy_keys(store)))


def test_a_service_of_a_held_store_exits_before_opening_it(held_env):
    key = _hold_file(held_env)
    done = subprocess.run(
        [sys.executable, "-m", "cpersona"],
        env=held_env
        | {"CPERSONA_TRANSPORT": "local-service", "CPERSONA_SERVICE_TOKEN": "t", "CPERSONA_SERVICE_KEY": key},
        capture_output=True,
        text=True,
        # Within the test's own limit: a service that serves anyway is ended here.
        timeout=30,
    )
    assert done.returncode == 1, done.stderr[-500:]
    assert "CPersona is stopped for" in done.stderr
    assert not os.path.exists(held_env["CPERSONA_DB_PATH"])


# --- start --------------------------------------------------------------------------


def test_start_lifts_the_hold_before_the_service_looks_for_it(held_env, stand_in):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    key = _hold_file(held_env)
    found = service.ensure(held_env, any_settings=True, release=True)
    assert found.started and children[0].alive()
    assert not service.is_held(key)


def _note(env) -> None:
    """Note ``env``'s store with its settings, as its service does when it starts."""
    known_stores.remember(env["CPERSONA_DB_PATH"], service.store_settings(env))


def test_start_uses_the_settings_the_store_s_clients_use(held_env, stand_in, monkeypatch, capsys):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    clients = held_env | {"CPERSONA_MAX_MEMORIES": "777"}
    _note(clients)
    store = service.store_path(clients)
    open(store, "w").close()
    code, out, _ = _command("hold", store, capsys=capsys)
    assert code == 0 and "It stays stopped until" in out
    # From a terminal that names the store but has none of its other settings.
    monkeypatch.setenv("CPERSONA_DB_PATH", store)
    code, out, err = _command("start", store, capsys=capsys)
    assert code == 0, err
    assert out.startswith("Started the CPersona service for") and not service.is_held(_key(clients))
    joined = service.ensure(clients)
    assert joined.started is False and len(children) == 1
    # Started again on a running service, it says so and starts nothing.
    code, out, _ = _command("start", _key(clients), capsys=capsys)
    assert code == 0 and out.startswith("Already running:") and len(children) == 1


def test_start_with_nothing_noted_uses_the_callers_settings_only_for_the_same_store(held_env, stand_in, monkeypatch, capsys):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    store = service.store_path(held_env)
    key = _hold_file(held_env)
    # Unset: the hold is lifted, so the user is never locked out, but nothing starts
    # on this terminal's settings, which would refuse the store's clients.
    code, _, err = _command("start", store, capsys=capsys)
    assert code == 1 and "no settings are noted" in err and "no longer kept stopped" in err
    assert not service.is_held(key) and children == []
    # Naming another store: the same.
    _hold_file(held_env)
    monkeypatch.setenv("CPERSONA_DB_PATH", store + "-other")
    code, _, err = _command("start", store, capsys=capsys)
    assert code == 1 and not service.is_held(key) and children == []
    # Naming this store, as an AI app's configuration does: its settings.
    _hold_file(held_env)
    _as_this_process(monkeypatch, held_env | {"CPERSONA_MAX_MEMORIES": "5"})
    code, out, err = _command("start", key, capsys=capsys)
    assert code == 0, err
    assert len(children) == 1 and not service.is_held(key)
    joined = service.ensure(held_env | {"CPERSONA_MAX_MEMORIES": "5"})
    assert joined.started is False


@pytest.mark.parametrize("beside", ["smaller", "larger"])
def test_start_takes_no_settings_from_an_environment_naming_another_store(held_env, no_spawn, tmp_path, monkeypatch, capsys, beside):
    # Whichever way the two stores' keys sort: taking it would start the other
    # store's service in place of the one the user named.
    wanted, other = _with_a_neighbour(held_env, tmp_path, beside)
    key = _hold_file(wanted)
    _as_this_process(monkeypatch, other)
    code, _, err = _command("start", service.store_path(wanted), capsys=capsys)
    assert code == 1 and "no settings are noted" in err
    assert no_spawn == [] and not service.is_held(key)


def test_start_takes_the_running_service_whatever_its_settings(held_env, stand_in, monkeypatch, capsys):
    # An AI app's service runs already, with a setting this terminal does not have.
    # The user asked for a running service and there is one: not an error.
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    running = service.ensure(held_env | {"CPERSONA_MAX_MEMORIES": "777"})
    _as_this_process(monkeypatch, held_env)
    code, out, err = _command("start", service.store_path(held_env), capsys=capsys)
    assert code == 0, err
    assert out.startswith("Already running:") and f"(pid {running.pid})" in out
    assert len(children) == 1 and children[0].alive()


def test_start_finds_a_held_store_by_its_key_when_its_record_cannot_be_used(held_env, stand_in, capsys):
    # The hold still names the store, so a damaged record left beside it does not
    # stop the command every client of the store is told to pass on.
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    _note(held_env)
    key = _hold_file(held_env)
    with open(service._info_path(key), "w") as fh:
        fh.write("not json")
    code, out, err = _command("start", key, capsys=capsys)
    assert code == 0, err
    assert out.startswith(f"Started the CPersona service for {service.store_path(held_env)} ")
    assert len(children) == 1 and not service.is_held(key)


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_start_changes_nothing_when_the_list_of_settings_cannot_be_trusted(held_env, no_spawn, capsys):
    _note(held_env)
    os.chmod(held_env["CPERSONA_DASHBOARD_STORES_PATH"], 0o644)
    key = _hold_file(held_env)
    code, _, err = _command("start", service.store_path(held_env), capsys=capsys)
    assert code == 1 and "chmod 600" in err
    assert service.is_held(key) and no_spawn == []


def test_a_start_that_fails_leaves_the_hold_lifted_and_says_so(held_env, no_spawn, capsys):
    # The service is started once the hold is lifted, so a failed start leaves the
    # store to the next AI app that uses it; the user is told, not left to believe
    # the store still stays stopped.
    _note(held_env)
    key = _hold_file(held_env)
    code, _, err = _command("start", service.store_path(held_env), capsys=capsys)
    assert code == 1 and "did not start" in err and len(no_spawn) == 1
    assert not service.is_held(key)
    assert "no longer kept stopped" in err and "still kept stopped" not in err


def test_a_start_refused_before_the_hold_is_lifted_says_the_store_stays_stopped(held_env, no_spawn, monkeypatch, capsys):
    # As on Windows while a reader keeps the hold open for longer than release waits.
    _note(held_env)
    key = _hold_file(held_env)

    def remove_hold(key, wait=1.0):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(service, "_remove_hold", remove_hold)
    code, _, err = _command("start", service.store_path(held_env), capsys=capsys)
    assert code == 1 and "did not start" in err and no_spawn == []
    assert service.is_held(key)
    assert "still kept stopped" in err and "no longer kept stopped" not in err


def test_a_start_that_fails_for_a_store_not_held_says_nothing_of_a_hold(held_env, no_spawn, capsys):
    _note(held_env)
    code, _, err = _command("start", service.store_path(held_env), capsys=capsys)
    assert code == 1 and "did not start" in err and len(no_spawn) == 1
    assert "kept stopped" not in err


def test_release_tries_again_while_a_reader_holds_the_hold(held_env, monkeypatch):
    # On Windows a file another process is reading cannot be removed for a moment.
    key = _hold_file(held_env)
    real_remove, refused = os.remove, []

    def remove(path):
        # Refused a few times in a row, as while a reader keeps the file open.
        if path == service.hold_path(key) and len(refused) < 3:
            refused.append(path)
            raise PermissionError(13, "in use")
        real_remove(path)

    monkeypatch.setattr(service.os, "remove", remove)
    started = time.monotonic()
    assert service.release(key) is True
    assert len(refused) == 3 and not service.is_held(key)
    # Asked again within moments, not once a second.
    assert time.monotonic() - started < 0.9


def test_release_gives_up_once_a_second_of_refusals_is_over(held_env, monkeypatch):
    # Tried for the whole second, a refusal just as it ends included, and then the
    # refusal is raised rather than tried for good.
    key = _hold_file(held_env)
    clock, tried = _Clock(monkeypatch), []
    real_remove = os.remove

    def remove(path):
        if path != service.hold_path(key):
            return real_remove(path)
        tried.append(clock.now)
        raise PermissionError(13, "in use")

    monkeypatch.setattr(service.os, "remove", remove)
    with pytest.raises(PermissionError, match="in use"):
        service.release(key)
    assert tried[0] == 1000.0 and 1001.0 in tried
    assert 1001.0 < tried[-1] < 1001.1
    assert service.is_held(key)


def test_hold_and_start_at_once_end_in_one_of_the_two_states(held_env, tmp_path):
    # Two processes, one holding and one starting the store, again and again: it
    # ends either held with no service or running and not held, never held with a
    # service running or stopped without a hold.
    alive = tmp_path / "stand-ins-alive"
    alive.touch()
    env = held_env | {"STAND_IN_ALIVE_WHILE": str(alive)}
    driver = (
        "import json, os, sys\n"
        "from cpersona import service\n"
        "code = os.environ['DRIVE_STAND_IN']\n"
        "service._service_argv = lambda: [sys.executable, '-c', code]\n"
        "env = json.loads(os.environ['DRIVE_ENV'])\n"
        "for _ in range(int(sys.argv[2])):\n"
        "    if sys.argv[1] == 'start':\n"
        "        service.ensure(env, any_settings=True, release=True)\n"
        "    else:\n"
        "        service.hold(service.store_path(env))\n"
    )
    run_env = env | {"DRIVE_STAND_IN": _HOLDING_STAND_IN, "DRIVE_ENV": json.dumps(env)}
    key = _key(env)
    try:
        for _ in range(2):
            drivers = [
                subprocess.Popen([sys.executable, "-c", driver, op, "6"], env=run_env, stderr=subprocess.PIPE, text=True)
                for op in ("start", "hold")
            ]
            for proc in drivers:
                _, err = proc.communicate(timeout=120)
                assert proc.returncode == 0, err[-2000:]
            with service._locked(key):
                assert service.is_held(key) != service._liveness_held(key)
    finally:
        service.hold(service.store_path(env))
        alive.unlink()


# --- what lists them ----------------------------------------------------------------


def test_the_list_shows_held_stores_with_or_without_a_record(held_env, stand_in, tmp_path):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    running = service.ensure(held_env)
    other = held_env | {"CPERSONA_DB_PATH": str(tmp_path / "b.db")}
    held_alone = _hold_file(other)
    unreadable = _hold_file(held_env | {"CPERSONA_DB_PATH": str(tmp_path / "c.db")}, "")
    rows = {row["key"]: row for row in service.known_services()}
    assert rows[running.key]["running"] is True and rows[running.key]["held"] is False
    assert not {"token", "salt", "settings"} & set(rows[running.key])
    assert rows[held_alone] == {
        "key": held_alone,
        "store": service.store_path(other),
        "held_at": 1.0,
        "running": False,
        "held": True,
    }
    assert rows[unreadable]["store"] is None and rows[unreadable]["held"] is True
    # A hold naming a store whose key is not its own names no store.
    astray = _key(held_env | {"CPERSONA_DB_PATH": str(tmp_path / "d.db")})
    resident.write_record(service.hold_path(astray), {"key": astray, "store": str(tmp_path / "b.db"), "held_at": 1.0})
    assert service.store_of(astray) is None
    assert [row["store"] for row in service.known_services() if row["key"] == astray] == [None]
    # A store held while another process's service runs for it: one row, both.
    _hold_file(held_env)
    rows = [row for row in service.known_services() if row["key"] == running.key]
    assert len(rows) == 1 and rows[0]["running"] is True and rows[0]["held"] is True


@pytest.mark.parametrize("beside", ["smaller", "larger"])
def test_a_hold_that_names_another_store_names_none(held_env, tmp_path, beside):
    # Whichever way the two stores' keys sort: `start` would act on the other store.
    wanted, other = _with_a_neighbour(held_env, tmp_path, beside)
    key = _key(wanted)
    resident.write_record(service.hold_path(key), {"key": key, "store": service.store_path(other), "held_at": 1.0})
    assert service.store_of(key) is None
    assert [(row["key"], row["store"]) for row in service.known_services()] == [(key, None)]


def test_the_permissions_check_covers_the_holds(held_env, monkeypatch):
    key = _hold_file(held_env)
    monkeypatch.setattr(config, "DB_PATH", held_env["CPERSONA_DB_PATH"])
    owned = {p.path: p.kind for p in checks.owned_paths()}
    assert owned[service.hold_path(key)] == "file"


# --- what is told the client --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_relay_passes_the_hold_on_as_it_is_and_waits_again_after_it(monkeypatch):
    held = service.ServiceHeld("CPersona is stopped for /s.db: the user stopped it.")
    attempts = [held, service.ServiceError("busy"), _found(started=True)]
    asked = []

    def ensure(**kwargs):
        asked.append(kwargs["patient"])
        found = attempts.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(service, "ensure", ensure)
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=service._recoverer("c1"))
    client_, out = _Client(fail_first=3), asyncio.Queue()
    await proxy_stdio._forward(client_, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    # Not "stopped and could not be started again": the user stopped it. Nothing was sent.
    assert out.get_nowait().message == str(held)
    assert len(client_.urls) == 1
    # Nothing was waited for, so the next failure still waits for the service.
    await proxy_stdio._forward(client_, b'{"jsonrpc":"2.0","id":2,"method":"x"}', {}, out, None, target)
    assert out.get_nowait().message.startswith("The local CPersona service stopped and could not be started again")
    assert asked == [True, True]


@pytest.mark.asyncio
async def test_a_relay_that_starts_while_the_store_is_held_answers_each_request_with_why(held_env, no_spawn, monkeypatch):
    _hold_file(held_env)
    _as_this_process(monkeypatch, held_env)
    target = proxy_stdio.Target(url="", token="", recover=service._recoverer("c1"))
    client_, out = _Client(fail_first=0), asyncio.Queue()
    await proxy_stdio._forward(client_, b'{"jsonrpc":"2.0","id":1,"method":"initialize"}', {}, out, None, target)
    assert out.get_nowait().message.startswith("CPersona is stopped for")
    assert client_.urls == [] and no_spawn == []


def test_the_dashboard_and_the_importer_are_refused_a_held_store(held_env, no_spawn):
    db = held_env["CPERSONA_DB_PATH"]
    _note(held_env)
    _hold_file(held_env)
    with pytest.raises(service.ServiceHeld):
        client.reader_for(db, held_env).connect()
    with pytest.raises(write.WriteError, match="CPersona is stopped for"):
        write.ServiceStore(db, "agent.a", held_env)._ask("GET", "instance")
    assert no_spawn == []


# --- the command --------------------------------------------------------------------


def test_the_command_takes_a_store_or_a_key_and_refuses_what_it_cannot_hold(held_env, capsys, tmp_path):
    store = service.store_path(held_env)
    open(store, "w").close()
    key = _key(held_env)
    assert _command("stop", "--hold", capsys=capsys)[0] == 2
    assert _command("hold", store, "extra", capsys=capsys)[0] == 2
    assert _command("pause", capsys=capsys)[0] == 2
    code, _, err = _command("hold", ":memory:", capsys=capsys)
    assert code == 2 and "private to one client" in err
    code, _, err = _command("hold", str(tmp_path / "mistyped.db"), capsys=capsys)
    assert code == 1 and "No CPersona store at" in err
    assert [row for row in service.known_services() if row["held"]] == []
    code, _, err = _command("hold", "0123456789abcdef", capsys=capsys)
    assert code == 1 and "No store is known with key" in err
    # By its path, then by the key the list shows.
    code, out, _ = _command("hold", store, capsys=capsys)
    assert code == 0 and out.startswith("No CPersona service was running for") and service.is_held(key)
    code, out, _ = _command("start", key, capsys=capsys)
    assert code == 1 and not service.is_held(key)  # nothing noted, so not started


@pytest.mark.parametrize("command", ["hold", "start"])
def test_a_service_directory_that_cannot_be_used_is_reported_not_raised(held_env, no_spawn, tmp_path, monkeypatch, capsys, command):
    store = service.store_path(held_env)
    open(store, "w").close()
    # A file stands where the directory would be made, which no user can write in.
    (tmp_path / "file").touch()
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "file" / "svc"))
    code, out, err = _command(command, store, capsys=capsys)
    assert (code, out) == (1, "")
    assert err.startswith(f"cpersona service {command} could not use the service directory {service.service_dir()}: ")
    assert no_spawn == []


@pytest.mark.parametrize("command", ["list", "stop"])
def test_a_store_another_client_is_starting_for_too_long_is_reported_not_raised(held_env, monkeypatch, capsys, command):
    # The record of a version that cannot prove itself is asked about under its start
    # lock, which another client holds here for longer than the wait for it.
    key = _key(held_env)
    fileperms.makedirs_private(service.service_dir())
    service._write_info(key, {"key": key, "port": 1, "pid": os.getpid(), "token": "t"})
    with service._locked(key):
        monkeypatch.setattr(service, "START_TIMEOUT_SECS", 0.1)
        code, out, err = _command(command, capsys=capsys)
    assert (code, out) == (1, "")
    assert err.startswith(f"cpersona service {command} could not use the service directory {service.service_dir()}: ")
    assert f"{key}.lock was still locked by another process after 0.2 seconds" in err


def test_a_hold_whose_store_is_not_known_is_lifted_by_its_key(held_env, no_spawn, capsys):
    # So the user is never locked out of a store by a hold that cannot be read.
    key = _hold_file(held_env, "")
    code, _, err = _command("start", key, capsys=capsys)
    assert code == 1 and "no longer kept stopped, but it is not known here" in err
    assert not service.is_held(key) and no_spawn == []
    code, _, err = _command("start", key, capsys=capsys)
    assert code == 1 and "No store is known with key" in err


def test_a_store_that_is_not_running_is_held_by_its_key_through_the_stores_noted(held_env, tmp_path, capsys):
    # Paused: no record and no hold name it, so the key is found among the stores
    # noted, and only the one it is the key of.
    for name in ("a.db", "b.db", "c.db"):
        env = held_env | {"CPERSONA_DB_PATH": str(tmp_path / name)}
        open(service.store_path(env), "w").close()
        _note(env)
    key = _key(held_env | {"CPERSONA_DB_PATH": str(tmp_path / "b.db")})
    code, out, err = _command("hold", key, capsys=capsys)
    assert code == 0, err
    assert str(tmp_path / "b.db") in out
    assert [row["store"] for row in service.known_services() if row["held"]] == [service.store_path(held_env | {"CPERSONA_DB_PATH": str(tmp_path / "b.db")})]


@pytest.mark.parametrize("beside", ["smaller", "larger"])
def test_a_key_holds_its_own_store_and_not_one_noted_after_it(held_env, tmp_path, capsys, beside):
    # The stores noted are looked through from the latest, so the other store comes
    # first; it is passed over whichever way the two keys sort.
    wanted, other = _with_a_neighbour(held_env, tmp_path, beside)
    for env in (wanted, other):
        open(service.store_path(env), "w").close()
        _note(env)
    assert [row["path"] for row in known_stores.known()] == [service.store_path(other), service.store_path(wanted)]
    code, _, err = _command("hold", _key(wanted), capsys=capsys)
    assert code == 0, err
    assert service.is_held(_key(wanted)) and not service.is_held(_key(other))


def test_plain_stop_is_the_pause_and_leaves_a_hold_alone(held_env, stand_in, capsys):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    running = service.ensure(held_env)
    code, out, _ = _command("stop", running.key, capsys=capsys)
    assert (code, out) == (0, "Asked 1 service(s) to stop.\n")
    assert _has_ended(children[0])
    # Started again by the next use: it was not held.
    again = service.ensure(held_env)
    assert again.started
    _hold_file(held_env)
    code, out, _ = _command("stop", service.store_path(held_env), capsys=capsys)
    assert (code, out) == (0, "Asked 1 service(s) to stop.\n")
    assert service.is_held(running.key)


def test_start_with_no_name_starts_every_held_store(held_env, stand_in, capsys, tmp_path):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    code, _, err = _command("start", capsys=capsys)
    assert code == 1 and "No store is kept stopped" in err
    second = held_env | {"CPERSONA_DB_PATH": str(tmp_path / "b.db")}
    for env in (held_env, second):
        _note(env)
        _hold_file(env)
    code, _, err = _command("start", capsys=capsys)
    assert code == 0, err
    assert len(children) == 2 and not any(row["held"] for row in service.known_services())


def test_hold_with_no_name_holds_every_running_store(held_env, stand_in, capsys, tmp_path):
    use, children = stand_in
    use(_HOLDING_STAND_IN)
    code, _, err = _command("hold", capsys=capsys)
    assert code == 1 and "No running local service" in err
    running = service.ensure(held_env)
    # The record a service left behind as it was killed: its store is not running.
    stale = held_env | {"CPERSONA_DB_PATH": str(tmp_path / "b.db")}
    stale_key = _key(stale)
    service._write_info(
        stale_key,
        {"key": stale_key, "store": service.store_path(stale), "port": 1, "pid": 1, "token": "t", "proof": 1},
    )
    code, out, _ = _command("hold", capsys=capsys)
    assert code == 0 and out.startswith("Stopped the CPersona service for")
    assert _has_ended(children[0]) and service.is_held(running.key)
    assert not service.is_held(stale_key)


# --- real services ------------------------------------------------------------------


def test_a_real_service_is_held_refused_and_started_again(held_env, monkeypatch, capsys):
    env = held_env | {"CPERSONA_DASHBOARD_STORES": "true", "CPERSONA_MAX_MEMORIES": "777"}
    first = service.ensure(env)
    store = service.store_path(env)
    try:
        assert known_stores.settings_of(store)["CPERSONA_MAX_MEMORIES"] == "777"
        code, out, err = _command("hold", store, capsys=capsys)
        assert code == 0, err
        assert service._ended(first.key, service.END_WAIT_SECS)
        with pytest.raises(service.ServiceHeld):
            service.ensure(env)
        code, out, err = _command("start", first.key, capsys=capsys)
        assert code == 0, err
        joined = service.ensure(env)
        assert joined.started is False and joined.pid != first.pid
    finally:
        service.stop()
