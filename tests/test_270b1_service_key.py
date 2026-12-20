"""The local service's key names the database file, not its spelling (cpersona/service.py,
``canonical_store``).

Up to 2.7.0a2 the key was the hash of the absolute path as the client spelled it.
Two clients that named one file differently -- through a link (``/var`` and
``/private/var`` on macOS), in another case on a file system that ignores case, in
another Unicode form of the same name (macOS keeps either) -- got two keys, two
services and two writers on one database. What has to hold:

- two spellings of one file give one key and one ``CPERSONA_DB_PATH`` setting, and
  another file another key;
- a part that does not exist yet, or a folder that cannot be listed, stays as given;
- a store that is not a path is as given;
- the key a 2.7.0a2 service had under the client's spelling is an earlier version's
  where it differs: a relay stops that service (asking with proof, which 2.7.0a2
  gives) and a service holds its lock.
"""

from __future__ import annotations

import hashlib
import os
import unicodedata

import pytest

from cpersona import server, service

# The expected spellings here keep case, as POSIX does, and Windows folds it; the rules
# that differ there (the drive, the folded case) are tested here through a stand-in
# ``os``. A link to a folder also needs a privilege on Windows.
pytestmark = pytest.mark.skipif(os.name == "nt", reason="the expected spellings keep case, which Windows folds")


def _spellings(tmp_path):
    """One store named two ways: through its folder, and through a link to it."""
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    return str(real / "a.db"), str(tmp_path / "link" / "a.db")


def _ignoring_case(monkeypatch):
    """A file system that ignores case and Unicode form, as macOS's does by default:
    two names that fold alike are one file."""
    monkeypatch.setattr(service, "_same_file", lambda a, b: service._folded(a) == service._folded(b))


def test_two_spellings_of_one_file_through_a_link_are_one_store(tmp_path):
    as_is, through_link = _spellings(tmp_path)
    assert service.canonical_store(through_link) == service.canonical_store(as_is)
    assert service.service_key(through_link) == service.service_key(as_is)
    settings = [service.store_settings({"CPERSONA_DB_PATH": p})["CPERSONA_DB_PATH"] for p in (as_is, through_link)]
    assert settings[0] == settings[1] == service.canonical_store(as_is)
    # Another file is another store.
    assert service.service_key(str(tmp_path / "real" / "b.db")) != service.service_key(as_is)


def test_a_relative_spelling_is_the_file_it_names_from_the_working_directory(tmp_path, monkeypatch):
    as_is, _ = _spellings(tmp_path)
    monkeypatch.chdir(tmp_path / "link")
    assert service.service_key(service.store_path({"CPERSONA_DB_PATH": "a.db"})) == service.service_key(as_is)


def test_a_spelling_in_another_case_is_the_file_its_folder_lists(tmp_path, monkeypatch):
    _ignoring_case(monkeypatch)
    (tmp_path / "Data").mkdir()
    (tmp_path / "Data" / "Memory.db").write_bytes(b"")
    listed = service.canonical_store(str(tmp_path / "Data" / "Memory.db"))
    assert listed.endswith(os.path.join("Data", "Memory.db"))
    for spelling in ("data/memory.db", "DATA/MEMORY.DB", "dAtA/Memory.db"):
        assert service.canonical_store(str(tmp_path / spelling)) == listed
    assert service.service_key(str(tmp_path / "data" / "memory.db")) == service.service_key(listed)


def test_a_name_in_another_unicode_form_is_the_file_its_folder_lists(tmp_path, monkeypatch):
    _ignoring_case(monkeypatch)
    # "記憶が" with the voiced mark apart (as HFS+ stored names, and as a copy from it
    # keeps them), and as one character (as a person types it).
    apart, joined = unicodedata.normalize("NFD", "記憶が"), unicodedata.normalize("NFC", "記憶が")
    assert apart != joined
    (tmp_path / apart).mkdir()
    listed = service.canonical_store(str(tmp_path / apart / "a.db"))
    assert service.canonical_store(str(tmp_path / joined / "a.db")) == listed


def test_a_listed_name_of_another_case_that_is_another_file_is_not_taken(tmp_path):
    # Where case matters, "Data" and "data" are two folders: the spelling given is
    # kept. (On a file system that ignores case the two are one, and the listed
    # name is taken; the test above stands in for that.)
    (tmp_path / "Data").mkdir()
    real = os.path.realpath(tmp_path)
    if service._same_file(os.path.join(real, "Data"), os.path.join(real, "data")):
        pytest.skip("this file system ignores case")
    assert service.canonical_store(str(tmp_path / "data" / "a.db")) == os.path.join(real, "data", "a.db")


def test_where_the_file_system_ignores_case_the_name_is_found_as_listed(tmp_path):
    # The real file system, unpatched: macOS's by default, Windows'.
    (tmp_path / "Data").mkdir()
    real = os.path.realpath(tmp_path)
    if not service._same_file(os.path.join(real, "Data"), os.path.join(real, "data")):
        pytest.skip("this file system tells case apart")
    assert service.canonical_store(str(tmp_path / "data" / "a.db")) == os.path.join(real, "Data", "a.db")


def test_a_part_that_does_not_exist_yet_stays_as_given(tmp_path, monkeypatch):
    _ignoring_case(monkeypatch)
    real = os.path.realpath(tmp_path)
    assert service.canonical_store(str(tmp_path / "New" / "Folder" / "A.db")) == os.path.join(real, "New", "Folder", "A.db")


class _Os:
    """``os`` as service.py sees it, with a listing that refuses one folder."""

    def __init__(self, refused):
        self.refused = refused

    def listdir(self, folder):
        if folder == self.refused:
            raise PermissionError(folder)
        return os.listdir(folder)

    def __getattr__(self, attr):
        return getattr(os, attr)


def test_a_folder_that_cannot_be_listed_leaves_the_rest_as_given(tmp_path, monkeypatch):
    _ignoring_case(monkeypatch)
    (tmp_path / "Data").mkdir()
    real = os.path.realpath(tmp_path)
    monkeypatch.setattr(service, "os", _Os(real))
    assert service.canonical_store(str(tmp_path / "data" / "a.db")) == os.path.join(real, "data", "a.db")


class _Listing:
    """``os`` as service.py sees it, with one folder listing the names given, in order."""

    def __init__(self, folder, names):
        self.folder, self.names = folder, names

    def listdir(self, folder):
        return list(self.names) if folder == self.folder else os.listdir(folder)

    def __getattr__(self, attr):
        return getattr(os, attr)


@pytest.mark.parametrize(
    ("given", "listed", "spelled"),
    [("A.DB", ["b.db", "a.db"], "a.db"), ("B.DB", ["a.db", "b.db"], "b.db")],
)
def test_another_name_of_the_same_file_is_not_its_spelling(tmp_path, monkeypatch, given, listed, spelled):
    # A hard link is the same file under another name; only a name that differs in
    # case or Unicode form is the given one spelled otherwise. The other name is
    # listed first, and sorts after the spelling in one case and before it in the other.
    (tmp_path / "a.db").write_bytes(b"")
    os.link(tmp_path / "a.db", tmp_path / "b.db")
    real = os.path.realpath(tmp_path)
    monkeypatch.setattr(service, "_same_file", lambda a, b: True)
    monkeypatch.setattr(service, "os", _Listing(real, listed))
    assert service.canonical_store(str(tmp_path / given)) == os.path.join(real, spelled)


def test_a_listed_name_is_not_taken_for_a_spelling_that_names_nothing(tmp_path, monkeypatch):
    # Nothing is there under either name: the names cannot be the same file.
    real = os.path.realpath(tmp_path)
    monkeypatch.setattr(service, "os", _Listing(real, ["Ghost"]))
    assert service.canonical_store(str(tmp_path / "ghost" / "a.db")) == os.path.join(real, "ghost", "a.db")


class _Path:
    """``os.path`` with the case folding of a system that ignores case (Windows)."""

    def normcase(self, path):
        return path.lower()

    def __getattr__(self, attr):
        return getattr(os.path, attr)


class _FoldingOs:
    path = _Path()

    def __getattr__(self, attr):
        return getattr(os, attr)


def test_the_spelling_is_in_the_case_the_system_folds_to(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "os", _FoldingOs())
    spelled = service.canonical_store(str(tmp_path / "New" / "A.db"))
    assert spelled == os.path.join(os.path.realpath(tmp_path), "New", "A.db").lower()


class _WindowsOs:
    """``os`` as service.py sees it on Windows, with a disk whose C:\\ lists one folder."""

    import ntpath as path

    sep = "\\"

    def listdir(self, folder):
        return {"C:\\": ["Data"], "C:\\Data": ["memory.db"]}.get(folder, [])


def test_the_drive_is_kept(monkeypatch):
    monkeypatch.setattr(service, "os", _WindowsOs())
    assert service._as_listed("C:\\Data\\memory.db") == "C:\\Data\\memory.db"


@pytest.mark.parametrize("store", [":memory:", "file:a.db", "file:A.db?mode=memory&cache=shared"])
def test_a_store_that_is_not_a_path_is_as_given(store):
    assert service.canonical_store(store) == store


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def test_the_key_2_7_0a2_gave_another_spelling_is_an_earlier_version_s(tmp_path):
    as_is, through_link = _spellings(tmp_path)
    a1 = (_hash(f"{through_link}\0" "2.7.0a1"), "2.7.0a1", False)
    # Spelled otherwise than the file: 2.7.0a2's key for that spelling, a service
    # that can prove itself. It comes first: a 2.7.0a2 service also holds 2.7.0a1's
    # lock for its spelling, with no record under it.
    assert service._legacy(through_link) == [(_hash(through_link), "2.7.0a2", True), a1]
    assert service.legacy_keys(through_link) == [_hash(through_link), a1[0]]
    # Spelled as the file: 2.7.0a2's key was this version's, and its service is
    # replaced as any older version's is.
    canonical = service.canonical_store(as_is)
    assert service.legacy_keys(canonical) == [_hash(f"{canonical}\0" "2.7.0a1")]
    assert service.service_key(canonical) == _hash(canonical)


def test_2_7_0a2_s_key_comes_before_every_key_named_by_a_version(tmp_path, monkeypatch):
    # However many versions keyed their services by the version, 2.7.0a2's key, the
    # one with a record to ask through, is looked at first.
    _, through_link = _spellings(tmp_path)
    monkeypatch.setattr(service, "LEGACY_KEYED_VERSIONS", ("2.7.0a1", "2.7.0a0"))
    assert [version for _, version, _ in service._legacy(through_link)] == ["2.7.0a2", "2.7.0a1", "2.7.0a0"]


@pytest.mark.parametrize("stops", [True, False])
def test_an_earlier_version_s_service_is_asked_as_it_can_be_and_named(tmp_path, monkeypatch, stops):
    _, through_link = _spellings(tmp_path)
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "svc"))
    keys = service.legacy_keys(through_link)
    (tmp_path / "svc").mkdir()
    for key in keys:
        open(service._info_path(key), "w").close()
    asked = []
    monkeypatch.setattr(service, "_liveness_held", lambda key: key in keys)
    monkeypatch.setattr(service, "_read_info", lambda key: {"port": keys.index(key) + 1, "token": key})
    monkeypatch.setattr(service, "_ask_to_stop", lambda port, token, proven=True: asked.append((port, proven)))
    monkeypatch.setattr(service, "_ended", lambda key, wait: stops)
    if stops:
        service._stop_legacy("new", through_link, patient=True)
        # 2.7.0a2 first, which proves itself before it is asked; 2.7.0a1 is asked on a
        # connection it cannot prove.
        assert asked == [(1, True), (2, False)]
        # Their records go with them: no relay of this version reads them.
        assert not any(os.path.exists(service._info_path(k)) for k in keys)
    else:
        with pytest.raises(service.ServiceError, match=r"earlier version \(2\.7\.0a2\)"):
            service._stop_legacy("new", through_link, patient=True)
        monkeypatch.setattr(service, "_liveness_held", lambda key: key == keys[1])
        with pytest.raises(service.ServiceError, match=r"earlier version \(2\.7\.0a1\)"):
            service._stop_legacy("new", through_link, patient=True)


def test_a_service_holds_the_lock_of_the_key_2_7_0a2_gave_its_client_s_spelling(tmp_path, monkeypatch):
    _, through_link = _spellings(tmp_path)
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "svc"))
    monkeypatch.setenv("CPERSONA_DB_PATH", through_link)
    monkeypatch.setenv("CPERSONA_SERVICE_KEY", service.service_key(through_link))
    monkeypatch.setattr(server, "_liveness_fd", None)
    monkeypatch.setattr(server, "_legacy_liveness_fds", [])
    spelled = _hash(through_link)
    server._hold_service_liveness()
    try:
        # A 2.7.0a2 client of the same spelling finds the store held, and starts nothing.
        assert service._liveness_held(spelled) and service._liveness_held(service.service_key(through_link))
    finally:
        for fd in [server._liveness_fd, *server._legacy_liveness_fds]:
            os.close(fd)
