"""A folder made by a program that ran as administrator stays the user's own.

On Windows a folder's access list decides who may use it. ``os.mkdir`` with 0o700
names the folder's owner there, which for a program run as administrator is the
group of administrators: the same user's ordinary programs could then neither
read nor write ``~/.cpersona``.
"""

import csv
import errno
import os
import subprocess

import pytest

from cpersona import service
from cpersona._vendored_mcp_common import fileperms

on_windows = pytest.mark.skipif(os.name != "nt", reason="access lists are the access control on Windows")


def _sid() -> str:
    said = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True)
    return next(csv.reader([said.stdout]))[1].strip()


def _access(path) -> dict[str, tuple[str, str, bool]]:
    """Who may do what with ``path``, by SID: the rights, how, and whether inherited."""
    script = (
        "(Get-Acl -LiteralPath $env:PROBED).Access | ForEach-Object { '{0}|{1}|{2}|{3}' -f "
        "$_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value, "
        "$_.FileSystemRights, $_.AccessControlType, $_.IsInherited }"
    )
    # PowerShell 7, which starts the tests in CI, names its own modules in this variable,
    # and the PowerShell of Windows cannot load Get-Acl from those.
    env = {name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"}
    said = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        check=True,
        env={**env, "PROBED": str(path)},
    )
    rows = [line.split("|") for line in said.stdout.split("\n") if line.strip()]
    return {sid: (rights, how, inherited.strip() == "True") for sid, rights, how, inherited in rows}


@on_windows
def test_bug_1089_a_folder_names_the_user_and_so_does_what_is_made_in_it(tmp_path):
    made = tmp_path / "h o m é" / ".cpersona" / "services"
    fileperms.makedirs_private(str(made))
    with fileperms.open_private(str(made / "record.json")) as f:
        f.write("{}")
    system, administrators = "S-1-5-18", "S-1-5-32-544"
    for folder in (made.parent.parent, made.parent, made):
        whole = ("FullControl", "Allow", False)
        assert _access(folder) == {who: whole for who in (system, administrators, _sid())}, folder
    assert _access(made / "record.json")[_sid()] == ("FullControl", "Allow", True)


@on_windows
def test_bug_1089_a_folder_that_is_there_is_left_as_it_is(tmp_path):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    before = _access(chosen)
    fileperms.makedirs_private(str(chosen))
    assert _access(chosen) == before
    with pytest.raises(FileExistsError):
        fileperms._mkdir_private(str(chosen))


@on_windows
def test_bug_1089_a_folder_is_made_where_the_account_cannot_be_told(tmp_path, monkeypatch):
    def unknown():
        raise OSError("no token")

    monkeypatch.setattr(fileperms, "_user_sid", unknown)
    fileperms.makedirs_private(str(tmp_path / "a" / "b"))
    assert (tmp_path / "a" / "b").is_dir()
    assert fileperms.giving_back(str(tmp_path)) is None


@on_windows
def test_bug_1089_the_command_gives_a_folder_back(tmp_path):
    lost = tmp_path / "lost one"
    services = lost / "services"
    services.mkdir(parents=True)
    (services / "record.json").write_text("{}")
    # Each folder was made with a list of its own, which takes nothing from the one above.
    for folder in (services, lost):
        subprocess.run(["icacls", str(folder), "/inheritance:r", "/grant:r", "*S-1-5-32-544:(OI)(CI)F"], check=True)
        assert _sid() not in _access(folder)
    subprocess.run(fileperms.giving_back(str(lost)), check=True)
    for given in (lost, services, services / "record.json"):
        assert _access(given)[_sid()][:2] == ("FullControl", "Allow"), given


def _refusal(monkeypatch, tmp_path, error: OSError) -> str:
    def refuses(key, patient=True):
        raise error

    monkeypatch.setattr(service, "_locked", refuses)
    with pytest.raises(service.ServiceError) as refused:
        service.ensure({"CPERSONA_DB_PATH": str(tmp_path / "m.db")})
    return str(refused.value)


def test_bug_1089_a_refused_folder_comes_with_the_command_that_gives_it_back(tmp_path, monkeypatch):
    monkeypatch.setattr(fileperms, "giving_back", lambda folder: f"GIVE <{folder}>")
    denied = PermissionError(errno.EACCES, "Access is denied")
    # The folder above the services' own is made with it, and holds the other files.
    monkeypatch.delenv("CPERSONA_SERVICE_DIR", raising=False)
    home = os.path.dirname(os.path.normpath(os.path.expanduser(service.DEFAULT_DIR)))
    assert f"GIVE <{home}>" in _refusal(monkeypatch, tmp_path, denied)
    # One the user chose is all that is known to be CPersona's, wherever it is: the
    # folder above it is not named, not even next to the usual one.
    for chosen in (str(tmp_path / "chosen"), os.path.join(home, "a"), os.path.join(home, "z")):
        monkeypatch.setenv("CPERSONA_SERVICE_DIR", chosen)
        assert f"GIVE <{chosen}>" in _refusal(monkeypatch, tmp_path, denied)
    # Another failure is not mended by it.
    full = OSError(errno.ENOSPC, "No space left on device")
    assert "GIVE" not in _refusal(monkeypatch, tmp_path, full)


@pytest.mark.skipif(os.name == "nt", reason="there is such a command on Windows")
def test_bug_1089_no_command_is_offered_where_there_is_none(tmp_path, monkeypatch):
    said = _refusal(monkeypatch, tmp_path, PermissionError(errno.EACCES, "Permission denied"))
    assert said.endswith("Permission denied")
