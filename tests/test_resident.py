"""The shared record and lock helpers (cpersona/_vendored_mcp_common/resident.py)
on the paths only Windows takes, and the values the local service gives them.

On macOS and Linux taking the start lock waits inside the system call and never
fails, and a record is never refused its replacement, so the retry loops below are
driven with a clock and a refusal the test controls.
"""

import contextlib
import os
import types

import pytest

from cpersona import checks, config, service
from cpersona._vendored_mcp_common import fileperms, resident


class _Clock:
    """Answers each read with the next value, and fails a read past the last one,
    so a loop that should have ended cannot keep the test waiting."""

    def __init__(self, *values):
        self.values = list(values)

    def __call__(self):
        assert self.values, "the clock was read after the loop should have ended"
        return self.values.pop(0)


def _use_clock(monkeypatch, *values):
    monkeypatch.setattr(resident, "time", types.SimpleNamespace(monotonic=_Clock(*values), sleep=lambda s: None))


def test_a_refused_start_lock_is_tried_again_until_its_deadline_and_not_after(monkeypatch, tmp_path):
    # Windows gives up on a lock after ten seconds; a client waiting behind a first
    # start that takes longer tries again until its own deadline (100 + 5 here).
    attempts, released = [], []

    def refused(fd):
        attempts.append(fd)
        raise OSError(36, "refused")

    monkeypatch.setattr(fileperms, "lock_file", refused)
    monkeypatch.setattr(fileperms, "unlock_file", released.append)
    # Read once for the deadline, then once after each refusal: 101 and the
    # deadline itself are still in time, 105.5 is past it.
    _use_clock(monkeypatch, 100.0, 101.0, 105.0, 105.5)
    with pytest.raises(OSError, match="refused"), resident.start_lock(str(tmp_path / "k.lock"), 5.0):
        pytest.fail("the lock was held although every attempt was refused")
    assert len(attempts) == 3 and not released


def test_the_start_lock_is_held_once_a_refusal_ends(monkeypatch, tmp_path):
    outcomes, released = [OSError(36, "refused"), None], []

    def lock(fd):
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(fileperms, "lock_file", lock)
    monkeypatch.setattr(fileperms, "unlock_file", released.append)
    _use_clock(monkeypatch, 100.0, 101.0)
    held = False
    with resident.start_lock(str(tmp_path / "k.lock"), 5.0):
        held = True
        assert not released
    assert held and not outcomes and len(released) == 1


def test_a_refused_record_is_replaced_for_one_second_by_default_and_not_longer(monkeypatch):
    attempts = []

    def refused(src, dst):
        attempts.append(dst)
        raise PermissionError(13, "in use", dst)

    monkeypatch.setattr(resident, "os", types.SimpleNamespace(replace=refused))
    # Read once for the limit (100 + the default 1 second), then once after each
    # refusal: 100.5 and the limit itself are still in time, 101.5 is past it.
    _use_clock(monkeypatch, 100.0, 100.5, 101.0, 101.5)
    with pytest.raises(PermissionError):
        resident.replace_file("record.tmp", "record.json")
    assert attempts == ["record.json"] * 3


def test_a_relay_waits_for_the_start_lock_twice_as_long_as_a_start_may_take(monkeypatch, tmp_path):
    # A client can queue behind another one's first start, which may itself take
    # the whole start timeout before the service answers.
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    asked = []

    def start_lock(path, timeout):
        asked.append((path, timeout))
        return contextlib.nullcontext()

    monkeypatch.setattr(resident, "start_lock", start_lock)
    with service._locked("k"):
        pass
    assert asked == [(os.path.join(service.service_dir(), "k.lock"), service.START_TIMEOUT_SECS * 2)]


def test_the_owned_paths_of_a_store_whose_path_sorts_after_memory_are_listed(monkeypatch, tmp_path):
    # Only the in-memory store places no files. A path that does not begin with a
    # slash -- a Windows drive letter, or a relative path -- sorts after ":memory:".
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "DB_PATH", "memories.db")
    assert "memories.db" > ":memory:"
    owned = {p.path for p in checks.owned_paths()}
    assert {"memories.db", "memories.db-wal", "memories.db-shm"} <= owned


def test_a_service_withdraws_only_the_record_holding_its_token(tmp_path):
    path = str(tmp_path / "k.json")
    resident.withdraw_record(path, "mine")  # none yet: nothing to remove
    resident.write_record(path, {"port": 4321, "pid": os.getpid(), "token": "mine"})
    resident.withdraw_record(path, "someone-else")
    assert resident.load_record(path)["token"] == "mine"
    resident.withdraw_record(path, "mine")
    assert resident.load_record(path) is None
    # A record that cannot be read is reported to the caller, which logs it.
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("not a record")
    os.chmod(path, 0o600)
    with pytest.raises(resident.UnusableRecord):
        resident.withdraw_record(path, "mine")
    assert os.path.exists(path)
