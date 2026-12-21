"""The export directory and the database's directory are kept apart where clients differ.

With a grant table (``CPERSONA_ACL_FILE``) the export directory is one namespace
every client may write into, and a file that does not exist yet belongs to no
agent: a client allowed to write one agent may create any name in it. The server
keeps files of its own beside the database and takes one it finds there as its
own. The dashboard's signing key is made on first use, and an owner-only file
already under that name is the key. So a server with a grant table refuses to
start while the export directory is, or holds, the database's directory.

Without a grant table every caller already holds write on every agent, and the
same layout separates nobody, so it starts as before.
"""

from __future__ import annotations

import json
import os

import pytest

from cpersona import acl, config, server


@pytest.fixture(autouse=True)
def _legacy_mode_afterwards():
    yield
    acl.activate(None)


def _layout(monkeypatch, db_path, export_dir) -> None:
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    monkeypatch.setattr(config, "EXPORT_DIR", str(export_dir))


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


def test_the_databases_own_directory_is_refused_and_both_are_named(monkeypatch, tmp_path):
    store = tmp_path / "data"
    store.mkdir()
    _layout(monkeypatch, store / "cpersona.db", store)
    with pytest.raises(ValueError) as refused:
        config.validate_export_dir()
    text = str(refused.value)
    assert "CPERSONA_EXPORT_DIR" in text and "CPERSONA_ACL_FILE" in text
    assert str(store) in text


def test_a_directory_that_holds_the_databases_directory_is_refused(monkeypatch, tmp_path):
    store = tmp_path / "srv" / "data"
    store.mkdir(parents=True)
    _layout(monkeypatch, store / "cpersona.db", tmp_path)
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        config.validate_export_dir()


def test_the_root_of_the_filesystem_holds_every_database(monkeypatch, tmp_path):
    """The root is the one directory whose name already ends in a separator, so a
    comparison that appends one to the parent finds nothing under it."""
    _layout(monkeypatch, tmp_path / "cpersona.db", os.path.abspath(os.sep))
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        config.validate_export_dir()


def test_a_link_to_the_databases_directory_is_that_directory(monkeypatch, tmp_path):
    store = tmp_path / "data"
    store.mkdir()
    link = tmp_path / "exports"
    link.symlink_to(store, target_is_directory=True)
    _layout(monkeypatch, store / "cpersona.db", link)
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        config.validate_export_dir()


def test_two_names_of_one_directory_are_one_directory(monkeypatch, tmp_path):
    """A filesystem that ignores case, or a directory mounted twice, gives one
    directory two names that no resolving of links brings together. Stood in for
    here by a link whose name is left unresolved: the two are compared as the
    directories they are, at the database's directory and at each parent."""
    store = tmp_path / "srv" / "data"
    store.mkdir(parents=True)
    other_name = tmp_path / "also-srv"
    other_name.symlink_to(tmp_path / "srv", target_is_directory=True)
    monkeypatch.setattr(config.os.path, "realpath", os.path.abspath)
    _layout(monkeypatch, store / "cpersona.db", other_name)
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        config.validate_export_dir()


def test_a_tilde_in_the_database_path_is_read_both_ways(monkeypatch, tmp_path):
    """The dashboard places its key beside the expanded path."""
    home = tmp_path / "home"
    (home / "store").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _layout(monkeypatch, "~/store/cpersona.db", home / "store")
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        config.validate_export_dir()


def test_a_tilde_directory_as_written_is_the_one_the_database_is_opened_in(monkeypatch, tmp_path):
    """SQLite opens the path as written, so the files kept beside the database
    by that name (the update check's cache among them) are under a directory
    called "~"."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    (tmp_path / "~" / "store").mkdir(parents=True)
    _layout(monkeypatch, "~/store/cpersona.db", tmp_path / "~" / "store")
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        config.validate_export_dir()


def test_directories_not_made_yet_are_compared_by_name(monkeypatch, tmp_path):
    """A first start: the database's directory is made when the database is
    opened, after this check, and the export directory on the first export."""
    _layout(monkeypatch, tmp_path / "new" / "data" / "cpersona.db", tmp_path / "new")
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        config.validate_export_dir()


@pytest.mark.parametrize("where", ["beside", "inside"])
def test_a_directory_of_its_own_is_accepted(monkeypatch, tmp_path, where):
    store = tmp_path / "data"
    exports = tmp_path / "exports" if where == "beside" else store / "exports"
    exports.mkdir(parents=True)
    store.mkdir(exist_ok=True)
    _layout(monkeypatch, store / "cpersona.db", exports)
    config.validate_export_dir()


def test_a_directory_whose_name_only_starts_alike_is_accepted(monkeypatch, tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data-exports").mkdir()
    _layout(monkeypatch, tmp_path / "data-exports" / "cpersona.db", tmp_path / "data")
    config.validate_export_dir()


def test_no_export_directory_is_nothing_to_refuse(monkeypatch, tmp_path):
    """Unset is not the working directory: a database under the directory the
    server was started in is the default layout."""
    monkeypatch.chdir(tmp_path)
    _layout(monkeypatch, "data/cpersona.db", "")
    config.validate_export_dir()


# ---------------------------------------------------------------------------
# Startup: refused with a grant table, and before anything is opened
# ---------------------------------------------------------------------------


class _ReachedTheNextStep(Exception):
    pass


def _grant_table(tmp_path) -> str:
    path = tmp_path / "acl.json"
    path.write_text(
        json.dumps(
            {
                "clients": [
                    {"client_id": "assistant-a", "token": "token-a", "grants": {"alpha": "read-write"}},
                    {"client_id": "local", "grants": {"alpha": "read"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def _stop_after_the_startup_checks(monkeypatch) -> None:
    def stop():
        raise _ReachedTheNextStep

    monkeypatch.setattr(server, "_preflight_http_auth", stop)
    # A server main() starts: stdio is a relay and refused before these checks (2.7.0b1).
    monkeypatch.setenv("CPERSONA_TRANSPORT", "streamable-http")
    monkeypatch.delenv("CPERSONA_AUTH_TOKEN", raising=False)


@pytest.mark.asyncio
async def test_a_server_with_a_grant_table_does_not_start_over_the_databases_directory(monkeypatch, tmp_path):
    store = tmp_path / "data"
    store.mkdir()
    _layout(monkeypatch, store / "cpersona.db", store)
    monkeypatch.setenv("CPERSONA_ACL_FILE", _grant_table(tmp_path))
    _stop_after_the_startup_checks(monkeypatch)
    with pytest.raises(ValueError, match="CPERSONA_EXPORT_DIR"):
        await server.main()
    assert os.listdir(store) == [], "the refusal came after the server had written beside the database"


@pytest.mark.asyncio
async def test_a_server_with_a_grant_table_starts_with_the_two_apart(monkeypatch, tmp_path):
    store = tmp_path / "data"
    exports = tmp_path / "exports"
    store.mkdir()
    exports.mkdir()
    _layout(monkeypatch, store / "cpersona.db", exports)
    monkeypatch.setenv("CPERSONA_ACL_FILE", _grant_table(tmp_path))
    _stop_after_the_startup_checks(monkeypatch)
    with pytest.raises(_ReachedTheNextStep):
        await server.main()


@pytest.mark.asyncio
async def test_a_server_without_a_grant_table_starts_as_before(monkeypatch, tmp_path):
    store = tmp_path / "data"
    store.mkdir()
    _layout(monkeypatch, store / "cpersona.db", store)
    monkeypatch.delenv("CPERSONA_ACL_FILE", raising=False)
    _stop_after_the_startup_checks(monkeypatch)
    with pytest.raises(_ReachedTheNextStep):
        await server.main()
