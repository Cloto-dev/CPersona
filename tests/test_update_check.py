"""The new-release check: what it decides, what it costs, and what it refuses.

Every test here states what the unfixed (or deliberately mutated) code does, so
that breaking the behaviour turns an assertion red rather than merely changing
a number. Four properties are load-bearing and each has a mutation recorded
against it:

- **pre-releases are never proposed.** Drop the exclusion and an operator
  running the newest final release is told to "upgrade" to an alpha.
- **a session is told once.** Drop the debounce and the notice rides every
  recall response for the life of the process — the cost with none of the news.
- **the fetch is bounded.** Drop the deadline and an index that accepts the
  connection and then says nothing keeps a startup task (and its socket) alive
  for the life of the process.
- **apply executes an argv list.** Build a shell string instead and a version
  string that arrived over the network reaches a shell.

Nothing here touches the network: the fetch path runs for real — client,
timeout plumbing, JSON decode — against an ``httpx.MockTransport`` serving
fixture bytes. A test that reached PyPI would be a test whose result depends on
what was published this morning.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import time
import tracemalloc

import httpx
import pytest

from cpersona import config
from cpersona import maintenance_handlers
from cpersona import memory_handlers as M
from cpersona import update_check

RUNNING = "2.5.10"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """Per-test isolation for a module whose state is per-process.

    The running version is pinned: the real one moves with every release, and a
    fixture index written against "whatever is installed today" would decide a
    different verdict next month for no reason anyone could see.
    """
    update_check._reset()
    monkeypatch.setattr(update_check, "__version__", RUNNING)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "corpus.sqlite3"))
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", True)
    # The operator's leave to install (CPERSONA_UPDATE_CHECK=apply): the tests
    # below are about what an allowed apply does. What it does without the leave
    # is tests/test_update_check.py, section 7b.
    monkeypatch.setattr(config, "UPDATE_APPLY_ALLOWED", True)
    monkeypatch.setattr(config, "UPDATE_CHECK_INTERVAL_SECONDS", 86400)
    yield
    update_check._reset()


# --- fixture index documents ------------------------------------------------


def _files(*versions, yanked=False):
    """The two distribution files PyPI publishes per release of this project."""
    out = []
    for version in versions:
        for name in (f"cpersona-{version}-py3-none-any.whl", f"cpersona-{version}.tar.gz"):
            out.append({"filename": name, "url": f"https://files.example/{name}", "yanked": yanked})
    return out


def _index(versions, files=None):
    return {
        "meta": {"api-version": "1.1"},
        "name": "cpersona",
        "versions": list(versions),
        "files": files or [],
    }


def _serve(payload, *, status=200, body=None, delay=0.0, calls=None):
    """A MockTransport that answers the index request, counting its calls."""

    async def handler(request):
        if calls is not None:
            calls.append(str(request.url))
        if delay:
            await asyncio.sleep(delay)
        if body is not None:
            return httpx.Response(
                status, content=body, headers={"content-type": "application/json"}
            )
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler)


def _install(monkeypatch, method):
    """Pin the install-method detection so a verdict test does not depend on
    where the suite happens to be running from."""
    # The installer is pinned to pip too: the suite's own venv may be a uv one
    # without pip, and whether it is must not decide what these tests assert.
    monkeypatch.setattr(
        update_check, "_installer_prefix", lambda: [sys.executable, "-m", "pip", "install"]
    )
    if method == "uvx":
        monkeypatch.setattr(update_check.sys, "prefix", "/home/u/.cache/uv/archive-v0/abcdef")
    elif method == "pip":
        monkeypatch.setattr(update_check.sys, "prefix", "/venv")
        monkeypatch.setattr(
            update_check, "__file__", "/venv/lib/python3.11/site-packages/cpersona/update_check.py"
        )
    elif method == "checkout":
        monkeypatch.setattr(update_check.sys, "prefix", "/venv")
        monkeypatch.setattr(update_check, "__file__", "/srv/cpersona/cpersona/update_check.py")
    else:
        raise AssertionError(method)


# ---------------------------------------------------------------------------
# 1. What the index means
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_newer_final_release_is_reported(monkeypatch):
    """A published final above the running version is the whole point.

    Without the comparison the state stays 'ok' and the operator is never told
    the release exists.
    """
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(_index(["2.5.9", RUNNING, "2.5.11"], _files("2.5.9", RUNNING, "2.5.11"))),
    )
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_NEWER
    assert verdict["kind"] == update_check.KIND_NEWER
    assert verdict["available"] == "2.5.11"
    assert verdict["running"] == RUNNING


@pytest.mark.asyncio
async def test_only_newer_prereleases_is_not_news(monkeypatch):
    """M1: with the pre-release exclusion removed, 2.6.0a1/2.5.11rc1 become the
    'available' upgrade and every operator on the newest FINAL release is told
    to install an alpha. The correct answer is state='ok' with no notice."""
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(
            _index(
                [RUNNING, "2.5.11a1", "2.5.11rc2", "2.6.0.dev4"],
                _files(RUNNING, "2.5.11a1", "2.5.11rc2"),
            )
        ),
    )
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_OK
    assert verdict["kind"] is None
    assert verdict["available"] is None
    assert update_check.notice("s1", True) is None


@pytest.mark.asyncio
async def test_running_version_yanked_carries_the_reason(monkeypatch):
    """Every file of the running version withdrawn (PEP 592) is the finding an
    installed server can otherwise never learn. Reading 'any file yanked' instead
    of 'every file' would report a half-yanked release the same way; reading the
    newest version's yank status instead of the RUNNING one would report nothing
    at all here."""
    files = _files(RUNNING, yanked=False)
    for entry in files:
        entry["yanked"] = "signing key compromised"
    files += _files("2.5.11")
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING, "2.5.11"], files)))
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_YANKED
    assert verdict["kind"] == update_check.KIND_YANKED
    assert verdict["reason"] == "signing key compromised"
    assert verdict["available"] == "2.5.11"


@pytest.mark.asyncio
async def test_yanked_as_true_has_no_reason_and_is_still_a_yank(monkeypatch):
    """`yanked: true` is the reasonless form. Treating the field as a string
    (reading `.strip()` off it) raises; treating a missing reason as 'not
    yanked' loses the finding entirely."""
    monkeypatch.setattr(
        update_check, "_transport", _serve(_index([RUNNING], _files(RUNNING, yanked=True)))
    )
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_YANKED
    assert verdict["reason"] is None


@pytest.mark.asyncio
async def test_one_yanked_file_is_not_a_yanked_release(monkeypatch):
    """The wheel is withdrawn, the sdist is not: the release is still installable
    as published, so calling it withdrawn would send an operator to replace
    something that is fine."""
    files = _files(RUNNING)
    files[0]["yanked"] = "bad wheel tag"
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], files)))
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_OK


@pytest.mark.asyncio
async def test_prerelease_running_is_told_about_its_own_final(monkeypatch):
    """A pre-release's own final IS a newer final, so the plain comparison
    already catches it; the separate kind exists so the message can say 'the
    final of what you are running' rather than implying a feature release."""
    monkeypatch.setattr(update_check, "__version__", "2.5.11a1")
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(_index(["2.5.11a1", "2.5.11"], _files("2.5.11a1", "2.5.11"))),
    )
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_NEWER
    assert verdict["kind"] == update_check.KIND_PRERELEASE_FINAL
    assert verdict["available"] == "2.5.11"


@pytest.mark.asyncio
async def test_prerelease_running_with_a_later_line_names_the_later_line(monkeypatch):
    """When something newer than its own final exists, the later release is the
    honest recommendation and the kind falls back to the plain 'newer'."""
    monkeypatch.setattr(update_check, "__version__", "2.5.11a1")
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(_index(["2.5.11a1", "2.5.11", "2.6.0"], _files("2.5.11a1", "2.5.11", "2.6.0"))),
    )
    verdict = await update_check.refresh()
    assert verdict["kind"] == update_check.KIND_NEWER
    assert verdict["available"] == "2.6.0"


@pytest.mark.asyncio
async def test_unlisted_running_version_is_never_a_yank(monkeypatch):
    """A development checkout is not on the index. 'No files, therefore all of
    its files are yanked' is vacuously true and would report every clone as a
    withdrawn release — and 'upgrade to the newest release' is wrong advice for
    a tree that is ahead of it."""
    monkeypatch.setattr(update_check, "__version__", "2.6.0.dev1+local")
    monkeypatch.setattr(
        update_check, "_transport", _serve(_index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11")))
    )
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_UNLISTED
    assert verdict["kind"] is None
    assert update_check.notice("s1", True) is None


@pytest.mark.asyncio
async def test_post_release_counts_as_final(monkeypatch):
    """PEP 440 puts a post-release above the release it post-dates, and it is not
    a pre-release. Excluding it with the alphas would hide a real upgrade."""
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(_index([RUNNING, "2.5.10.post1"], _files(RUNNING, "2.5.10.post1"))),
    )
    verdict = await update_check.refresh()
    assert verdict["available"] == "2.5.10.post1"


# ---------------------------------------------------------------------------
# 2. Failure is silence, and it is bounded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_body_is_unknown_not_an_exception(monkeypatch):
    """A body that is not JSON must not escape: the caller is a background task,
    and an exception there is swallowed for the life of the session."""
    monkeypatch.setattr(update_check, "_transport", _serve(None, body=b"<html>not json</html>"))
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_UNKNOWN
    assert update_check.current()["state"] == update_check.STATE_UNKNOWN


@pytest.mark.asyncio
async def test_http_503_is_unknown(monkeypatch):
    """Without raise_for_status the 503's body is parsed as an index, and an
    error document with no 'versions' key reads as 'this version is unlisted' —
    a positive finding invented out of an outage."""
    monkeypatch.setattr(update_check, "_transport", _serve(_index([]), status=503))
    verdict = await update_check.refresh()
    assert verdict["state"] == update_check.STATE_UNKNOWN


@pytest.mark.asyncio
async def test_a_version_list_that_is_not_a_list_is_unknown_or_unlisted(monkeypatch):
    """A schema change must degrade, not raise."""
    monkeypatch.setattr(update_check, "_transport", _serve({"versions": "2.5.11", "files": {}}))
    verdict = await update_check.refresh()
    assert verdict["state"] in (update_check.STATE_UNKNOWN, update_check.STATE_UNLISTED)


@pytest.mark.asyncio
async def test_the_fetch_is_bounded_by_its_deadline(monkeypatch):
    """M3: with the deadline removed (or raised), this test hangs until the
    per-test timeout kills it — which is exactly what a hung index would do to a
    startup task holding a socket open for the life of the process.

    The sleeping transport is not interrupted by httpx's own timeout (a mock
    transport does not implement it), which is the point: the guarantee has to
    be the outer wall-clock bound, not one library's model of the phases it
    knows about.
    """
    monkeypatch.setattr(update_check, "TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING]), delay=5.0))
    started = time.monotonic()
    verdict = await update_check.refresh()
    elapsed = time.monotonic() - started
    assert verdict["state"] == update_check.STATE_UNKNOWN
    assert elapsed < 1.0, f"the fetch ran {elapsed:.2f}s against a 0.05s budget"


# ---------------------------------------------------------------------------
# 3. The cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_fresh_cache_is_served_without_a_fetch(monkeypatch):
    """The second process start inside the window costs no request. Without the
    freshness check every restart — and a crash loop is many — hits the index."""
    calls: list[str] = []
    payload = _index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11"))
    monkeypatch.setattr(update_check, "_transport", _serve(payload, calls=calls))
    await update_check.run_startup_check()
    assert len(calls) == 1
    update_check._reset()
    monkeypatch.setattr(update_check, "__version__", RUNNING)
    monkeypatch.setattr(update_check, "_transport", _serve(payload, calls=calls))
    verdict = await update_check.run_startup_check()
    assert len(calls) == 1, "the second start re-fetched despite a fresh cache"
    assert verdict["available"] == "2.5.11"


@pytest.mark.asyncio
async def test_an_expired_cache_is_refetched(monkeypatch):
    """The window is what makes the answer eventually true; without expiry the
    first verdict is the only verdict this installation will ever have."""
    calls: list[str] = []
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], _files(RUNNING)), calls=calls))
    await update_check.run_startup_check()
    update_check._reset()
    monkeypatch.setattr(update_check, "__version__", RUNNING)
    monkeypatch.setattr(config, "UPDATE_CHECK_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(_index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11")), calls=calls),
    )
    verdict = await update_check.run_startup_check()
    assert len(calls) == 2
    assert verdict["available"] == "2.5.11"


@pytest.mark.asyncio
async def test_a_cache_from_another_version_is_ignored(monkeypatch):
    """It answers 'is 2.5.9 current', and after an upgrade that is not the
    question. Reusing it reports the upgrade the operator has already applied."""
    calls: list[str] = []
    payload = _index(["2.5.9", RUNNING], _files("2.5.9", RUNNING))
    monkeypatch.setattr(update_check, "__version__", "2.5.9")
    monkeypatch.setattr(update_check, "_transport", _serve(payload, calls=calls))
    await update_check.run_startup_check()
    assert len(calls) == 1
    update_check._reset()
    monkeypatch.setattr(update_check, "__version__", RUNNING)
    monkeypatch.setattr(update_check, "_transport", _serve(payload, calls=calls))
    verdict = await update_check.run_startup_check()
    assert len(calls) == 2, "the cache written by 2.5.9 was reused by 2.5.10"
    assert verdict["state"] == update_check.STATE_OK


@pytest.mark.asyncio
async def test_a_corrupt_cache_is_a_miss_not_a_crash(monkeypatch):
    """A truncated write (a container killed mid-flush) must cost one request,
    not a startup."""
    calls: list[str] = []
    with open(update_check.cache_path(), "w", encoding="utf-8") as handle:
        handle.write('{"fetched_at": "2026-')
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], _files(RUNNING)), calls=calls))
    verdict = await update_check.run_startup_check()
    assert len(calls) == 1
    assert verdict["state"] == update_check.STATE_OK


@pytest.mark.asyncio
async def test_the_cache_lands_beside_the_database(monkeypatch):
    """The sidecar convention: the database's directory is the one directory a
    deployment has already granted this process."""
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], _files(RUNNING))))
    await update_check.run_startup_check()
    with open(update_check.cache_path(), encoding="utf-8") as handle:
        payload = json.load(handle)
    assert update_check.cache_path().endswith("update-check.json")
    assert payload["running"] == RUNNING and payload["verdict"]["state"] == update_check.STATE_OK


# ---------------------------------------------------------------------------
# 4. The switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_means_no_fetch_no_cache_no_notice(monkeypatch):
    """CPERSONA_UPDATE_CHECK=false is total. A partial off — no notice but still
    a request — would be the opposite of what an air-gapped operator set it for."""
    calls: list[str] = []
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", False)
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(_index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11")), calls=calls),
    )
    verdict = await update_check.run_startup_check()
    assert verdict["state"] == update_check.STATE_DISABLED
    assert calls == []
    assert update_check.notice("s1", True) is None
    assert update_check.health_issues() == []
    assert update_check.current()["enabled"] is False


@pytest.mark.asyncio
async def test_disabled_suppresses_an_already_known_verdict(monkeypatch):
    """Turning it off mid-process silences the surfaces, not just the fetch."""
    monkeypatch.setattr(
        update_check, "_transport", _serve(_index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11")))
    )
    await update_check.run_startup_check()
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", False)
    assert update_check.notice("s1", True) is None
    assert update_check.health_issues() == []


# ---------------------------------------------------------------------------
# 5. Telling the caller, once
# ---------------------------------------------------------------------------


async def _seed_newer(monkeypatch):
    monkeypatch.setattr(
        update_check, "_transport", _serve(_index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11")))
    )
    await update_check.run_startup_check()


@pytest.mark.asyncio
async def test_a_declared_session_is_told_once(monkeypatch):
    """M2: with the debounce removed the notice rides every recall response for
    the life of the process — a release that exists will still exist tomorrow,
    so the second telling is pure cost."""
    await _seed_newer(monkeypatch)
    first = update_check.notice("session-a", True)
    second = update_check.notice("session-a", True)
    assert first is not None and first["kind"] == update_check.KIND_NEWER
    assert second is None


@pytest.mark.asyncio
async def test_a_second_session_is_told_too(monkeypatch):
    """The suppression is keyed on the session, not on the process: a session
    that never received the notice must not be silenced by another one's."""
    await _seed_newer(monkeypatch)
    assert update_check.notice("session-a", True) is not None
    assert update_check.notice("session-b", True) is not None


@pytest.mark.asyncio
async def test_a_keyless_caller_is_told_once_per_process(monkeypatch):
    """The honest substitute when there is nobody to key on."""
    await _seed_newer(monkeypatch)
    assert update_check.notice("", False) is not None
    assert update_check.notice("", False) is None
    assert update_check.notice("cpersona:transport", False) is None


def _connection_bucket(name: str) -> tuple[str, bool]:
    """The bucket a keyless caller of the local service resolves to on ``name``."""
    from cpersona import session

    token = session.CONNECTION.set(name)
    try:
        return session.resolve_session_key("")
    finally:
        session.CONNECTION.reset(token)


@pytest.mark.asyncio
async def test_each_connection_of_the_local_service_is_told_once(monkeypatch):
    """Each client of one service has a connection bucket, as each stdio process was
    its own: the first connection told must not silence the others."""
    await _seed_newer(monkeypatch)
    first, second = _connection_bucket("aaaa1111"), _connection_bucket("bbbb2222")
    assert update_check.notice(*first) is not None
    assert update_check.notice(*first) is None
    assert update_check.notice(*second) is not None
    assert update_check.notice(*second) is None
    # A keyless caller with no connection keeps its once per process.
    assert update_check.notice("", False) is not None
    assert update_check.notice("", False) is None


@pytest.mark.asyncio
async def test_the_told_set_is_bounded(monkeypatch):
    """A client that rotates keys must not grow this without limit; eviction
    only forgets that a session was told, so the worst case is one repeat.

    The size bound is half the property. Which key leaves is the other half, and
    it is the half that decides who gets the repeat: forgetting the oldest costs
    a second notice to a session that has been quiet, while forgetting the newest
    costs it to the session that just arrived, over and over as it keeps calling.
    Asserted here because the size check alone cannot tell the two apart --
    measured, with eviction reversed, by this test passing anyway (bug-422).
    """
    await _seed_newer(monkeypatch)
    overflow = 10
    for i in range(update_check.NOTICE_SESSION_CAP + overflow):
        update_check.notice(f"s{i}", True)
    assert len(update_check._told_sessions) <= update_check.NOTICE_SESSION_CAP
    for i in range(overflow):
        assert f"s{i}" not in update_check._told_sessions, "an evicted key was not the oldest"
    newest = f"s{update_check.NOTICE_SESSION_CAP + overflow - 1}"
    assert newest in update_check._told_sessions, "the newest key was the one evicted"
    # And the consequence, rather than only the container: the newest caller
    # stays suppressed, the forgotten one is told a second time.
    assert update_check.notice(newest, True) is None
    assert update_check.notice("s0", True) is not None


@pytest.mark.asyncio
async def test_a_changed_verdict_is_news_again(monkeypatch):
    """A refresh that finds something different re-arms the notice; a refresh
    that finds the same thing does not."""
    await _seed_newer(monkeypatch)
    assert update_check.notice("session-a", True) is not None
    monkeypatch.setattr(
        update_check, "_transport", _serve(_index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11")))
    )
    await update_check.refresh()
    assert update_check.notice("session-a", True) is None, "the same verdict re-notified"
    monkeypatch.setattr(
        update_check, "_transport", _serve(_index([RUNNING, "2.6.0"], _files(RUNNING, "2.6.0")))
    )
    await update_check.refresh()
    assert update_check.notice("session-a", True) is not None


@pytest.mark.asyncio
async def test_the_notice_carries_the_command_and_the_restart(monkeypatch):
    """A notice that names no action is a complaint. The restart is the half
    that gets forgotten: this process keeps serving the old code either way."""
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    payload = update_check.notice("session-a", True)
    assert payload["install"]["method"] == "pip"
    assert payload["install"]["command"].endswith("-m pip install --upgrade cpersona==2.5.11")
    assert payload["install"]["restart_required"] is True
    assert "restarted" in payload["message"]


@pytest.mark.asyncio
async def test_the_yank_reason_never_reaches_a_command(monkeypatch):
    """The reason is text written by whoever published the release. It is
    carried as data and truncated; the command is built from constants and a
    version string that had to match the safe pattern first."""
    _install(monkeypatch, "pip")
    files = _files(RUNNING)
    for entry in files:
        entry["yanked"] = "x; rm -rf / #" + "y" * 500
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], files)))
    await update_check.refresh()
    payload = update_check.notice("session-a", True)
    assert payload["kind"] == update_check.KIND_YANKED
    assert len(payload["reason"]) <= update_check.YANK_REASON_MAX_CHARS
    assert "rm -rf" not in payload["install"]["command"]


def test_a_version_outside_the_safe_pattern_builds_no_command(monkeypatch):
    """Never build a command from an unvalidated string: an 'available' value
    that is not shaped like a version yields no version in the command rather
    than one with something else in it."""
    _install(monkeypatch, "pip")
    install = update_check.detect_install("2.5.11; rm -rf /")
    assert "rm -rf" not in install["command"]
    assert install["command"].endswith("pip install --upgrade cpersona")


# ---------------------------------------------------------------------------
# 6. Install detection
# ---------------------------------------------------------------------------


def test_uvx_is_detected_before_site_packages(monkeypatch):
    """A uvx launch is ALSO inside a site-packages directory, so asking 'am I in
    site-packages' first classifies every uvx process as pip and hands its
    operator a `pip install --upgrade` that succeeds, changes a cached
    environment, and is discarded on the next launch."""
    monkeypatch.setattr(update_check.sys, "prefix", "/home/u/.cache/uv/archive-v0/deadbeef")
    monkeypatch.setattr(
        update_check,
        "__file__",
        "/home/u/.cache/uv/archive-v0/deadbeef/lib/python3.11/site-packages/cpersona/update_check.py",
    )
    install = update_check.detect_install("2.5.11")
    assert install["method"] == "uvx"
    assert install["command"] == "uvx cpersona@2.5.11"
    assert "--refresh" in install["note"] and "cpersona@latest" in install["note"]
    assert install["argv_steps"] == []


def test_a_site_packages_install_is_pip(monkeypatch):
    _install(monkeypatch, "pip")
    install = update_check.detect_install("2.5.11")
    assert install["method"] == "pip"
    assert install["argv_steps"] == [
        [sys.executable, "-m", "pip", "install", "--upgrade", "cpersona==2.5.11"]
    ]


def test_a_checkout_updates_the_working_tree_first(monkeypatch):
    """pip alone would not move a tree that is served from where it sits; and
    the command is spelled with the directory in both halves so it means the
    same thing wherever it is pasted."""
    _install(monkeypatch, "checkout")
    install = update_check.detect_install("2.5.11")
    assert install["method"] == "checkout"
    assert install["argv_steps"] == [
        ["git", "-C", "/srv/cpersona", "pull"],
        [sys.executable, "-m", "pip", "install", "/srv/cpersona"],
    ]
    assert install["command"].startswith("git -C /srv/cpersona pull && ")


def test_a_venv_without_pip_installs_through_uv(monkeypatch):
    """uv-created environments ship without pip. Spelling the command as
    `python -m pip` there fails with "No module named pip" — the command the
    tool shows would be one the operator cannot run. With pip absent and `uv`
    on PATH the install goes through `uv pip install --python <this python>`,
    which targets the same environment."""
    monkeypatch.setattr(update_check.sys, "prefix", "/venv")
    monkeypatch.setattr(
        update_check, "__file__", "/venv/lib/python3.11/site-packages/cpersona/update_check.py"
    )
    monkeypatch.setattr(update_check.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(update_check, "_find_executable", lambda name: "/usr/local/bin/uv")
    install = update_check.detect_install("2.5.11")
    assert install["method"] == "pip"
    assert install["argv_steps"] == [
        ["/usr/local/bin/uv", "pip", "install", "--python", sys.executable, "--upgrade", "cpersona==2.5.11"]
    ]
    assert install["command"].startswith("/usr/local/bin/uv pip install --python ")


def test_pip_is_preferred_when_it_is_importable(monkeypatch):
    """With pip importable the plain form is used even if uv is also installed:
    the environment's own installer is the one that knows its layout."""
    monkeypatch.setattr(update_check.sys, "prefix", "/venv")
    monkeypatch.setattr(
        update_check, "__file__", "/venv/lib/python3.11/site-packages/cpersona/update_check.py"
    )
    monkeypatch.setattr(update_check.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(update_check, "_find_executable", lambda name: "/usr/local/bin/uv")
    install = update_check.detect_install("2.5.11")
    # -P: bug-970.
    assert install["argv_steps"][0][:5] == [sys.executable, "-P", "-m", "pip", "install"]


def test_an_unlocatable_install_is_unknown(monkeypatch):
    """An install we cannot name is one we cannot safely replace."""
    monkeypatch.setattr(update_check.sys, "prefix", "/venv")
    monkeypatch.setattr(update_check, "__file__", "")
    install = update_check.detect_install("2.5.11")
    assert install["method"] == "unknown"
    assert install["command"] == "" and install["argv_steps"] == []
    assert "reinstall" in install["note"]


# ---------------------------------------------------------------------------
# 7. apply
# ---------------------------------------------------------------------------


class _FakeStdout:
    """The one method `_run_step` uses, with the semantics it relies on.

    `read(n)` returns at most n bytes and an empty bytes object at end of file;
    the reader is written against that and against nothing else, so the double
    stays honest by offering only it.
    """

    def __init__(self, data: bytes):
        self._data = data

    async def read(self, size: int) -> bytes:
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk


class _FakeProcess:
    def __init__(self, code, output):
        self.returncode = code
        self.stdout = _FakeStdout(output)

    async def wait(self):
        return self.returncode


_GIT = "/usr/bin/git"


def _spy_exec(
    monkeypatch,
    code=0,
    output=b"Successfully installed cpersona-2.5.11\n",
    branch_code=0,
):
    """Record every spawn; answer the branch probe separately from the steps.

    ``git symbolic-ref`` is not one of the update steps — it is the question
    ``apply`` asks before running them — so a single ``code`` for both would
    make "the pull failed" and "the tree is detached" the same fixture, and no
    test could tell the two refusals apart. ``branch_code`` defaults to 0 (on a
    branch), which is the state every pre-existing test was written in.

    git is found as :data:`_GIT` (bug-1028: a step runs the path PATH gives a
    bare name), so the argv recorded is the one the OS is handed.
    """
    seen: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(update_check, "_find_executable", {"git": _GIT}.get)

    async def fake_exec(*argv, **kwargs):
        seen.append((argv, kwargs))
        if "symbolic-ref" in argv:
            return _FakeProcess(branch_code, b"refs/heads/main\n" if branch_code == 0 else b"")
        return _FakeProcess(code, output)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return seen


_PROBE = (_GIT, "-C", "/srv/cpersona", "symbolic-ref", "-q", "HEAD")


@pytest.mark.asyncio
async def test_apply_runs_an_argv_list_never_a_shell(monkeypatch):
    """M4: building a shell string instead puts a version that arrived over the
    network in front of a shell. create_subprocess_exec takes the argv as
    separate positional arguments and there is no shell to quote for."""
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    seen = _spy_exec(monkeypatch)
    result = await update_check.apply()
    assert result["applied"] is True and result["exit_code"] == 0
    assert result["restart_required"] is True
    assert [argv for argv, _ in seen] == [
        (sys.executable, "-m", "pip", "install", "--upgrade", "cpersona==2.5.11")
    ]
    for _, kwargs in seen:
        # stdin is closed off on purpose: under stdio it is the client's stream.
        # The environment and the session keep a step from prompting (bug-792).
        # The directory is a fixed one, never the server's own (bug-970).
        assert set(kwargs) == {"stdin", "stdout", "stderr", "env", "cwd", "start_new_session"}, kwargs
        assert kwargs["cwd"] == update_check._step_dir()
        assert kwargs["env"]["PYTHONSAFEPATH"] == "1"
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        assert (kwargs["env"]["GIT_TERMINAL_PROMPT"], kwargs["env"]["PIP_NO_INPUT"]) == ("0", "1")
    assert any("Successfully installed" in line for line in result["output_tail"])


@pytest.mark.asyncio
async def test_apply_on_a_checkout_pulls_then_installs(monkeypatch):
    _install(monkeypatch, "checkout")
    await _seed_newer(monkeypatch)
    seen = _spy_exec(monkeypatch)
    result = await update_check.apply()
    assert result["applied"] is True
    assert [argv for argv, _ in seen] == [
        _PROBE,
        (_GIT, "-C", "/srv/cpersona", "pull"),
        (sys.executable, "-m", "pip", "install", "/srv/cpersona"),
    ]


@pytest.mark.asyncio
async def test_apply_stops_at_the_first_failing_step(monkeypatch):
    """Installing from a tree whose pull failed would install the old code and
    report success."""
    _install(monkeypatch, "checkout")
    await _seed_newer(monkeypatch)
    seen = _spy_exec(monkeypatch, code=1, output=b"fatal: could not read from remote\n")
    result = await update_check.apply()
    assert result["applied"] is False and result["exit_code"] == 1
    assert [argv for argv, _ in seen] == [
        _PROBE,
        (_GIT, "-C", "/srv/cpersona", "pull"),
    ], "the install ran after the pull failed"


@pytest.mark.asyncio
async def test_apply_refuses_a_checkout_that_is_not_on_a_branch(monkeypatch):
    """Production runs its clone at a detached tag. `git pull` there stops with
    "You are not currently on a branch" — true, and useless: it names the state
    but not the way out. Refuse before spawning it, and name the way out."""
    _install(monkeypatch, "checkout")
    await _seed_newer(monkeypatch)
    seen = _spy_exec(monkeypatch, branch_code=1)
    result = await update_check.apply()
    assert result["applied"] is False
    assert [argv for argv, _ in seen] == [_PROBE], "apply ran a step on a detached checkout"
    assert "detached HEAD" in result["reason"]
    assert "git -C /srv/cpersona fetch --tags" in result["reason"]
    assert "git -C /srv/cpersona checkout v2.5.11" in result["reason"]
    assert f"{sys.executable} -m pip install /srv/cpersona" in result["reason"]
    # The refusal is a state, not a capability: the method still advertises the
    # command it would have run, so `check_update` keeps saying the same thing.
    assert result["install"]["method"] == "checkout"
    assert result["install"]["command"].startswith("git -C /srv/cpersona pull && ")


@pytest.mark.asyncio
async def test_a_branch_probe_that_cannot_answer_does_not_refuse(monkeypatch):
    """128 is "not a repository", not "detached". Turning a probe we could not
    run into a refusal would replace an honest failure from the step itself
    with a verdict we never established."""
    _install(monkeypatch, "checkout")
    await _seed_newer(monkeypatch)
    seen = _spy_exec(monkeypatch, branch_code=128)
    result = await update_check.apply()
    assert result["applied"] is True
    assert [argv for argv, _ in seen][1:] == [
        (_GIT, "-C", "/srv/cpersona", "pull"),
        (sys.executable, "-m", "pip", "install", "/srv/cpersona"),
    ]


@pytest.mark.asyncio
async def test_the_branch_probe_never_runs_off_the_checkout_path(monkeypatch):
    """A pip install has no working tree to be detached from. Asking anyway
    would spend a subprocess on a question with no bearing on the answer."""
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    seen = _spy_exec(monkeypatch)
    result = await update_check.apply()
    assert result["applied"] is True
    assert not any("symbolic-ref" in argv for argv, _ in seen)


@pytest.mark.asyncio
async def test_apply_never_spawns_under_uvx(monkeypatch):
    """The environment is a cache entry keyed by the launch arguments: a
    successful install here is discarded on the next launch, and the operator is
    left believing they upgraded."""
    _install(monkeypatch, "uvx")
    await _seed_newer(monkeypatch)

    async def never(*argv, **kwargs):
        raise AssertionError(f"apply spawned a process under uvx: {argv}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    result = await update_check.apply()
    assert result["applied"] is False
    assert "uvx" in result["reason"]
    assert "uvx cpersona@latest" in result["install"]["note"]


@pytest.mark.asyncio
async def test_apply_refuses_when_there_is_nothing_newer(monkeypatch):
    """Installing 'the latest' from a verdict that named nothing is a different
    operation than the one the caller asked for."""
    _install(monkeypatch, "pip")
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], _files(RUNNING))))
    await update_check.run_startup_check()

    async def never(*argv, **kwargs):
        raise AssertionError(f"apply spawned a process with nothing to install: {argv}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    result = await update_check.apply()
    assert result["applied"] is False and "nothing newer" in result["reason"]


@pytest.mark.asyncio
async def test_a_step_that_cannot_start_is_reported_not_raised(monkeypatch):
    """No git on PATH is an answer to 'what happened', not a stack trace in a
    field that promises a command's output."""
    _install(monkeypatch, "checkout")
    await _seed_newer(monkeypatch)

    async def missing(*argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)
    result = await update_check.apply()
    assert result["applied"] is False and result["exit_code"] == 127
    assert any("could not run 'git'" in line for line in result["output_tail"])


# ---------------------------------------------------------------------------
# 8. The surfaces: recall, check_health, check_update
# ---------------------------------------------------------------------------


class _EmptyDB:
    """An empty corpus: every retriever finds nothing, every aggregate is empty.

    The two aggregates answer with a row rather than with no rows at all —
    ``SELECT COUNT(*)`` and ``SELECT MIN(...)`` always return one, and a double
    that returns none sends the scope-statistics reader into an IndexError
    instead of the branch under test.
    """

    async def execute_fetchall(self, sql, params=()):
        statement = " ".join(sql.split())
        if statement.startswith("SELECT COUNT("):
            return [(0,)]
        if statement.startswith("SELECT MIN("):
            return [(None, None)]
        return []

    async def execute(self, sql, params=()):
        return None

    async def commit(self):
        return None


def _patch_recall_seams(monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_cm(**_kwargs):
        yield _EmptyDB()

    monkeypatch.setattr(M, "connection", fake_cm)
    monkeypatch.setattr(M, "transaction", fake_cm)


@pytest.mark.asyncio
async def test_recall_carries_no_update_key_when_there_is_nothing_to_say(monkeypatch):
    """The response-shape pin. A key present-and-empty on every recall changes
    the payload of the whole surface — and every recorded behaviour golden — to
    say nothing. `unknown` is the state every process is in until the startup
    task lands, which is also the state the golden replay runs in."""
    _patch_recall_seams(monkeypatch)
    out = await M.do_recall("agent.t", "anything", limit=3)
    assert "update" not in out
    out = await M.do_recall_with_context("agent.t", "anything", [], limit=3)
    assert "update" not in out


@pytest.mark.asyncio
async def test_recall_never_fetches_even_with_an_empty_cache(monkeypatch):
    """The hot path READS the verdict; the fetch belongs to the startup task
    alone. A recall that could fetch would pay the network's latency on the one
    call every connected agent makes."""
    _patch_recall_seams(monkeypatch)

    async def never():
        raise AssertionError("do_recall reached the package index")

    monkeypatch.setattr(update_check, "_fetch_index", never)
    out = await M.do_recall("agent.t", "anything", limit=3)
    assert "update" not in out
    assert await maintenance_handlers.do_check_update() is not None


@pytest.mark.asyncio
async def test_recall_attaches_the_notice_once_per_session(monkeypatch):
    """Two recalls in one session carry it once; a second session gets its own."""
    _patch_recall_seams(monkeypatch)
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    first = await M.do_recall("agent.t", "q", limit=3, session_key="sess-1")
    second = await M.do_recall("agent.t", "q", limit=3, session_key="sess-1")
    other = await M.do_recall("agent.t", "q", limit=3, session_key="sess-2")
    assert first["update"]["kind"] == update_check.KIND_NEWER
    assert first["update"]["available"] == "2.5.11"
    assert "update" not in second
    assert other["update"]["available"] == "2.5.11"


@pytest.mark.asyncio
async def test_recall_with_context_forwards_the_notice_without_spending_it_twice(monkeypatch):
    """It builds its own response dict, so the key has to be forwarded — and
    calling notice() again here would consume this session's one delivery on a
    response the caller already has."""
    _patch_recall_seams(monkeypatch)
    await _seed_newer(monkeypatch)
    out = await M.do_recall_with_context("agent.t", "q", [], limit=3, session_key="sess-3")
    assert out["update"]["kind"] == update_check.KIND_NEWER
    again = await M.do_recall_with_context("agent.t", "q", [], limit=3, session_key="sess-3")
    assert "update" not in again


@pytest.mark.asyncio
async def test_check_health_reports_an_available_update_as_info(monkeypatch):
    """An observation, not a database defect: `status` must not degrade because
    a release exists."""
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    result = await maintenance_handlers.do_check_health(agent_id="update-agent")
    found = [i for i in result["issues"] if i["type"] == "update_available"]
    assert len(found) == 1
    assert found[0]["severity"] == "info" and found[0]["available"] == "2.5.11"
    assert "repairable" not in found[0]
    assert result["severity_summary"]["info"] >= 1
    assert result["status"] == "healthy"


@pytest.mark.asyncio
async def test_check_health_reports_a_yanked_running_version_as_warn(monkeypatch):
    """A release its publisher retracted is a defect the operator is expected to
    act on, and `degraded` is the honest verdict while it is being served."""
    files = _files(RUNNING)
    for entry in files:
        entry["yanked"] = "broken migration"
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], files)))
    await update_check.run_startup_check()
    result = await maintenance_handlers.do_check_health(agent_id="update-agent")
    found = [i for i in result["issues"] if i["type"] == "version_yanked"]
    assert len(found) == 1 and found[0]["severity"] == "warn"
    assert found[0]["yank_reason"] == "broken migration"
    assert result["status"] == "degraded"


@pytest.mark.asyncio
async def test_check_health_says_nothing_while_the_state_is_unknown(monkeypatch):
    """Every process is in this state until the startup task lands, and most
    test runs never leave it — so a finding here would be one nobody asked for."""
    result = await maintenance_handlers.do_check_health(agent_id="update-agent")
    assert [i for i in result["issues"] if i.get("check") == "update_status"] == []
    # The same state reached the other way: a fetch that fails stores an
    # explicit `unknown` verdict (no kind, no available version). A reader that
    # only asks "is there a verdict?" would turn that stored outage into an
    # "update available" finding naming no version at all.
    monkeypatch.setattr(update_check, "_transport", _serve(_index([]), status=503))
    assert (await update_check.refresh())["state"] == update_check.STATE_UNKNOWN
    assert update_check.current()["state"] == update_check.STATE_UNKNOWN
    # Stored, not merely absent: otherwise the silence below would come from the
    # empty state again and say nothing about a stored `unknown`.
    assert update_check._verdict is not None and update_check._verdict["kind"] is None
    assert update_check.health_issues() == []
    result = await maintenance_handlers.do_check_health(agent_id="update-agent")
    assert [i for i in result["issues"] if i.get("check") == "update_status"] == []
    assert not any(
        i.get("type") in ("update_available", "version_yanked") for i in result["issues"]
    )


@pytest.mark.asyncio
async def test_the_findings_pull_stays_about_stored_state(monkeypatch):
    """The boundary, asserted rather than left to be discovered: the pull channel
    reports findings about what is STORED, and a version is not stored state. It
    is also what keeps the standard's one-detector equality test honest — that
    test compares check_health's issues with the pull's findings, and would go
    red the day this issue leaked into the pull."""
    await _seed_newer(monkeypatch)
    result = await maintenance_handlers.do_check_health(agent_id="")
    pulled = await maintenance_handlers.do_get_session_findings(per_kind_limit=1000)
    assert any(i["type"] == "update_available" for i in result["issues"])
    assert not any(f.get("type") == "update_available" for f in pulled["findings"])
    # And the name it carries is deliberately not a registry name, so a caller
    # cannot be misled into selecting it.
    rejected = await maintenance_handlers.do_check_health(checks=["update_status"])
    assert rejected["ok"] is False and "unknown check name" in rejected["error"]


@pytest.mark.asyncio
async def test_check_update_reads_the_verdict_without_refreshing(monkeypatch):
    """The default call is the cheap one: no fetch, no disk."""
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)

    async def never():
        raise AssertionError("check_update fetched without refresh=true")

    monkeypatch.setattr(update_check, "_fetch_index", never)
    out = await maintenance_handlers.do_check_update()
    assert out["state"] == update_check.STATE_NEWER and out["available"] == "2.5.11"
    assert out["refreshed"] is False and out["enabled"] is True
    assert out["install"]["method"] == "pip"
    assert "restarted" in out["message"]
    assert "argv_steps" not in out["install"]


@pytest.mark.asyncio
async def test_check_update_refresh_fetches_now(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        update_check,
        "_transport",
        _serve(_index([RUNNING, "2.5.11"], _files(RUNNING, "2.5.11")), calls=calls),
    )
    out = await maintenance_handlers.do_check_update(refresh=True)
    assert calls and out["state"] == update_check.STATE_NEWER
    assert out["refreshed"] is True and out["checked_at"]


# ---------------------------------------------------------------------------
# 7b. apply needs the operator's leave (CPERSONA_UPDATE_CHECK=apply)
# ---------------------------------------------------------------------------
#
# Whoever can call the tool can pass apply=true, and an install replaces the
# software every agent of the process shares. The description asking for the
# user's go-ahead is a request to the caller; the setting is what the operator
# decides. Everything else on the surface (the verdict, refresh, the notices,
# the command it names) is the same with or without the leave.


def _never_spawn(monkeypatch) -> list[tuple]:
    """Every attempt to start a process, kept: a step that fails to start is
    reported as a failed step, not raised, so the attempts are what to assert."""
    started: list[tuple] = []

    async def never(*argv, **kwargs):
        started.append(argv)
        raise AssertionError(f"apply started a process without the operator's leave: {argv}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    return started


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["pip", "checkout"])
async def test_apply_starts_nothing_without_the_operators_leave(monkeypatch, method):
    """Not the installer, and not the question a checkout is asked first: with a
    newer release known and an install that could be updated, nothing runs."""
    monkeypatch.setattr(config, "UPDATE_APPLY_ALLOWED", False)
    _install(monkeypatch, method)
    await _seed_newer(monkeypatch)
    started = _never_spawn(monkeypatch)
    result = await update_check.apply()
    assert started == [], f"started without the operator's leave: {started}"
    assert result["applied"] is False
    assert "CPERSONA_UPDATE_CHECK=apply" in result["reason"]
    # The command is still named, for a person to run.
    assert result["install"]["method"] == method and result["install"]["command"]
    assert "exit_code" not in result and "output_tail" not in result


@pytest.mark.asyncio
async def test_a_refusal_for_want_of_leave_does_not_take_the_single_slot(monkeypatch):
    """A refused call holds nothing: the apply allowed afterwards runs."""
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    monkeypatch.setattr(config, "UPDATE_APPLY_ALLOWED", False)
    started = _never_spawn(monkeypatch)
    assert (await update_check.apply())["applied"] is False
    assert started == [] and update_check._apply_task is None
    monkeypatch.setattr(config, "UPDATE_APPLY_ALLOWED", True)
    seen = _spy_exec(monkeypatch)
    assert (await update_check.apply())["applied"] is True
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_check_update_apply_without_leave_reports_and_installs_nothing(monkeypatch):
    """Through the tool's handler, which is also what the apply_update operation
    runs: the report is whole, and the apply result says why nothing ran."""
    monkeypatch.setattr(config, "UPDATE_APPLY_ALLOWED", False)
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    started = _never_spawn(monkeypatch)
    out = await maintenance_handlers.do_check_update(apply=True)
    assert started == [], f"started without the operator's leave: {started}"
    assert out["state"] == update_check.STATE_NEWER and out["available"] == "2.5.11"
    assert out["install"]["command"]
    assert out["apply_result"]["applied"] is False
    assert "CPERSONA_UPDATE_CHECK=apply" in out["apply_result"]["reason"]


def _update_settings_in_a_fresh_process(value: str | None) -> dict:
    """(the check is on, an apply may install, what was logged) as config reads them."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CPERSONA_UPDATE_CHECK")}
    if value is not None:
        env["CPERSONA_UPDATE_CHECK"] = value
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cpersona import config; print(config.UPDATE_CHECK_ENABLED, config.UPDATE_APPLY_ALLOWED)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        cwd=pathlib.Path(__file__).resolve().parent.parent,
    )
    enabled, allowed = out.stdout.split()
    return {"enabled": enabled == "True", "allowed": allowed == "True", "stderr": out.stderr}


@pytest.mark.parametrize("value", [None, "", "true", "1", "yes", "on"])
def test_the_default_and_every_spelling_of_on_check_without_leave_to_install(value):
    got = _update_settings_in_a_fresh_process(value)
    assert (got["enabled"], got["allowed"]) == (True, False), value


@pytest.mark.parametrize("value", ["apply", " APPLY "])
def test_apply_is_on_with_leave_to_install_and_is_not_an_unreadable_value(value):
    got = _update_settings_in_a_fresh_process(value)
    assert (got["enabled"], got["allowed"]) == (True, True), value
    assert "CPERSONA_UPDATE_CHECK" not in got["stderr"], got["stderr"]


@pytest.mark.parametrize("value", ["false", "0", "off", "aply", "applied", "install"])
def test_off_and_unreadable_values_give_no_leave_to_install(value):
    """A value near `apply` is unreadable, and unreadable is off for this
    setting: a typo must not open the outbound request, nor the installer."""
    got = _update_settings_in_a_fresh_process(value)
    assert (got["enabled"], got["allowed"]) == (False, False), value


def test_the_tool_says_where_apply_runs():
    from cpersona import server

    tool = {t.name: t for t in server.registry._tools}["check_update"]
    assert "CPERSONA_UPDATE_CHECK=apply" in tool.description
    assert "CPERSONA_UPDATE_CHECK=apply" in tool.inputSchema["properties"]["apply"]["description"]


@pytest.mark.asyncio
async def test_check_update_reports_disabled_without_pretending_to_know(monkeypatch):
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", False)
    out = await maintenance_handlers.do_check_update()
    assert out["state"] == update_check.STATE_DISABLED and out["enabled"] is False
    assert "message" not in out


@pytest.mark.asyncio
async def test_check_update_apply_is_refused_while_disabled(monkeypatch):
    """With the feature off there is no verdict to act on, so an apply would be
    installing on the strength of nothing."""
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", False)

    async def never(*argv, **kwargs):
        raise AssertionError("apply spawned a process while disabled")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    out = await maintenance_handlers.do_check_update(apply=True)
    assert out["apply_result"]["applied"] is False


@pytest.mark.asyncio
async def test_check_update_apply_reports_what_it_ran(monkeypatch):
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    seen = _spy_exec(monkeypatch)
    out = await maintenance_handlers.do_check_update(apply=True)
    assert out["apply_result"]["applied"] is True
    assert out["apply_result"]["restart_required"] is True
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_the_tool_is_registered_with_the_two_arguments(monkeypatch):
    """A handler nothing reaches is a feature nothing has."""
    from cpersona import server

    tool = {t.name: t for t in server.registry._tools}["check_update"]
    assert set(tool.inputSchema["properties"]) == {"refresh", "apply"}
    assert tool.annotations.readOnlyHint is False
    assert "CPERSONA_UPDATE_CHECK=false" in tool.description
    assert "RESTART" in tool.description.upper()


def test_the_cache_write_does_not_follow_a_link_planted_at_its_path(tmp_path, monkeypatch):
    """bug-359: the cache path is fixed and sits in the database directory.

    That directory is writable by whoever can write the database, so on a shared
    host the name is both predictable and plantable — the one write path here
    that names a durable file rather than a temp one it just minted. Measured
    before the flag went in: the link's target was truncated, rewritten with the
    verdict, and narrowed from 0644 to 0600, because the mode lands on the
    descriptor and therefore on the target.

    The refusal is swallowed by ``_write_cache`` on purpose — the in-memory
    answer is already right and the only cost is one more request next start —
    so the evidence is the untouched victim, not an exception.
    """
    dbdir = tmp_path / "dbdir"
    dbdir.mkdir()
    monkeypatch.setattr(config, "DB_PATH", str(dbdir / "corpus.sqlite3"))

    victim = tmp_path / "victim.conf"
    victim.write_text("KEEP=1\n")
    os.chmod(victim, 0o644)

    os.symlink(victim, dbdir / update_check.CACHE_FILENAME)

    verdict = update_check._verdict_dict(update_check.STATE_OK, "2.5.10", None, None, None)
    update_check._write_cache(verdict, "2026-01-01T00:00:00+00:00")

    assert victim.read_text() == "KEEP=1\n", "the verdict was written through the link"
    assert stat.S_IMODE(os.stat(victim).st_mode) == 0o644, (
        "the link's target was narrowed to the private mode"
    )


def test_the_cache_write_still_lands_at_an_unplanted_path(tmp_path, monkeypatch):
    """Control: a refusal that refused everything would satisfy the test above."""
    dbdir = tmp_path / "dbdir"
    dbdir.mkdir()
    monkeypatch.setattr(config, "DB_PATH", str(dbdir / "corpus.sqlite3"))

    verdict = update_check._verdict_dict(update_check.STATE_OK, "2.5.10", None, None, None)
    update_check._write_cache(verdict, "2026-01-01T00:00:00+00:00")

    written = dbdir / update_check.CACHE_FILENAME
    assert json.loads(written.read_text())["fetched_at"] == "2026-01-01T00:00:00+00:00"
    assert stat.S_IMODE(os.stat(written).st_mode) == 0o600


# ---------------------------------------------------------------------------
# What an unusable index costs, and what a slow one may not overwrite
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"meta": {"api-version": "1.1"}, "name": "cpersona", "versions": 3, "files": []},
        {"meta": {"api-version": "1.1"}, "name": "cpersona", "versions": [RUNNING], "files": 3},
        # Not a raise, but the same rule: a bare string iterates as characters
        # and the verdict that falls out reads as a development checkout.
        {"meta": {"api-version": "1.1"}, "name": "cpersona", "versions": RUNNING, "files": []},
    ],
)
@pytest.mark.asyncio
async def test_an_index_with_the_wrong_field_types_is_unknown_not_an_exception(monkeypatch, payload):
    """The module's rule for the fetch holds for the decision too (bug-353).

    A document whose schema changed is an unusable document whatever made it so,
    and both entry points are reached from places that cannot take an exception:
    a tool call, and a startup task nothing awaits.
    """
    monkeypatch.setattr(update_check, "_transport", _serve(payload))
    assert (await update_check.refresh())["state"] == update_check.STATE_UNKNOWN
    update_check._reset()
    monkeypatch.setattr(update_check, "_transport", _serve(payload))
    assert (await update_check.run_startup_check())["state"] == update_check.STATE_UNKNOWN


@pytest.mark.asyncio
async def test_an_oversized_index_is_refused_without_being_held(monkeypatch):
    """The deadline bounds time, which is not a bound on bytes (bug-357).

    The body here is valid: nothing but its size is wrong, so every other guard
    in the module lets it through. Measured rather than asserted structurally,
    because the property is what the call allocates and not which call it makes.
    """
    body = json.dumps(_index([RUNNING] + ["9.9.%d" % i for i in range(400_000)])).encode()
    assert len(body) > 4 * update_check.MAX_INDEX_BYTES, len(body)
    monkeypatch.setattr(update_check, "_transport", _serve(None, body=body))

    tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    payload = await update_check._fetch_index()
    peak = tracemalloc.get_traced_memory()[1] - base
    tracemalloc.stop()

    assert payload is None
    assert peak < len(body) // 2, f"held {peak} bytes of a {len(body)}-byte body"
    assert (await update_check.refresh())["state"] == update_check.STATE_UNKNOWN


@pytest.mark.asyncio
async def test_an_index_inside_the_cap_is_still_read(monkeypatch):
    """The control for the bound above: it refuses size and nothing else."""
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING, "2.5.11"])))
    assert (await update_check.refresh())["available"] == "2.5.11"


@pytest.mark.asyncio
async def test_a_slow_older_answer_does_not_overwrite_a_fresher_one(monkeypatch):
    """Two fetches in flight at once: the startup task and an explicit refresh.

    The slower of them used to win by finishing last, in memory and in the cache
    file, so the server went on reporting the older answer for up to a day
    (bug-375). Ordering is by when each fetch was issued, which is the only order
    in which "older" means anything.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}

    async def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:  # the startup fetch: issued first, answered last
            started.set()
            await release.wait()
            return httpx.Response(200, json=_index([RUNNING, "2.5.11"]))
        return httpx.Response(200, json=_index([RUNNING, "2.6.0"]))

    monkeypatch.setattr(update_check, "_transport", httpx.MockTransport(handler))
    startup = asyncio.create_task(update_check.run_startup_check())
    await asyncio.wait_for(started.wait(), timeout=2)

    assert (await update_check.refresh())["available"] == "2.6.0"
    release.set()
    await asyncio.wait_for(startup, timeout=2)

    assert update_check.current()["available"] == "2.6.0"
    cached = json.loads(open(update_check.cache_path(), encoding="utf-8").read())
    assert cached["verdict"]["available"] == "2.6.0", cached["verdict"]


@pytest.mark.asyncio
async def test_apply_holds_only_the_tail_it_returns(monkeypatch):
    """APPLY_OUTPUT_TAIL_LINES capped the answer and not the cost of it (bug-383).

    A real child process, because the property is in how its stream is read: the
    step writes tens of megabytes and apply must come back with forty lines
    without ever having held the rest.
    """
    lines, line = 300_000, "x" * 100
    script = (
        "import sys\n"
        f"line = {line!r} + chr(10)\n"
        f"sys.stdout.write(line * {lines})\n"
    )
    step = [sys.executable, "-c", script]
    emitted = (len(line) + 1) * lines

    monkeypatch.setattr(
        update_check,
        "current",
        lambda: {"state": update_check.STATE_NEWER, "running": RUNNING, "available": "2.5.11"},
    )
    monkeypatch.setattr(
        update_check,
        "detect_install",
        lambda available=None: {
            "method": update_check.METHOD_PIP,
            "command": "pip install --upgrade cpersona",
            "argv_steps": [step],
            "note": "",
            "restart_required": True,
        },
    )

    tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    result = await update_check.apply()
    peak = tracemalloc.get_traced_memory()[1] - base
    tracemalloc.stop()

    assert result["applied"] is True, result
    assert len(result["output_tail"]) <= update_check.APPLY_OUTPUT_TAIL_LINES
    assert peak < emitted // 10, f"held {peak} bytes of a {emitted}-byte stream"


@pytest.mark.asyncio
async def test_a_step_that_never_writes_a_newline_is_still_bounded(monkeypatch):
    """The other half of the ring: output with no line to split on.

    Reading by lines would either raise on a line past the reader's own limit or
    grow without one, so the unterminated case is the one the bound is for.
    """
    size = 4_000_000
    script = f"import sys\nsys.stdout.write('y' * {size})\n"
    step = [sys.executable, "-c", script]

    monkeypatch.setattr(
        update_check,
        "current",
        lambda: {"state": update_check.STATE_NEWER, "running": RUNNING, "available": "2.5.11"},
    )
    monkeypatch.setattr(
        update_check,
        "detect_install",
        lambda available=None: {
            "method": update_check.METHOD_PIP,
            "command": "pip install --upgrade cpersona",
            "argv_steps": [step],
            "note": "",
            "restart_required": True,
        },
    )

    result = await update_check.apply()
    assert result["applied"] is True, result
    held = sum(len(line) for line in result["output_tail"])
    assert held < size // 2, f"held {held} bytes of a {size}-byte unterminated line"


# ---------------------------------------------------------------------------
# The release notes of the offered release
#
# What an upgrade asks of the person (a plugin to install, a setting to check
# first) is written in that release's notes, and the running code was released
# before them. So every surface that offers a release names its notes.
# ---------------------------------------------------------------------------

NOTES_2_5_11 = "https://github.com/Cloto-dev/cpersona/releases/tag/v2.5.11"


def test_the_notes_url_is_built_only_from_a_version():
    assert update_check.release_notes_url("2.6.12a1") == (
        "https://github.com/Cloto-dev/cpersona/releases/tag/v2.6.12a1"
    )
    # The version arrived over the network: anything outside the grammar of a
    # version is not put in a URL an agent is told to open.
    for unsafe in ("2.6.12/../../evil", "2.6.12?x=1", "2.6.12 foo", "", None, 2612):
        assert update_check.release_notes_url(unsafe) is None, unsafe


@pytest.mark.asyncio
async def test_the_notice_names_the_notes_of_the_offered_release(monkeypatch):
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    payload = update_check.notice("session-a", True)
    assert payload["release_notes"] == NOTES_2_5_11
    assert f"Read the release notes of 2.5.11 first, for what changed and any step to take by hand: {NOTES_2_5_11}." in payload["message"]
    # Before the command, so the steps are read before anything is installed.
    assert payload["message"].index(NOTES_2_5_11) < payload["message"].index("Updating is never automatic")


@pytest.mark.asyncio
async def test_check_update_and_check_health_name_the_notes_too(monkeypatch):
    _install(monkeypatch, "pip")
    await _seed_newer(monkeypatch)
    out = await maintenance_handlers.do_check_update()
    assert out["release_notes"] == NOTES_2_5_11 and NOTES_2_5_11 in out["message"]
    (issue,) = update_check.health_issues()
    assert issue["type"] == "update_available"
    assert issue["release_notes"] == NOTES_2_5_11 and NOTES_2_5_11 in issue["detail"]


@pytest.mark.asyncio
async def test_a_yank_with_nothing_newer_names_no_notes(monkeypatch):
    monkeypatch.setattr(
        update_check, "_transport", _serve(_index([RUNNING], _files(RUNNING, yanked=True)))
    )
    await update_check.run_startup_check()
    payload = update_check.notice("session-a", True)
    assert payload["kind"] == update_check.KIND_YANKED and payload["available"] is None
    assert "release_notes" not in payload and "release notes" not in payload["message"]
    out = await maintenance_handlers.do_check_update()
    assert "release_notes" not in out


@pytest.mark.asyncio
async def test_nothing_to_offer_names_no_notes(monkeypatch):
    monkeypatch.setattr(update_check, "_transport", _serve(_index([RUNNING], _files(RUNNING))))
    await update_check.run_startup_check()
    out = await maintenance_handlers.do_check_update()
    assert out["state"] == update_check.STATE_OK
    assert "release_notes" not in out and "message" not in out
