"""The shared helpers of a local service (cpersona/_vendored_mcp_common/): the
record and lock helpers on the paths only Windows takes, the values the local
service gives them, and the proof question as any server reads it.

On macOS and Linux a record is never refused its replacement, and the start lock is
waited for longer than a test may take, so the retry loops below are driven with a
clock and a refusal the test controls.
"""

import asyncio
import contextlib
import errno
import os
import threading
import types

import pytest

from cpersona import checks, config, service
from cpersona._vendored_mcp_common import fileperms, resident, service_proof


class _Clock:
    """Answers each read with the next value, and fails a read past the last one,
    so a loop that should have ended cannot keep the test waiting."""

    def __init__(self, *values):
        self.values = list(values)

    def __call__(self):
        assert self.values, "the clock was read after the loop should have ended"
        return self.values.pop(0)


def _use_clock(monkeypatch, *values):
    slept = []
    monkeypatch.setattr(resident, "time", types.SimpleNamespace(monotonic=_Clock(*values), sleep=slept.append))
    return slept


def test_a_refused_start_lock_is_tried_again_until_its_deadline_and_not_after(monkeypatch, tmp_path):
    # A client waiting behind another one's first start tries again until its own
    # deadline (100 + 5 here).
    attempts, released = [], []

    def refused(fd):
        attempts.append(fd)
        return False

    monkeypatch.setattr(fileperms, "try_lock_file", refused)
    monkeypatch.setattr(fileperms, "unlock_file", released.append)
    # Read once for the deadline, then once after each refusal: 101 and the
    # deadline itself are still in time, 105.5 is past it.
    slept = _use_clock(monkeypatch, 100.0, 101.0, 105.0, 105.5)
    # An OSError, as every caller of the lock expects of one it could not have.
    refusal = "k.lock was still locked by another process after 5 seconds"
    with pytest.raises(OSError, match=refusal), resident.start_lock(str(tmp_path / "k.lock"), 5.0):
        pytest.fail("the lock was held although every attempt was refused")
    assert len(attempts) == 3 and not released
    # A pause between two attempts: long enough not to keep a processor busy, and
    # short enough that a lock let go of is taken at once.
    assert slept == [0.05, 0.05]


def test_the_start_lock_is_held_once_a_refusal_ends(monkeypatch, tmp_path):
    outcomes, released = [False, True], []

    monkeypatch.setattr(fileperms, "try_lock_file", lambda fd: outcomes.pop(0))
    monkeypatch.setattr(fileperms, "unlock_file", released.append)
    _use_clock(monkeypatch, 100.0, 101.0)
    held = False
    with resident.start_lock(str(tmp_path / "k.lock"), 5.0):
        held = True
        assert not released
    assert held and not outcomes and len(released) == 1


def test_a_start_lock_that_fails_is_not_taken_for_one_another_holds(monkeypatch, tmp_path):
    # On a file system without locks, no other process holds it and no wait helps.
    failure, attempts = OSError(errno.ENOLCK, "No locks available"), []

    def fail(fd):
        attempts.append(fd)
        raise failure

    monkeypatch.setattr(fileperms, "try_lock_file", fail)
    slept = _use_clock(monkeypatch, 100.0, 101.0, 105.5)
    with pytest.raises(OSError) as raised, resident.start_lock(str(tmp_path / "k.lock"), 5.0):
        pytest.fail("the lock was held although the only attempt failed")
    assert raised.value is failure and len(attempts) == 1 and slept == []


def test_the_wait_for_a_start_lock_that_is_never_let_go_ends(tmp_path):
    # With the lock itself, not a stand-in: a wait inside the system call has no
    # limit on macOS and Linux, whatever limit the caller gives.
    path, ended = str(tmp_path / "k.lock"), []

    def wait():
        try:
            with resident.start_lock(path, 0.2):
                ended.append("held")
        except OSError as e:
            ended.append(type(e))

    with resident.start_lock(path, 5.0):
        waiting = threading.Thread(target=wait, daemon=True)
        waiting.start()
        waiting.join(5)
        assert ended == [TimeoutError], "the wait went on past its limit while another held the lock"
    with resident.start_lock(path, 0.2):  # the one that gave up left it free
        pass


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
    path = os.path.join(service.service_dir(), "k.lock")
    with service._locked("k"):
        pass
    assert asked == [(path, service.START_TIMEOUT_SECS * 2)]
    # One that asks again with every request waits for one look's time only.
    with service._locked("k", patient=False):
        pass
    assert asked[1:] == [(path, service.PROBE_TIMEOUT_SECS)] == [(path, 2.0)]
    # Keeping a store stopped waits its full time for the locks of earlier versions too:
    # the user asked for it once, and nothing asks again.
    asked.clear()
    with service._legacy_locked("/a/store"):
        pass
    assert [t for _, t in asked] == [service.START_TIMEOUT_SECS * 2] * len(service.legacy_keys("/a/store")) != []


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


def _body(data, delay=0.0):
    reads = []

    async def read():
        reads.append(len(data))
        await asyncio.sleep(delay)
        return data

    return read, reads


@pytest.mark.asyncio
async def test_a_proof_question_is_read_as_far_as_its_nonce(monkeypatch):
    nonce = os.urandom(service_proof.NONCE_BYTES)
    read, reads = _body(nonce)
    assert await service_proof.read_nonce(str(service_proof.NONCE_BYTES), read) == nonce
    # Another declared length, or none, is refused before the body is read.
    for declared in (None, "", "31", "33", "032", "999999999"):
        read, reads = _body(nonce)
        with pytest.raises(service_proof.Refused) as refused:
            await service_proof.read_nonce(declared, read)
        assert (refused.value.status, reads) == (400, []), declared
        assert refused.value.message == f"the body is a nonce of {service_proof.NONCE_BYTES} bytes"
    # A body that is not the length it declared is refused once read.
    for body in (nonce[:-1], nonce + b"x"):
        read, reads = _body(body)
        with pytest.raises(service_proof.Refused) as refused:
            await service_proof.read_nonce(str(service_proof.NONCE_BYTES), read)
        assert refused.value.status == 400 and reads == [len(body)]


@pytest.mark.asyncio
async def test_a_proof_question_whose_nonce_is_held_back_is_given_up_on(monkeypatch):
    monkeypatch.setattr(service_proof, "BODY_WAIT_SECS", 0.05)
    read, _ = _body(os.urandom(service_proof.NONCE_BYTES), delay=5.0)
    with pytest.raises(service_proof.Refused) as refused:
        await asyncio.wait_for(service_proof.read_nonce(str(service_proof.NONCE_BYTES), read), 2.0)
    assert (refused.value.status, refused.value.message) == (408, "the nonce did not come in time")
