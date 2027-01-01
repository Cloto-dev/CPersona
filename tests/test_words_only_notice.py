"""A store whose user chose no embedding model is told so once (cpersona/health.py).

Searching by words is a supported way to run, so it is not reported as degraded, and one
notice serves the store: the next recall, the next process and the next command say
nothing. A model or a server that was chosen and cannot be used is still reported.
"""

import json
import os
import threading
import time

import pytest

from cpersona import config, embedding_model, embedding_service, health, known_stores


@pytest.fixture
def none_chosen(monkeypatch, tmp_path):
    """A user who configured nothing and agreed to no model."""
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(tmp_path / "stores.json"))
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "a.db"))
    monkeypatch.setattr(config, "EMBEDDING_MODE", "none")
    monkeypatch.setattr(config, "EMBEDDING_MODE_CONFIGURED", False)
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", False)
    health._reset()
    yield tmp_path
    health._reset()


def _recall(**who) -> dict | None:
    health.observe_config()
    return health.maybe_advisory(**who)


def test_it_is_said_once_for_the_store_whichever_process_or_session_asks(none_chosen):
    said = _recall(session_key="one", declared=True)
    assert said["degraded"] is False and said["severity"] == "hint"
    assert said["reason"] == health.WORDS_ONLY_REASON and said["evidence"] is None
    assert "cpersona embedding install" in said["runbook"] and "separated by spaces" in said["runbook"]
    assert "DEGRADED" not in said["runbook"] and "missed" not in said["runbook"]
    assert _recall(session_key="one", declared=True) is None
    assert _recall(session_key="another", declared=True) is None
    assert _recall() is None
    health._reset()  # the next process
    assert _recall() is None
    config.DB_PATH = str(none_chosen / "b.db")  # another store's user is another matter
    health._reset()
    assert _recall()["reason"] == health.WORDS_ONLY_REASON


def test_the_note_that_it_was_said_stays_with_the_store_and_its_settings(none_chosen):
    known_stores.remember(config.DB_PATH, {"CPERSONA_DB_PATH": config.DB_PATH})
    assert not known_stores.was_told(config.DB_PATH)
    assert _recall() is not None
    open(config.DB_PATH, "wb").close()
    assert known_stores.settings_of(config.DB_PATH) == {"CPERSONA_DB_PATH": config.DB_PATH}
    # A server that opens the store later notes it again, and keeps what was said.
    known_stores.remember(config.DB_PATH, {"CPERSONA_DB_PATH": config.DB_PATH, "CPERSONA_MAX_MEMORIES": "5"})
    assert known_stores.was_told(config.DB_PATH)
    link = none_chosen / "link.db"
    os.symlink(config.DB_PATH, link) if os.name != "nt" else os.link(config.DB_PATH, link)
    assert known_stores.was_told(str(link)), "the same file under another name"
    for other in ("0.db", "b.db"):
        known_stores.remember(str(none_chosen / other), None)
        assert not known_stores.was_told(str(none_chosen / other))


def test_where_no_list_is_kept_it_is_said_once_by_each_process(none_chosen, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_STORES", False)
    assert _recall() is not None and _recall() is None
    assert not (none_chosen / "stores.json").exists()
    health._reset()
    assert _recall() is not None


def test_a_written_none_is_told_how_to_undo_it(none_chosen, monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_MODE_CONFIGURED", True)
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", True)
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    assert not embedding_service.none_chosen()
    monkeypatch.setattr(config, "EMBEDDING_MODE", "none")
    said = _recall()
    assert said["degraded"] is False and "CPERSONA_EMBEDDING_MODE is `none`" in said["runbook"]
    assert "embedding install" not in said["runbook"]
    assert _recall() is None


def test_the_advisory_turned_off_says_nothing_and_leaves_it_to_be_said(none_chosen, monkeypatch):
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", False)
    assert _recall() is None and not known_stores.was_told(config.DB_PATH)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    assert _recall() is not None


@pytest.mark.parametrize("chosen", ["a model that is not whole", "a server's URL", "remote search", "a package missing"])
def test_what_was_chosen_and_cannot_be_used_is_still_degraded(none_chosen, monkeypatch, chosen):
    state = {"a model that is not whole": "incomplete", "a package missing": "ready"}.get(chosen, "absent")
    monkeypatch.setattr(embedding_model, "status", lambda *a, **k: {"state": state})
    if chosen == "a server's URL":
        monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", True)
    if chosen == "remote search":
        monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "".join(["re", "mote"]))  # as read, not the literal
    if chosen == "a package missing":
        monkeypatch.setattr(embedding_model, "package_missing", lambda: "the package is not installed")
    assert not embedding_service.none_chosen()
    first, second = _recall(), _recall()
    assert first["degraded"] is second["degraded"] is True
    assert "**Notify the user:**" in first["runbook"] and second["runbook"].startswith("Reminder: ")
    assert not known_stores.was_told(config.DB_PATH)


def test_an_agreement_that_cannot_be_read_is_one_all_the_same(none_chosen):
    record = embedding_model.record_path()
    os.makedirs(os.path.dirname(record))
    open(record, "w").close()
    assert embedding_model.status()["state"] == "absent" and not embedding_service.none_chosen()


def test_a_store_noted_under_its_other_spelling_keeps_its_one_row(none_chosen):
    # As on Windows, where the settings hold the path in lower case, and through a link.
    spelled, canonical = str(none_chosen / "Memory.db"), str(none_chosen / "elsewhere" / "memory.db")
    settings = {"CPERSONA_DB_PATH": canonical}
    known_stores.remember(spelled, settings)
    for other in ("other.db", "third.db"):
        known_stores.remember(str(none_chosen / other), None)
    known_stores.remember(canonical, settings, told=True)  # started with the settings noted
    known_stores.remember(canonical, None)
    rows = known_stores._read(known_stores.path())
    assert [(row["path"], row.get("settings"), row.get("told")) for row in rows] == [
        (spelled, settings, True),  # the one used last comes first
        (str(none_chosen / "third.db"), None, None),
        (str(none_chosen / "other.db"), None, None),
    ]


def test_two_rows_an_earlier_version_made_for_one_store_become_one(none_chosen):
    spelled, canonical = str(none_chosen / "Memory.db"), str(none_chosen / "memory.db")
    settings = {"CPERSONA_DB_PATH": canonical}
    rows = [{"path": p, "last_used": "2026-01-01", "settings": settings} for p in (spelled, canonical)]
    (none_chosen / "stores.json").write_text(json.dumps({"stores": rows}))
    os.chmod(none_chosen / "stores.json", 0o600)
    known_stores.remember(canonical, None)
    assert [(r["path"], r["settings"]) for r in known_stores._read(known_stores.path())] == [(spelled, settings)]


def test_a_store_that_had_a_model_meanwhile_is_told_again(none_chosen):
    assert _recall() is not None
    known_stores.remember(config.DB_PATH, None)
    assert known_stores.was_told(config.DB_PATH)
    known_stores.remember(config.DB_PATH, None, told=False)  # as a server with a model notes it
    health._reset()
    assert _recall() is not None


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps no permission bits for others")
def test_a_list_that_is_not_private_keeps_what_was_said_and_not_the_settings(none_chosen):
    known_stores.remember(config.DB_PATH, {"CPERSONA_DB_PATH": config.DB_PATH}, told=True)
    os.chmod(known_stores.path(), 0o644)
    known_stores.remember(config.DB_PATH, None)
    (row,) = known_stores._read(known_stores.path())
    assert (row["path"], row["told"]) == (config.DB_PATH, True) and "settings" not in row


def test_a_fault_is_still_reported_after_it_was_said(none_chosen, monkeypatch):
    assert _recall() is not None
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    health.observe_new_backend()
    for _ in range(health.FAULT_PROMOTE_THRESHOLD):
        health.observe_failure("refused")
    assert _recall()["severity"] == "fault"


def test_a_list_that_is_no_list_is_read_as_nobody_told(none_chosen):
    path = none_chosen / "stores.json"
    for text in ('{"stores": ["x", 1, {"path": 1, "told": true}, {"told": true}]}', "", "[]", '{"stores": 1}', json.dumps({"stores": [{"path": config.DB_PATH, "told": "yes"}]})):
        path.write_text(text)
        assert not known_stores.was_told(config.DB_PATH)


def test_stores_noted_at_the_same_moment_are_all_kept(none_chosen, monkeypatch):
    # Each command notes its store, and commands for different stores do not wait for each other.
    read = known_stores._private_rows

    def slowly(file):
        rows = read(file)
        time.sleep(0.1)
        return rows

    monkeypatch.setattr(known_stores, "_private_rows", slowly)
    paths = [str(none_chosen / f"{n}.db") for n in range(4)]
    noting = [threading.Thread(target=known_stores.remember, args=(path, {"CPERSONA_DB_PATH": path})) for path in paths]
    for each in noting:
        each.start()
    for each in noting:
        each.join()
    assert sorted(row["path"] for row in known_stores._read(known_stores.path())) == paths
