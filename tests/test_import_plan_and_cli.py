"""What a rebuild would change, the report's numbers, and the ``cpersona import`` command."""

import json
import os
import stat
import sys

import pytest

from cpersona import entry
from cpersona.importer import cli, markdown_tree, plan
from cpersona.importer.records import FORMAT, MODE_INDEX, Record, Run, content_hash

_RUN = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07")


def _record(key, text, ref=None):
    return Record(id=key, ref=ref or f"{key}.md", text=text, content_hash=content_hash(text))


def _earlier(*records):
    lines = [json.dumps(_RUN.header())] + [json.dumps(record.to_json(_RUN)) for record in records]
    return plan.read_records("\n".join(lines) + "\n")


def test_a_rebuild_sorts_records_into_add_update_delete_and_unchanged():
    before = _earlier(_record("a", "same"), _record("b", "old text"), _record("c", "dropped"))
    now = [_record("a", "same"), _record("b", "new text"), _record("d", "brand new")]
    changes = plan.compare(before, now)
    assert (changes.unchanged, changes.update, changes.add, changes.delete) == (["a"], ["b"], ["d"], ["c"])
    assert changes.moved == []
    assert changes.to_json() == {"add": ["d"], "update": ["b"], "unchanged": 1, "delete": ["c"], "moved": []}


def test_a_record_whose_text_is_unchanged_but_whose_place_changed_keeps_its_id():
    before = _earlier(_record("old-name", "the same memory"), _record("other", "stays"))
    now = [_record("new-name", "the same memory", ref="new-name.md"), _record("other", "stays")]
    changes = plan.compare(before, now)
    assert changes.moved == [("old-name", "new-name.md")]
    assert (changes.add, changes.delete, changes.unchanged) == ([], [], ["other"])


def test_a_move_is_not_claimed_when_the_text_does_not_single_out_one_record():
    before = _earlier(_record("a1", "twin"), _record("a2", "twin"))
    now = [_record("b1", "twin"), _record("b2", "twin")]
    changes = plan.compare(before, now)
    assert changes.moved == []
    assert (changes.add, changes.delete) == (["b1", "b2"], ["a1", "a2"])
    one_to_two = plan.compare(_earlier(_record("a1", "twin")), [_record("b1", "twin"), _record("b2", "twin")])
    assert one_to_two.moved == [] and one_to_two.delete == ["a1"]
    two_to_one = plan.compare(_earlier(_record("a1", "twin"), _record("a2", "twin")), [_record("b1", "twin")])
    assert two_to_one.moved == [] and two_to_one.add == ["b1"] and two_to_one.delete == ["a1", "a2"]


def test_a_new_place_under_the_same_id_is_an_update():
    before = _earlier(_record("K1", "text", ref="old/place.md"))
    assert plan.compare(before, [_record("K1", "text", ref="new/place.md")]).update == ["K1"]


def test_an_earlier_file_of_another_format_is_refused():
    good = json.dumps(_RUN.header())
    assert plan.read_records(good + "\n") == {}
    for text, said in (
        (json.dumps({**_RUN.header(), "format": "something-else"}), "format"),
        (json.dumps({**_RUN.header(), "version": 2}), "version 2"),
        ("not json at all", "not a records file"),
        ("", "format"),
    ):
        with pytest.raises(plan.FormatError, match=said):
            plan.read_records(text)


def test_the_length_cap_is_measured_on_what_would_be_stored():
    tree = markdown_tree.Tree(records=[_record("fits", "x" * 10), _record("over", "x" * 11)])
    line = len(_RUN.provenance_line(tree.records[0])) + 1  # the provenance line and its newline
    report = plan.build_report(tree, _RUN, length_cap=line + 10)
    assert report["over_length_cap"] == {"cap": line + 10, "refs": ["over.md"]}


def test_the_report_counts_links_and_names_the_run():
    tree = markdown_tree.Tree(records=[_record("a", "x"), _record("b", "y")], files_read=2)
    tree.records[0].links = [plan_link("b", "b"), plan_link("gone", None)]
    report = plan.build_report(tree, _RUN, length_cap=100)
    assert report["links"] == {"found": 2, "to_a_record_in_this_run": 1}
    assert (report["format"], report["batch"], report["mode"]) == (FORMAT, "notes-2026-12-07", "index")
    assert report["changes"] is None and report["index"] is None


def plan_link(target, target_id):
    from cpersona.importer.records import Link

    return Link(target, target_id)


_NOTE = "---\nname: Run the tests\nmetadata:\n  type: feedback\n  modified: 2026-11-07T01:02:03Z\n---\nRun them.\n"


def _folder(tmp_path):
    root = tmp_path / "memory"
    root.mkdir()
    (root / "MEMORY.md").write_text("- [Run the tests](feedback-tests.md) — always\n", encoding="utf-8")
    (root / "feedback-tests.md").write_text(_NOTE, encoding="utf-8")
    (root / "feedback-odd.md").write_text("x\n</assistant>\n", encoding="utf-8")
    return root


def _listing(root):
    return sorted((path.name, path.read_bytes()) for path in root.iterdir())


def test_the_command_reports_and_writes_nothing(tmp_path, capsys):
    root = _folder(tmp_path)
    before = _listing(root)
    assert cli.main([str(root), "--profile", "claude-code-auto-memory", "--date", "2026-12-07"]) == 0
    out = capsys.readouterr().out
    assert "files read: 2" in out and "records: 2" in out
    assert "would be written: 1" in out and "held back: 1" in out
    assert "feedback-odd.md:2  system-markup  </assistant>" in out
    assert "timestamp: 1 carried of 1 in the source" in out
    assert "MEMORY.md: 1 entries, 0 name a file that was not read, 1 files read are not listed" in out
    assert out.rstrip().endswith("Nothing was written to CPersona: this command reads the source and reports.")
    assert _listing(root) == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["memory"]


def test_out_keeps_the_records_in_a_file_only_its_owner_can_read(tmp_path, capsys):
    root = _folder(tmp_path)
    out = tmp_path / "records.jsonl"
    args = [str(root), "--profile", "claude-code-auto-memory", "--date", "2026-12-07", "--mode", "import"]
    assert cli.main([*args, "--out", str(out), "--json"]) == 0
    header, *rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert (header["format"], header["version"], header["mode"], header["date"]) == (FORMAT, 1, "import", "2026-12-07")
    assert [row["id"] for row in rows] == ["memory-index:feedback-odd", "memory-index:feedback-tests"]
    kept = rows[1]
    assert kept["provenance_line"] == "[feedback-tests] (imported from Claude Code auto-memory, 2026-12-07)"
    assert kept["text"] == _NOTE.strip() and kept["timestamp"] == "2026-11-07T01:02:03+00:00"
    assert kept["metadata"]["imported_from"]["batch"] == "claude-code-auto-memory-2026-12-07"
    assert rows[0]["held"] == [{"line": 2, "reason": "system-markup", "detail": "</assistant>"}]
    if os.name == "posix":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    report = json.loads(capsys.readouterr().out)
    assert (report["records"], report["would_write"], report["written"]) == (2, 1, 0)


def test_previous_reports_what_changed_since_an_earlier_run(tmp_path, capsys):
    root = _folder(tmp_path)
    out = tmp_path / "first.jsonl"
    base = [str(root), "--profile", "claude-code-auto-memory", "--date", "2026-12-07"]
    assert cli.main([*base, "--out", str(out)]) == 0
    (root / "feedback-tests.md").rename(root / "feedback-testing.md")
    (root / "feedback-new.md").write_text("a new one\n", encoding="utf-8")
    (root / "feedback-odd.md").write_text("changed\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main([*base, "--previous", str(out), "--json"]) == 0
    changes = json.loads(capsys.readouterr().out)["changes"]
    assert changes == {
        "add": ["memory-index:feedback-new"],
        "update": ["memory-index:feedback-odd"],
        "unchanged": 0,
        "delete": [],
        "moved": [{"id": "memory-index:feedback-tests", "ref": "feedback-testing.md"}],
    }


def test_an_earlier_run_that_held_no_records_still_gets_a_comparison(tmp_path, capsys):
    root = _folder(tmp_path)
    empty = tmp_path / "empty.jsonl"
    empty.write_text(json.dumps(_RUN.header()) + "\n", encoding="utf-8")
    assert cli.main([str(root), "--profile", "claude-code-auto-memory", "--previous", str(empty), "--json"]) == 0
    changes = json.loads(capsys.readouterr().out)["changes"]
    assert changes["add"] == ["memory-index:feedback-odd", "memory-index:feedback-tests"]


def test_what_the_command_cannot_use_ends_it_with_a_reason(tmp_path, capsys):
    root = _folder(tmp_path)
    not_records = tmp_path / "notes.txt"
    not_records.write_text("hello", encoding="utf-8")
    for args, said in (
        ([str(tmp_path / "missing"), "--profile", "claude-code-auto-memory"], "is not a folder"),
        ([str(root), "--profile", "claude-code-auto-memory", "--date", "07/12/2026"], "YYYY-MM-DD"),
        ([str(root), "--profile", "nope"], "claude-code-auto-memory"),
        ([str(root), "--profile", "claude-code-auto-memory", "--previous", str(not_records)], "not a records file"),
        ([str(root), "--profile", "claude-code-auto-memory", "--previous", str(tmp_path / "none")], "none"),
    ):
        assert cli.main(args) == 2
        captured = capsys.readouterr()
        assert said in captured.err and captured.out == ""


def test_the_cpersona_command_reaches_it_without_loading_the_server(tmp_path, capsys, monkeypatch):
    root = _folder(tmp_path)
    monkeypatch.setattr(sys, "argv", ["cpersona", "import", str(root), "--profile", "claude-code-auto-memory"])
    loaded_before = "cpersona.server" in sys.modules
    with pytest.raises(SystemExit) as stopped:
        entry.run()
    assert stopped.value.code == 0
    assert "records: 2" in capsys.readouterr().out
    assert ("cpersona.server" in sys.modules) == loaded_before


@pytest.mark.skipif(sys.platform == "win32", reason="how a process ends on an interrupt is checked on POSIX")
def test_an_interrupted_import_ends_as_an_interrupted_program_and_shows_no_traceback():
    """A shell loop goes on to the next folder unless the command ends by the interrupt itself."""
    import signal
    import subprocess

    program = (
        "import sys\n"
        "import cpersona.importer.cli as cli\n"
        "def stopped(argv):\n"
        "    print('what the run did')\n"
        "    raise KeyboardInterrupt\n"
        "cli.main = stopped\n"
        "sys.argv = ['cpersona', 'import', 'folder']\n"
        "from cpersona import entry\n"
        "entry.run()\n"
    )
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=60)
    assert done.returncode == -signal.SIGINT
    assert done.stdout == "what the run did\n"
    assert done.stderr.strip() == "KeyboardInterrupt"
