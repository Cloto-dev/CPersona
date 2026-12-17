"""Two local files: the service record a relay reads, and the calibration sidecar.

bug-1033: the service record was used when its port passed ``isinstance(port, int)``,
which ``True`` and ``False`` pass and every integer does, and the other fields its
readers rely on were not looked at: a record holding ``true`` for its port made the
relay, ``cpersona service list`` and ``cpersona service stop`` fail with an invalid
URL instead of treating the record as unusable, and one without its key made
``cpersona service stop`` fail.

bug-1030: the calibration sidecar was written through a temp name made from the
sidecar's own name and the process id, opened without ``O_EXCL``, then renamed into
place, so a file placed at that name beforehand became the sidecar.
"""

import json
import os

import pytest

from cpersona import admin_handlers, service
from cpersona._vendored_mcp_common import fileperms

# --- bug-1033: the service record ----------------------------------------------------


@pytest.fixture
def services(tmp_path, monkeypatch):
    directory = tmp_path / "svc"
    directory.mkdir()
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(directory))
    return directory


def _record(key="k", **fields):
    record = {"key": key, "port": 1, "pid": 1, "token": "t", "salt": "s"}
    record.update(fields)
    return {name: value for name, value in record.items() if value is not _ABSENT}


_ABSENT = object()


@pytest.mark.parametrize(
    "fields",
    [
        {"port": True},
        {"port": False},
        {"port": 0},
        {"port": 65536},
        {"pid": True},
        {"pid": "1"},
        {"pid": _ABSENT},
        {"token": 1},
        {"token": _ABSENT},
        {"key": "another"},
        {"key": _ABSENT},
    ],
    ids=lambda fields: ",".join(f"{k}={'absent' if v is _ABSENT else v!r}" for k, v in fields.items()),
)
def test_bug_1033_a_record_field_its_readers_cannot_use_makes_the_record_unusable(services, fields):
    service._write_info("k", _record(**fields))
    with pytest.raises(service._UnusableRecord):
        service._load_info("k")
    assert service._read_info("k") is None


@pytest.mark.parametrize("port", [1, 65535])
def test_bug_1033_the_lowest_and_highest_ports_are_usable(services, port):
    service._write_info("k", _record(port=port))
    assert service._load_info("k")["port"] == port


def _probes(monkeypatch) -> list:
    calls = []

    def probe(port, token, connection=None, timeout=None):
        calls.append(port)
        return service.ABSENT, None

    monkeypatch.setattr(service, "_probe", probe)
    return calls


def test_bug_1033_the_relay_sends_nothing_to_a_boolean_port(services, monkeypatch):
    calls = _probes(monkeypatch)
    service._write_info("k", _record(port=True))
    # No service holds the store, so the record is treated as left behind.
    assert service._running("k", "store.db", None, None, patient=False) is None
    assert calls == [], "the relay probed the port a boolean in the record names"


def test_bug_1033_listing_the_services_sends_nothing_to_a_boolean_port(services, monkeypatch):
    calls = _probes(monkeypatch)
    service._write_info("k", _record(port=True))
    rows = service.known_services()
    assert calls == [], "the service list probed the port a boolean in the record names"
    assert rows == []


# The two tests below leave _probe as it is, so the record's port reaches the real
# HTTP client the way it did before the fix.


def test_bug_1033_a_boolean_port_does_not_make_the_relay_fail(services, monkeypatch):
    environ = {"CPERSONA_DB_PATH": str(services.parent / "store.db")}
    key = service.service_key(service.store_path(environ))
    service._write_info(key, _record(key=key, port=True))
    started = []
    monkeypatch.setattr(service, "_start", lambda *args, **kwargs: started.append(args[0]) or "started")
    # No service holds the store, so the record is treated as left behind and replaced.
    assert service._running(key, "store.db", None, None, patient=False) is None
    assert service.ensure(environ, patient=False) == "started"
    assert started == [key]


def test_bug_1033_a_boolean_port_does_not_make_the_service_list_or_stop_fail(services):
    service._write_info("k", _record(port=True))
    assert service.known_services() == []
    assert service.stop() == []


def test_bug_1033_stopping_the_services_survives_a_record_without_its_key(services, monkeypatch):
    posts = []
    monkeypatch.setattr(service, "instance", lambda *args, **kwargs: {"key": "k"})
    monkeypatch.setattr(service.httpx, "post", lambda url, **kwargs: posts.append(url))
    service._write_info("k", _record(key=_ABSENT))
    assert service.stop() == []
    assert posts == []


# --- bug-1030: the calibration sidecar ----------------------------------------------


@pytest.fixture
def sidecar(tmp_path, monkeypatch):
    directory = tmp_path / "db"
    directory.mkdir()
    path = str(directory / "cpersona.db.calibration.json")
    monkeypatch.setattr(admin_handlers, "_calibration_sidecar_path", lambda: path)
    return path


def _save(**overrides) -> bool:
    arguments = {
        "embedding_dim": 8,
        "embedding_model": "m",
        "global_threshold": 0.5,
        "agent_thresholds": {"agent.a": 0.6},
        "scoring_version": "s",
        "calibrated_at": "2026-12-09T00:00:00+00:00",
    }
    arguments.update(overrides)
    return admin_handlers._save_calibration_state(**arguments)


def test_bug_1030_a_file_placed_at_a_temp_name_does_not_become_the_sidecar(sidecar):
    # The name the sidecar was written through before: its own, the writer's
    # process id after it.
    placed = f"{sidecar}.tmp.{os.getpid()}"
    with open(placed, "w") as fh:
        fh.write("placed")
    os.chmod(placed, 0o644)
    placed_inode = os.stat(placed).st_ino
    assert _save() is True
    assert os.path.exists(placed), "a file placed beforehand was installed as the sidecar"
    with open(placed) as fh:
        assert fh.read() == "placed", "a file placed beforehand received the sidecar"
    assert os.stat(sidecar).st_ino != placed_inode
    with open(sidecar) as fh:
        assert json.load(fh)["global_threshold"] == 0.5


def test_bug_1030_the_sidecar_temp_file_is_created_exclusively(sidecar, monkeypatch):
    real_open, real_replace = os.open, os.replace
    first_open = {}
    renamed = []

    def spy_open(path, flags, *args, **kwargs):
        first_open.setdefault(os.fspath(path), flags)
        return real_open(path, flags, *args, **kwargs)

    def spy_replace(src, dst):
        renamed.append((os.fspath(src), os.fspath(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "replace", spy_replace)
    assert _save() is True
    [(temp, target)] = renamed
    assert target == sidecar
    flags = first_open[temp]
    assert flags & os.O_CREAT and flags & os.O_EXCL, "the sidecar's temp file was opened without O_EXCL"
    assert os.path.dirname(temp) == os.path.dirname(sidecar)


def test_bug_1030_a_failed_sidecar_write_leaves_no_temp_file(sidecar):
    with pytest.raises(TypeError):
        _save(agent_thresholds={"agent.a": object()})
    assert os.listdir(os.path.dirname(sidecar)) == [], "a failed sidecar write left its temp file"


def test_bug_1030_a_failed_sidecar_rename_leaves_no_temp_file(sidecar, monkeypatch):
    def refuse(src, dst):
        raise OSError("rename refused")

    monkeypatch.setattr(admin_handlers.os, "replace", refuse)
    assert _save() is False
    assert os.listdir(os.path.dirname(sidecar)) == [], "a sidecar whose rename failed left its temp file"


def test_bug_1030_the_written_sidecar_is_owner_only(sidecar):
    assert _save() is True
    if fileperms.mode_bits_are_enforced():
        assert os.stat(sidecar).st_mode & 0o077 == 0
