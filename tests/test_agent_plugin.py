"""plugin/: the agent plugin is shaped the way both hosts load it, and its hooks say what the docs say.

The hooks run on a reader's machine, under a host we do not control, so the tests run them
the way a host does: as a subprocess, with the payload on stdin as UTF-8 bytes and the
standard streams set to cp932 (PYTHONIOENCODING), which is what a Japanese Windows console
gives a Python process. A production user's hook read a Japanese prompt as text there and
added nothing for five days; the first test shows that the naive way of reading does break
under that setting, so the hooks' passes mean something.

The commands in hooks.json are run through a shell too, because a correct script behind a
command the shell cannot run is the same silence.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
HOOK = PLUGIN / "scripts" / "cpersona_hooks.py"
PROMPT = "指輪の商品にギミックを足せないか、前に検討した記録はある？"


OPTION = "CLAUDE_PLUGIN_OPTION_AGENT_ID"
DEFAULT_SENTENCE = (
    'Use agent_id "default" on every cpersona call, unless your always-loaded instructions name another one for CPersona.'
)
INHERITED = ("PYTHONIOENCODING", "PYTHONUTF8", "CPERSONA_HOOKS_DISABLE", OPTION, "CPERSONA_AGENT_ID")


def _env(encoding: str | None = "cp932", **extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in INHERITED}
    if encoding:
        env["PYTHONIOENCODING"] = encoding
    env.update(extra)
    return env


def _run(args: list[str], payload: bytes, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], input=payload, capture_output=True, env=_env(**extra), timeout=30)


def _payload(**fields) -> bytes:
    return json.dumps(fields, ensure_ascii=False).encode("utf-8")


def _note(run: subprocess.CompletedProcess, event: str) -> str:
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout.decode("utf-8"))
    assert out["hookSpecificOutput"]["hookEventName"] == event
    return out["hookSpecificOutput"]["additionalContext"]


# --- the hooks ---------------------------------------------------------------------------


def test_the_trap_is_real_reading_stdin_as_text_under_cp932_breaks_a_japanese_prompt():
    naive = "import json, sys; p = json.load(sys.stdin)['prompt']; sys.stdout.buffer.write(p.encode('utf-8'))"
    run = _run(["-c", naive], _payload(prompt=PROMPT))
    assert run.returncode != 0 or run.stdout.decode("utf-8", "replace") != PROMPT


def test_a_japanese_prompt_survives_a_cp932_console():
    note = _note(_run([str(HOOK), "prompt"], _payload(hook_event_name="UserPromptSubmit", prompt=PROMPT)), "UserPromptSubmit")
    assert f'(suggested: "{PROMPT}")' in note
    assert "`reconstruct`" in note and "exact search" in note


def test_a_long_prompt_is_cut_to_the_excerpt():
    note = _note(_run([str(HOOK), "prompt"], _payload(prompt="あ" * 500)), "UserPromptSubmit")
    assert '"' + "あ" * 200 + '…"' in note


def test_slash_commands_and_empty_prompts_add_nothing():
    for prompt in ("/clear", "   ", ""):
        run = _run([str(HOOK), "prompt"], _payload(prompt=prompt))
        assert run.returncode == 0 and run.stdout == b"", prompt


def test_session_start_asks_for_reconstruct_first_and_store_as_it_goes():
    for source in ("startup", "clear"):
        note = _note(_run([str(HOOK), "session-start"], _payload(hook_event_name="SessionStart", source=source)), "SessionStart")
        assert "`reconstruct`" in note and "`store`" in note and "first substantive action" in note, source


def test_session_start_is_silent_on_resume_and_leaves_compact_to_its_own_note():
    for source in ("resume", "compact"):
        run = _run([str(HOOK), "session-start"], _payload(hook_event_name="SessionStart", source=source))
        assert run.returncode == 0 and run.stdout == b"", source


def test_a_host_that_sends_no_source_still_gets_the_session_start_note():
    _note(_run([str(HOOK), "session-start"], _payload(hook_event_name="SessionStart")), "SessionStart")


def test_after_compaction_the_note_restores_the_task_and_marks_the_summary_as_derived():
    note = _note(_run([str(HOOK), "compact"], _payload(hook_event_name="SessionStart", source="compact")), "SessionStart")
    assert "compacted" in note and "`reconstruct`" in note
    assert "can be wrong" in note and "before you store it as a fact" in note


def test_the_compact_note_fires_only_after_a_compaction():
    for source in ("startup", "clear", "resume", ""):
        run = _run([str(HOOK), "compact"], _payload(hook_event_name="SessionStart", source=source))
        assert run.returncode == 0 and run.stdout == b"", source


def test_input_it_cannot_read_never_blocks_the_host():
    for event in ("session-start", "prompt", "compact"):
        for payload in (b"not json", b"[1, 2]", b"\xff\xfe", b""):
            run = _run([str(HOOK), event], payload)
            assert run.returncode == 0 and run.stdout == b"", (event, payload)


def test_a_prompt_that_is_not_text_adds_nothing():
    for prompt in (3, None, ["a"], {"text": PROMPT}):
        run = _run([str(HOOK), "prompt"], _payload(prompt=prompt))
        assert run.returncode == 0 and run.stdout == b"", prompt


def test_an_unknown_or_missing_event_name_adds_nothing():
    for args in ([str(HOOK)], [str(HOOK), "pre-compact"]):
        run = _run(args, _payload(source="startup", prompt=PROMPT))
        assert run.returncode == 0 and run.stdout == b"", args


def test_a_disabled_hook_is_silent_and_the_others_are_not():
    off = {"CPERSONA_HOOKS_DISABLE": "prompt, compact"}
    run = _run([str(HOOK), "prompt"], _payload(prompt=PROMPT), **off)
    assert run.returncode == 0 and run.stdout == b""
    run = _run([str(HOOK), "compact"], _payload(source="compact"), **off)
    assert run.returncode == 0 and run.stdout == b""
    _note(_run([str(HOOK), "session-start"], _payload(source="startup"), **off), "SessionStart")
    run = _run([str(HOOK), "session-start"], _payload(source="startup"), CPERSONA_HOOKS_DISABLE="all")
    assert run.returncode == 0 and run.stdout == b""


# --- which agent_id the notes name -------------------------------------------------------
#
# CPersona returns a record only to the exact agent_id it was stored under. With no id named,
# agents guessed one per session ("claude", then "default", or the project's name) and lost
# their own records between sessions, so the notes name it.


def _notes(**extra: str) -> dict:
    return {
        "session-start": _note(_run([str(HOOK), "session-start"], _payload(source="startup"), **extra), "SessionStart"),
        "compact": _note(_run([str(HOOK), "compact"], _payload(source="compact"), **extra), "SessionStart"),
        "prompt": _note(_run([str(HOOK), "prompt"], _payload(prompt=PROMPT), **extra), "UserPromptSubmit"),
    }


def test_with_nothing_set_the_notes_name_the_default_and_defer_to_the_instructions():
    notes = _notes()
    for event in ("session-start", "compact"):
        assert DEFAULT_SENTENCE in notes[event], event
    # The per-prompt note repeats on every turn, and a default there would contradict an id a
    # CLAUDE.md already names, so it names none.
    assert "agent_id" not in notes["prompt"]


def test_the_plugin_option_names_the_agent_id_in_every_note():
    notes = _notes(**{OPTION: "claude-code"})
    for event in ("session-start", "compact"):
        assert 'Use agent_id "claude-code" on every cpersona call.' in notes[event], event
        assert "unless" not in notes[event] and '"default"' not in notes[event], event
    assert '`reconstruct` tool (agent_id "claude-code") before you answer' in notes["prompt"]


def test_codex_sets_it_through_the_environment():
    notes = _notes(CPERSONA_AGENT_ID="codex")
    assert 'Use agent_id "codex" on every cpersona call.' in notes["session-start"]
    assert '`reconstruct` tool (agent_id "codex")' in notes["prompt"]


def test_the_plugin_option_wins_over_the_environment():
    notes = _notes(**{OPTION: "from-option", "CPERSONA_AGENT_ID": "from-env"})
    assert '"from-option"' in notes["session-start"] and "from-env" not in notes["session-start"]


def test_a_blank_setting_counts_as_unset():
    notes = _notes(**{OPTION: "  ", "CPERSONA_AGENT_ID": "codex"})
    assert 'Use agent_id "codex" on every cpersona call.' in notes["session-start"]
    notes = _notes(**{OPTION: "", "CPERSONA_AGENT_ID": " \t"})
    assert DEFAULT_SENTENCE in notes["session-start"]


def test_an_id_is_quoted_as_one_value_and_survives_a_cp932_console():
    notes = _notes(CPERSONA_AGENT_ID='say "hi"')
    assert 'Use agent_id "say \\"hi\\"" on every cpersona call.' in notes["session-start"]
    notes = _notes(CPERSONA_AGENT_ID="記憶")
    assert 'Use agent_id "記憶" on every cpersona call.' in notes["session-start"]


def test_the_option_is_the_one_claude_code_exports_and_has_no_default():
    """Claude Code exports userConfig key K to hooks as CLAUDE_PLUGIN_OPTION_<K uppercased>. With a
    default, it would export one even when the user set nothing, and the note could no longer
    defer to an id the user's CLAUDE.md names."""
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    options = manifest["userConfig"]
    assert set(options) == {"agent_id"}
    assert "CLAUDE_PLUGIN_OPTION_" + "agent_id".upper() == OPTION
    assert f'"{OPTION}"' in HOOK.read_text(encoding="utf-8")
    assert options["agent_id"]["type"] == "string"
    assert "default" not in options["agent_id"] and not options["agent_id"].get("required")


@pytest.mark.parametrize(
    ("event", "payload", "limit"),
    [
        ("session-start", {"source": "startup"}, 550),
        ("compact", {"source": "compact"}, 550),
        ("prompt", {"prompt": "あ" * 500}, 550),
    ],
)
def test_each_note_stays_within_the_size_the_docs_state(event, payload, limit):
    """docs/getting-started.md states what each hook adds; every reader pays it, so it is pinned."""
    run = _run([str(HOOK), event], _payload(**payload))
    note = json.loads(run.stdout.decode("utf-8"))["hookSpecificOutput"]["additionalContext"]
    assert len(note) <= limit, (event, len(note))


# --- the plugin's shape ------------------------------------------------------------------


def _hooks() -> dict:
    return json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]


def test_hooks_json_wires_each_event_to_its_note_and_nothing_else():
    hooks = _hooks()
    assert set(hooks) == {"SessionStart", "UserPromptSubmit"}, "a PreCompact hook cannot reach the agent on either host"
    wired = {}
    for event, groups in hooks.items():
        for group in groups:
            for handler in group["hooks"]:
                name = handler["command"].split("cpersona_hooks.py\" ")[1].split(" ")[0]
                wired[(event, group.get("matcher", ""))] = name
    assert wired == {
        ("SessionStart", "startup|clear"): "session-start",
        ("SessionStart", "compact"): "compact",
        ("UserPromptSubmit", ""): "prompt",
    }


def test_every_command_is_one_line_that_each_shell_reads_its_own_way():
    """The hosts pass one line to whichever shell they find: sh or Git Bash, the user's own shell
    (Codex), Windows PowerShell 5.1 (Claude Code on Windows without Git Bash), or cmd.exe (Codex on
    Windows). `a || b` is a syntax error in PowerShell before 7, so a line that is only that runs no
    hook there. In this one the text between the first two quotes that match is

    - in sh, zsh and fish a quoted word given to `set`, after which `python3 ... || python ...` runs;
    - in PowerShell the string "\\", then the commands for it, then a comment to the end of the line;
    - in cmd.exe the start of a name `set` does not find, so what follows `||` runs.

    The tests below run it. This one holds the exact text where those shells are not installed."""
    script = "/scripts/cpersona_hooks.py"
    for groups in _hooks().values():
        for group in groups:
            for handler in group["hooks"]:
                assert handler["type"] == "command"
                event = handler["command"].rsplit(" ", 1)[1]
                own = f"$env:CLAUDE_PLUGIN_ROOT{script} {event}"
                named = f'"${{CLAUDE_PLUGIN_ROOT}}{script}" {event}'
                assert handler["command"] == (
                    f'set "\\"; python {own}; if ($LASTEXITCODE -ne 0) {{ py {own} }} #\\""; '
                    f"python3 {named} || python {named}"
                )
    assert HOOK.is_file()


def test_the_plugin_bundles_no_server_and_no_executables():
    # The server is connected separately: a bundled one would rename every tool to
    # mcp__plugin_cpersona_cpersona__* and show existing users the same server twice.
    assert not (PLUGIN / ".mcp.json").exists()
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert "mcpServers" not in manifest
    # claude.ai and Cowork do not install a plugin with a top-level bin/.
    assert not (PLUGIN / "bin").exists()
    assert (PLUGIN / "skills" / "cpersona-memory" / "SKILL.md").is_file()
    assert (PLUGIN / "skills" / "cpersona-setup" / "SKILL.md").is_file()


def test_the_plugin_version_is_the_package_version():
    """plugin.json is a hand-written version surface, like server.json: a bump that misses it
    ships a plugin that hosts cache under the previous version and never offer as an update."""
    import cpersona

    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest.get("version"), "plugin.json carries no version — the comparison would pass vacuously"
    assert manifest["version"] == cpersona.__version__, (manifest["version"], cpersona.__version__)
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    # The manifest's version wins over an entry's, so a second copy in the marketplace could only go stale.
    assert all("version" not in entry for entry in market["plugins"])


def test_the_marketplace_lists_the_plugin_by_the_manifest_name():
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    (entry,) = market["plugins"]
    assert entry["source"] == "./plugin" and (ROOT / entry["source"]).resolve() == PLUGIN
    assert entry["name"] == manifest["name"] == "cpersona"


# --- the commands, through a shell -------------------------------------------------------


def _bash() -> str | None:
    return shutil.which("bash")


def _command(event: str, matcher: str = "") -> str:
    for group in _hooks()[event]:
        if group.get("matcher", "") == matcher:
            return group["hooks"][0]["command"]
    raise AssertionError((event, matcher))


@pytest.mark.skipif(_bash() is None, reason="no bash on this runner")
def test_the_command_runs_through_a_shell_with_the_plugin_root_set():
    run = subprocess.run(
        [_bash(), "-c", _command("UserPromptSubmit")],
        input=_payload(prompt=PROMPT),
        capture_output=True,
        env=_env(CLAUDE_PLUGIN_ROOT=PLUGIN.as_posix()),
        timeout=30,
    )
    assert f'(suggested: "{PROMPT}")' in _note(run, "UserPromptSubmit")


@pytest.mark.skipif(sys.platform == "win32" or _bash() is None, reason="needs a POSIX PATH to stage")
def test_the_command_falls_back_to_python_when_python3_is_missing(tmp_path):
    # Windows installs from python.org provide `python` and no `python3`; macOS provides
    # `python3` and often no `python`. A PATH with only `python` must still get the note.
    (tmp_path / "python").symlink_to(sys.executable)
    run = subprocess.run(
        [_bash(), "-c", _command("SessionStart", "startup|clear")],
        input=_payload(source="startup"),
        capture_output=True,
        env=_env(CLAUDE_PLUGIN_ROOT=PLUGIN.as_posix(), PATH=str(tmp_path)),
        timeout=30,
    )
    _note(run, "SessionStart")
    assert shutil.which("python3", path=str(tmp_path)) is None


def _given_root(command: str, root: Path) -> str:
    """The line as a host passes it on: both put the plugin's folder in place of the variable."""
    return command.replace("${CLAUDE_PLUGIN_ROOT}", str(root))


@pytest.fixture
def awkward_root(tmp_path) -> Path:
    """The plugin in a folder whose name a shell can break on: a user's name often is one."""
    root = tmp_path / "o'brien & co" / "plugin"
    shutil.copytree(PLUGIN / "scripts", root / "scripts")
    return root


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells; Git Bash is run above")
@pytest.mark.parametrize("shell", ["sh", "bash", "dash", "zsh", "ksh", "fish"])
def test_the_command_runs_in_the_shell_a_user_has(shell, awkward_root):
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell} on this runner")
    run = subprocess.run(
        [shell, "-c", _given_root(_command("UserPromptSubmit"), awkward_root)],
        input=_payload(prompt=PROMPT),
        capture_output=True,
        env=_env(CLAUDE_PLUGIN_ROOT=str(awkward_root)),
        timeout=30,
    )
    assert f'(suggested: "{PROMPT}")' in _note(run, "UserPromptSubmit")
    # fish says that the word is no name for a variable, and goes on.
    assert run.stderr == b"" or shell == "fish", run.stderr


def _windows_powershell(command: str, **extra: str) -> subprocess.CompletedProcess:
    # Encoded, so that no quoting of the test's own changes what the shell reads.
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        input=_payload(prompt=PROMPT),
        capture_output=True,
        env=_env(**extra),
        timeout=60,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell is part of Windows")
def test_the_command_runs_in_windows_powershell(awkward_root):
    root = str(awkward_root)
    run = _windows_powershell(_given_root(_command("UserPromptSubmit"), awkward_root), CLAUDE_PLUGIN_ROOT=root)
    assert f'(suggested: "{PROMPT}")' in _note(run, "UserPromptSubmit")
    # The shell above is one that refuses `||`: under a newer one this test would prove nothing.
    refused = _windows_powershell("python --version || python --version")
    assert refused.returncode != 0 and not refused.stdout.strip()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell is part of Windows")
@pytest.mark.parametrize("python", ["absent", "store"])
def test_in_windows_powershell_the_launcher_stands_in_for_python(python, awkward_root, tmp_path):
    # An installer that was not asked to change PATH leaves only `py`. Windows itself puts a
    # `python` on PATH that names the Microsoft Store and fails.
    (tmp_path / "py.cmd").write_text(f'@"{sys.executable}" %*\n', encoding="utf-8")
    if python == "store":
        (tmp_path / "python.cmd").write_text("@echo Python was not found 1>&2\n@exit /b 9009\n", encoding="utf-8")
    system = Path(os.environ["SystemRoot"]) / "System32"
    run = _windows_powershell(
        _given_root(_command("UserPromptSubmit"), awkward_root),
        CLAUDE_PLUGIN_ROOT=str(awkward_root),
        PATH=os.pathsep.join([str(tmp_path), str(system), str(system / "WindowsPowerShell" / "v1.0")]),
    )
    assert f'(suggested: "{PROMPT}")' in _note(run, "UserPromptSubmit")


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe is part of Windows")
def test_the_command_runs_in_cmd(awkward_root):
    line = _given_root(_command("UserPromptSubmit"), awkward_root)
    run = subprocess.run(
        f'cmd.exe /C "{line}"',  # as Codex passes it: in one more pair of quotes, nothing escaped
        input=_payload(prompt=PROMPT),
        capture_output=True,
        env=_env(CLAUDE_PLUGIN_ROOT=str(awkward_root)),
        timeout=30,
    )
    assert f'(suggested: "{PROMPT}")' in _note(run, "UserPromptSubmit")


# --- the same hooks through `cpersona hook` ----------------------------------------------
# A desktop install puts no Python on PATH, so the host cannot run the script itself. The
# package's command runs the plugin's own file (the wheel carries a copy made from it), so
# a host that calls `cpersona hook <event>` gets exactly what the script gives.


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("session-start", {"source": "startup"}),
        ("session-start", {"source": "resume"}),
        ("compact", {"source": "compact"}),
        ("prompt", {"prompt": PROMPT}),
        ("prompt", {"prompt": "/help"}),
    ],
)
def test_the_command_answers_each_event_as_the_script_does(event, fields):
    script = _run([str(HOOK), event], _payload(**fields))
    command = _run(["-m", "cpersona", "hook", event], _payload(**fields))
    assert command.returncode == script.returncode == 0, command.stderr
    assert command.stdout == script.stdout
    # The cases that add a note do add one, so the equality is not two empty outputs.
    assert bool(script.stdout) == (fields.get("source") in ("startup", "compact") or fields.get("prompt") == PROMPT)


def test_the_command_with_no_script_adds_nothing_and_does_not_block(monkeypatch, tmp_path, capsys):
    from cpersona import entry

    monkeypatch.setattr(entry, "HOOK_SCRIPTS", (tmp_path / "a.py", tmp_path / "b.py"))
    assert entry._hook_command(["prompt"]) == 0
    out = capsys.readouterr()
    assert out.out == "" and "not installed" in out.err


def test_the_packaged_copy_is_run_before_the_checkout_s(monkeypatch, tmp_path):
    from cpersona import entry

    packaged, checkout = tmp_path / "packaged.py", tmp_path / "checkout.py"
    packaged.write_text("def main(argv):\n    return 11 if argv[1:] == ['prompt'] else 12\n", encoding="utf-8")
    checkout.write_text("def main(argv):\n    return 21\n", encoding="utf-8")
    monkeypatch.setattr(entry, "HOOK_SCRIPTS", (packaged, checkout))
    assert entry._hook_command(["prompt"]) == 11
    packaged.unlink()
    assert entry._hook_command(["prompt"]) == 21


def test_the_wheel_carries_the_script_where_the_command_looks():
    import tomllib

    from cpersona import entry

    build = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"]
    target = build["wheel"]["force-include"]["plugin/scripts/cpersona_hooks.py"]
    assert (ROOT / target).parent == entry.HOOK_SCRIPTS[0].parent and Path(target).name == entry.HOOK_SCRIPTS[0].name
    assert entry.HOOK_SCRIPTS[1] == HOOK
    assert "/plugin/scripts/cpersona_hooks.py" in build["sdist"]["include"]


def test_the_image_build_admits_and_copies_what_the_sdist_declares():
    # The image builds the wheel from an allowlisted context; a file the wheel
    # force-includes but the allowlist leaves out fails the build ("metadata-generation-failed").
    import tomllib

    sdist = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"]["sdist"]
    declared = {entry.strip("/") for entry in sdist["include"]}
    admitted = {
        line[1:].strip().rstrip("/")
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.startswith("!")
    }
    assert admitted == declared
    copied = set()
    for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words[:1] == ["COPY"] and not any(w.startswith("--from") for w in words):
            copied.update(w.rstrip("/") for w in words[1:-1])
    assert declared <= copied, declared - copied

