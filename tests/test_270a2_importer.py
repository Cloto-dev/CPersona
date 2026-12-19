"""2.7.0a2: what the import report prints from the source folder cannot drive the terminal."""

import io
import json
import unicodedata

from cpersona.importer import cli, markdown_tree, plan
from cpersona.importer.records import MODE_INDEX, Finding, Record, Run, content_hash

ESC = chr(0x1B)
BEL = chr(0x07)
DEL = chr(0x7F)
CSI = chr(0x9B)  # the one-character form of ESC [
RLO = chr(0x202E)  # right-to-left override
LRI = chr(0x2066)  # left-to-right isolate
# Taken from the Unicode data, not copied from the code under test: the
# controls (C0, DEL, C1), and the bidirectional controls, which are the
# explicit embeddings, overrides and isolates and the three marks.
_CONTROLS = {code for code in range(0x110000) if unicodedata.category(chr(code)) == "Cc"}
_BIDI = {
    code
    for code in range(0x110000)
    if unicodedata.bidirectional(chr(code)) in {"LRE", "RLE", "PDF", "LRO", "RLO", "LRI", "RLI", "FSI", "PDI"}
} | {ord(unicodedata.lookup(name)) for name in ("ARABIC LETTER MARK", "LEFT-TO-RIGHT MARK", "RIGHT-TO-LEFT MARK")}

_RUN = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-09")


def _acted_on(text):
    """The characters of ``text`` a terminal acts on instead of drawing, line breaks aside.

    A lone surrogate counts too: it stands for a byte that is not UTF-8, which
    an output that writes it back sends to the terminal as that raw byte.
    """
    return sorted(
        {
            f"U+{ord(char):04X}"
            for char in text
            if char != "\n" and (ord(char) in _CONTROLS or ord(char) in _BIDI or unicodedata.category(char) == "Cs")
        }
    )


def _record(ref, text="x", held=()):
    return Record(id=ref, ref=ref, text=text, content_hash=content_hash(text), held=list(held))


def test_bug_1012_every_string_from_the_source_is_shown_escaped():
    held = _record(f"title{ESC}]0;t{BEL}.md", held=[Finding(2, "system-markup", f"<system {ESC}[1A{ESC}[2K>")])
    long = _record(f"long{DEL}{chr(0)}{LRI}.md", text="y" * 200)
    tree = markdown_tree.Tree(
        records=[held, long],
        files_read=3,
        skipped=[{"ref": f"gone{CSI}2J.md\n  held back: 0", "reason": f"same id as an earlier record (k{ESC}[8m)"}],
        frontmatter_partial=[f"partly{RLO}dm.md"],
    )
    out = plan.render(plan.build_report(tree, _RUN, length_cap=100))
    assert _acted_on(out) == []
    lines = out.split("\n")
    # Shown, not dropped: the owner still sees what the source holds.
    assert r"    title\x1b]0;t\x07.md:2  system-markup  <system \x1b[1A\x1b[2K>" in lines
    assert r"    gone\x9b2J.md\n  held back: 0  same id as an earlier record (k\x1b[8m)" in lines
    assert r"  frontmatter partly read: partly\u202edm.md" in lines
    assert r"  longer than the store keeps (100 characters, the end would be cut): long\x7f\x00\u2066.md" in lines
    # A line break in a name does not start a line of its own.
    assert [line for line in lines if line.startswith("  held back:")] == ["  held back: 1"]


def test_bug_1012_file_names_and_matched_markup_reach_the_terminal_escaped(tmp_path, capsys):
    root = tmp_path / "memory"
    root.mkdir()
    (root / "note.md").write_text(f"x\n<system {ESC}[1A{ESC}[2K>\n", encoding="utf-8")
    empty = f"empty{ESC}[31m{RLO}.md"
    (root / empty).write_text("", encoding="utf-8")
    args = [str(root), "--profile", "claude-code-auto-memory", "--date", "2026-12-09"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert _acted_on(out) == []
    lines = out.split("\n")
    assert r"    note.md:2  system-markup  <system \x1b[1A\x1b[2K>" in lines
    assert r"    empty\x1b[31m\u202e.md  empty" in lines
    # --json is read by programs and stays as it was: the exact strings, which
    # json.dumps writes with its own escapes for the C0 controls.
    assert cli.main([*args, "--json"]) == 0
    printed = capsys.readouterr().out
    assert ESC not in printed
    report = json.loads(printed)
    assert report["skipped"] == [{"ref": empty, "reason": "empty"}]
    assert report["held_back"][0]["lines"][0]["detail"] == f"<system {ESC}[1A{ESC}[2K>"


def test_bug_1012_every_control_and_bidi_character_is_escaped_in_every_listed_ref():
    every = "".join(map(chr, sorted(_CONTROLS | _BIDI)))
    assert len(_CONTROLS) == 65 and len(_BIDI) == 12  # C0, DEL and C1; the bidi controls
    names = ["plain.md", f"all{every}.md"]  # the second of a list is shown escaped too
    tree = markdown_tree.Tree(
        records=[_record(name, text="y" * 200) for name in names], files_read=2, frontmatter_partial=names
    )
    out = plan.render(plan.build_report(tree, _RUN, length_cap=100))
    assert _acted_on(out) == []
    lines = out.split("\n")
    for label in ("frontmatter partly read: ", "longer than the store keeps (100 characters, the end would be cut): "):
        (listed,) = [line.removeprefix("  " + label) for line in lines if line.startswith("  " + label)]
        # Shown, not dropped: the escapes read back as the names in the folder.
        assert [item.encode("ascii").decode("unicode_escape") for item in listed.split(", ")] == names


def test_bug_1012_a_file_name_byte_that_is_not_utf8_is_shown_escaped():
    # A POSIX file name with the byte 0x9B (the 8-bit form of ESC [) reaches
    # Python as os.fsdecode gives it: the byte kept as a lone surrogate.
    name = b"gone\x9b2J.md".decode("utf-8", "surrogateescape")
    tree = markdown_tree.Tree(records=[], files_read=0, skipped=[{"ref": name, "reason": "not UTF-8 text"}])
    out = plan.render(plan.build_report(tree, _RUN, length_cap=100))
    assert _acted_on(out) == []
    assert r"    gone\udc9b2J.md  not UTF-8 text" in out.split("\n")
    # Stdout under the C or POSIX locale writes surrogates back as their bytes.
    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="surrogateescape")
    stream.write(out)
    stream.flush()
    assert b"\x9b" not in stream.buffer.getvalue()


def test_bug_1067_the_json_report_escapes_what_the_plain_report_escapes(tmp_path, capsys):
    root = tmp_path / "memory"
    root.mkdir()
    names = [f"c1{CSI}2J.md", f"del{DEL}.md", f"rlo{RLO}gpj.md", f"lri{LRI}.md", "日本語のメモ.md"]
    for name in names:
        (root / name).write_text("", encoding="utf-8")
    args = [str(root), "--profile", "claude-code-auto-memory", "--date", "2026-12-19", "--json"]
    assert cli.main(args) == 0
    printed = capsys.readouterr().out
    assert _acted_on(printed) == [], "the JSON report sends the terminal a character it acts on"
    # Escaped, not dropped: a program reading the JSON gets the exact names back,
    # and a name a person can read is printed as it is.
    report = json.loads(printed)
    assert sorted(item["ref"] for item in report["skipped"]) == sorted(names)
    assert "日本語のメモ.md" in printed and r"rlo\u202egpj.md" in printed


def test_bug_1067_terminal_json_changes_no_value():
    surrogate = b"gone\x9b2J".decode("utf-8", "surrogateescape")
    value = {"a": [f"{CSI}x{DEL}", f"{RLO}{LRI}", surrogate, "日本語 🙂", "tab\tline\n"], f"k{RLO}": 1}
    out = plan.terminal_json(value)
    assert _acted_on(out) == []
    assert json.loads(out) == value
    assert out.count("\n") == json.dumps(value, ensure_ascii=False, indent=1).count("\n")


def test_bug_1067_terminal_json_keeps_the_layout_the_command_printed_before():
    # Scripts read --json; escaping must not change its one-space indentation.
    value = {"source": "memory", "skipped": [{"ref": "日本語のメモ.md", "n": 1}]}
    out = plan.terminal_json(value)
    assert out == json.dumps(value, ensure_ascii=False, indent=1)
    assert plan.terminal_json({"a": [1]}) == '{\n "a": [\n  1\n ]\n}'
