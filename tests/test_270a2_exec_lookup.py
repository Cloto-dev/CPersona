"""How the update steps find the programs they run.

bug-1028: ``check_update(apply=true)`` found uv with ``shutil.which`` and started
git by its bare name. On Windows both lookups search the working directory
before PATH, so a ``uv.exe`` or ``git.exe`` in the directory the server was
started from would run in place of the one on PATH; an empty or relative PATH
entry names the working directory on every platform. The steps now run the
absolute path found in the absolute PATH entries alone.
"""

import asyncio
import ntpath
import os
import posixpath
import stat
import sys
import types

import pytest

from cpersona import update_check

# The first PATHEXT extensions as Windows ships them, passed explicitly so the
# Windows rule is tested wherever the suite runs.
_WINDOWS_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def _program(path, body: str = "exit 0"):
    """An executable shell script at ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _plant_and_install(tmp_path, monkeypatch, name: str):
    """The server's working directory holds ``name`` (and so does a relative PATH
    entry under it); the real one sits in an absolute PATH entry listed after the
    empty, ``.`` and relative entries. Returns the real one."""
    work = tmp_path / "work"
    for folder in (work, work / "rel"):
        # Both spellings, so the planted program answers to the name wherever
        # the suite runs.
        _program(folder / name)
        _program(folder / f"{name}.exe")
    real = _program(tmp_path / "bin" / (f"{name}.exe" if os.name == "nt" else name))
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", os.pathsep.join(["", os.curdir, "rel", str(real.parent)]))
    return real


class _Done:
    returncode = 0

    class stdout:
        @staticmethod
        async def read(size):
            return b""

    async def wait(self):
        return 0


def _record_spawns(monkeypatch) -> list[tuple]:
    seen: list[tuple] = []

    async def spawn(*argv, **kwargs):
        seen.append(argv)
        return _Done()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return seen


def _same(path) -> str:
    return os.path.normcase(str(path))


def test_bug_1028_uv_is_found_through_path_not_the_working_directory(tmp_path, monkeypatch):
    real = _plant_and_install(tmp_path, monkeypatch, "uv")
    # The uv form of the installer: pip is not importable here.
    monkeypatch.setattr(update_check.importlib.util, "find_spec", lambda name: None)
    prefix = update_check._installer_prefix()
    assert prefix[1:] == ["pip", "install", "--python", sys.executable]
    assert _same(prefix[0]) == _same(real), f"the installer runs {prefix[0]!r}, not the uv on PATH"


@pytest.mark.asyncio
async def test_bug_1028_apply_runs_git_by_the_path_found_through_path(tmp_path, monkeypatch):
    real = _plant_and_install(tmp_path, monkeypatch, "git")
    monkeypatch.setattr(update_check, "_installer_prefix", lambda: [sys.executable, "-m", "pip", "install"])
    monkeypatch.setattr(update_check.sys, "prefix", "/venv")
    monkeypatch.setattr(update_check, "__file__", "/srv/cpersona/cpersona/update_check.py")
    monkeypatch.setattr(update_check, "current", lambda: {"state": "newer", "available": "9.9.9"})
    # With the operator's leave to install; without it apply starts nothing.
    monkeypatch.setattr(update_check.config, "UPDATE_APPLY_ALLOWED", True)
    repo = update_check.detect_install("9.9.9")["repo_dir"]
    seen = _record_spawns(monkeypatch)
    result = await update_check.apply()
    assert result["applied"] is True, result
    # The branch probe and the pull both run the git on PATH.
    assert [(_same(argv[0]), *argv[1:]) for argv in seen] == [
        (_same(real), "-C", repo, "symbolic-ref", "-q", "HEAD"),
        (_same(real), "-C", repo, "pull"),
        (_same(sys.executable), "-m", "pip", "install", repo),
    ], "a git step was handed to the OS by its bare name"
    # What the caller is shown keeps the command as it was offered.
    assert result["output_tail"][0] == f"$ git -C {repo} pull"


@pytest.mark.skipif(os.name == "nt", reason="the programs are shell scripts")
def test_bug_1028_a_step_runs_the_git_on_path_not_one_beside_the_server(tmp_path, monkeypatch):
    # With an empty PATH entry a bare name is found relative to wherever the
    # lookup happens: the server's directory, or the step's own.
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    work = tmp_path / "work"
    for folder in (work, home):
        _program(folder / "git", "echo planted")
    real = _program(tmp_path / "bin" / "git", "echo real")
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", os.pathsep.join(["", str(real.parent)]))
    code, output = asyncio.run(update_check._run_step(["git", "--version"]))
    assert (code, output.strip()) == (0, "real"), "the step ran a git that is not the one on PATH"


def test_bug_1028_a_program_missing_from_path_is_reported_and_nothing_runs(tmp_path, monkeypatch):
    work = tmp_path / "work"
    _program(work / "git")
    _program(work / "git.exe")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", os.pathsep.join(["", os.curdir, str(empty)]))
    seen = _record_spawns(monkeypatch)
    code, output = asyncio.run(update_check._run_step(["git", "pull"]))
    assert seen == [], "a program that is not on PATH was handed to the OS, whose lookup can find it elsewhere"
    assert code == 127
    if os.name == "nt":
        assert output.startswith("could not run 'git': "), output
    else:
        # The message a missing program gave before.
        assert output == "could not run 'git': [Errno 2] No such file or directory: 'git'", output


def test_bug_1028_a_program_given_by_its_path_runs_as_given(tmp_path, monkeypatch):
    # The interpreter's own steps name it by its full path; no PATH entry has
    # to hold it.
    monkeypatch.setenv("PATH", os.pathsep.join(["", "rel"]))
    code, output = asyncio.run(update_check._run_step([sys.executable, "-c", "print('ran')"]))
    assert (code, output.strip()) == (0, "ran"), output


def test_bug_1028_pathext_is_tried_only_when_given(tmp_path, monkeypatch):
    plain = _program(tmp_path / "plain" / "git")
    suffixed = _program(tmp_path / "suffixed" / "git.EXE")
    monkeypatch.setenv("PATH", os.pathsep.join([str(plain.parent), str(suffixed.parent)]))
    # Windows: a name is tried with each PATHEXT extension; an extensionless
    # file is not something Windows runs.
    assert _same(update_check._find_executable("git", _WINDOWS_PATHEXT)) == _same(suffixed)
    # Elsewhere there is no PATHEXT, and the name is taken as it is.
    assert _same(update_check._find_executable("git", "")) == _same(plain)
    assert update_check._find_executable("cpersona-no-such-program", _WINDOWS_PATHEXT) is None


def test_bug_1028_pathext_order_and_path_order(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    _program(second / "git.EXE")
    _program(second / "git.CMD")
    monkeypatch.setenv("PATH", os.pathsep.join([str(first), str(second)]))
    # Within an entry the extensions are tried in PATHEXT order.
    assert _same(update_check._find_executable("git", _WINDOWS_PATHEXT)) == _same(second / "git.EXE")
    assert _same(update_check._find_executable("git", ".CMD;.EXE")) == _same(second / "git.CMD")
    # An earlier entry wins over a later one, whatever the extension.
    _program(first / "git.CMD")
    assert _same(update_check._find_executable("git", _WINDOWS_PATHEXT)) == _same(first / "git.CMD")


def test_bug_1028_a_directory_with_the_name_is_passed_over(tmp_path, monkeypatch):
    folder = tmp_path / "a" / "git"
    folder.mkdir(parents=True)
    real = _program(tmp_path / "b" / "git")
    monkeypatch.setenv("PATH", os.pathsep.join([str(folder.parent), str(real.parent)]))
    assert _same(update_check._find_executable("git", "")) == _same(real)


def test_bug_1028_the_lookup_skips_the_entries_the_rule_rejects(tmp_path, monkeypatch):
    # The entry rule is tested on its own below; this pins that the lookup applies
    # it, whatever an absolute path means on this interpreter.
    rejected = _program(tmp_path / "rejected" / "git").parent
    real = _program(tmp_path / "real" / "git")
    monkeypatch.setenv("PATH", os.pathsep.join([str(rejected), str(real.parent)]))
    monkeypatch.setattr(update_check, "_is_full_path", lambda entry, path=os.path: entry != str(rejected))
    assert update_check._find_executable("git", "") == str(real)


def test_bug_1028_a_uv_reachable_only_through_the_working_directory_is_not_used(tmp_path, monkeypatch):
    # No absolute PATH entry holds uv, so the installer keeps pip's form, whose
    # failure names the missing tool, instead of running the uv beside the server.
    work = tmp_path / "work"
    for folder in (work, work / "rel"):
        _program(folder / "uv")
        _program(folder / "uv.exe")
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", os.pathsep.join(["", os.curdir, "rel"]))
    monkeypatch.setattr(update_check.importlib.util, "find_spec", lambda name: None)
    assert update_check._installer_prefix() == [sys.executable, "-P", "-m", "pip", "install"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no execute bit")
def test_bug_1028_a_file_that_is_not_executable_is_passed_over(tmp_path, monkeypatch):
    unrunnable = tmp_path / "a" / "git"
    unrunnable.parent.mkdir()
    unrunnable.write_text("#!/bin/sh\n")
    unrunnable.chmod(0o644)
    real = _program(tmp_path / "b" / "git")
    monkeypatch.setenv("PATH", os.pathsep.join([str(unrunnable.parent), str(real.parent)]))
    assert update_check._find_executable("git", "") == str(real)


def test_bug_1028_the_pathext_fallback_finds_exe_programs(tmp_path, monkeypatch):
    # Windows sets PATHEXT; when it is unset, these extensions are tried.
    folder = tmp_path / "bin"
    for name in ("git", "uv"):
        _program(folder / f"{name}.EXE")
    monkeypatch.setenv("PATH", str(folder))
    for name in ("git", "uv"):
        found = update_check._find_executable(name, update_check._DEFAULT_PATHEXT)
        assert _same(found) == _same(folder / f"{name}.EXE"), f"the fallback PATHEXT does not find {name}.EXE"


# ntpath as Python 3.11 and 3.12 ship it: ``isabs`` accepts a root-relative path
# such as \tools, which names a folder on the drive of the working directory.
# A stand-in, so the rule is tested whatever the interpreter.
_NTPATH_BEFORE_313 = types.SimpleNamespace(
    isabs=lambda p: p[:1] in ("\\", "/") or ntpath.isabs(p),
    splitdrive=ntpath.splitdrive,
)


@pytest.mark.parametrize("path", [ntpath, _NTPATH_BEFORE_313], ids=["ntpath", "ntpath-3.11-3.12"])
def test_bug_1028_a_windows_entry_needs_a_drive_or_a_share(path):
    # Resolved against the working directory or its drive: skipped.
    for entry in ("", ".", "tools", "C:tools", "\\tools", "/tools"):
        assert not update_check._is_full_path(entry, path), f"{entry!r} was taken as a full path"
    for entry in ("C:\\tools", "C:/tools", "\\\\srv\\share\\bin", "//srv/share/bin"):
        assert update_check._is_full_path(entry, path), f"{entry!r} was skipped"


def test_bug_1028_a_posix_entry_needs_a_leading_slash():
    for entry in ("", ".", "rel", "C:\\tools", "\\tools"):
        assert not update_check._is_full_path(entry, posixpath), f"{entry!r} was taken as a full path"
    for entry in ("/usr/bin", "//srv/bin"):
        assert update_check._is_full_path(entry, posixpath), f"{entry!r} was skipped"
