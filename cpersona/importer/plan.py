"""What a run would change, and the report of what it read.

A conversion is trusted by its numbers: how much was read, how much of each
field came across, what was left out and why. The report carries those for
every run, and when an earlier run's records are given it also says what a
rebuild would add, update, move and delete.
"""

from __future__ import annotations

import json
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

from cpersona.importer.markdown_tree import Tree
from cpersona.importer.records import FORMAT, FORMAT_VERSION, Record, Run


class FormatError(ValueError):
    """A records file is not one this version reads."""


@dataclass
class Changes:
    """A rebuild against an earlier run, in the ids the store already holds."""

    add: list[str] = field(default_factory=list)
    update: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    delete: list[str] = field(default_factory=list)
    # (old id, new ref): the same text under a new name. A row belongs to a place,
    # so this is a record that is gone and a record that is new; the pair is
    # reported so that a person can see it is one memory that was renamed.
    moved: list[tuple[str, str]] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "add": self.add,
            "update": self.update,
            "unchanged": len(self.unchanged),
            "delete": self.delete,
            "moved": [{"id": kept, "ref": ref} for kept, ref in self.moved],
        }


def read_records(text: str) -> dict[str, dict]:
    """The records of an earlier run's file, by id."""
    return read_file(text)[1]


#: What every line of a records file says, as text.
_LINE_TEXTS = ("id", "ref", "content_hash", "text", "provenance_line")


def read_file(text: str) -> tuple[dict, dict[str, dict]]:
    """An earlier run's file: its first line, and its records by id."""
    lines = [line for line in text.split("\n") if line.strip()]
    try:
        header = json.loads(lines[0]) if lines else {}
        rows = [json.loads(line) for line in lines[1:]]
    except ValueError as error:
        raise FormatError(f"not a records file: {error}") from None
    if not isinstance(header, dict):
        raise FormatError("not a records file: the first line is not an object")
    if header.get("format") != FORMAT:
        raise FormatError(f"not a records file: the first line does not say format {FORMAT!r}")
    if header.get("version") != FORMAT_VERSION:
        raise FormatError(
            f"records format version {header.get('version')!r}; this version reads {FORMAT_VERSION}"
        )
    by_id: dict[str, dict] = {}
    for at, row in enumerate(rows, start=2):
        # A row is acted on (its row of the store is read, written over, deleted),
        # so a line that was cut or edited by hand ends the run here.
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) for key in _LINE_TEXTS):
            raise FormatError(f"not a records file: line {at} is not a record ({', '.join(_LINE_TEXTS)})")
        row_id = row.get("row_id")
        if row_id is not None and (not isinstance(row_id, int) or isinstance(row_id, bool)):
            raise FormatError(f"not a records file: line {at} names a row that is not a number")
        if row["id"] in by_id:
            raise FormatError(f"not a records file: line {at} repeats the id {row['id']}")
        by_id[row["id"]] = row
    return header, by_id


def compare(previous: dict[str, dict], current: list[Record]) -> Changes:
    """What a rebuild does to the rows an earlier run wrote.

    A record that is gone and one that is new are the same memory moved when
    their text is identical. That holds only while the text identifies one
    record on each side: two gone records with the same text cannot be told
    apart, so they are deleted and added as written. What a move does to the row
    depends on the mode (``cpersona.importer.write``): where the source stays
    the original, the row under the old id is deleted and one is added under the
    new; after an import the row stays as it is.
    """
    changes = Changes()
    now = {record.id: record for record in current}
    gone = [row for key, row in previous.items() if key not in now]
    new = [record for record in current if record.id not in previous]
    gone_hashes = Counter(row["content_hash"] for row in gone)
    new_hashes = Counter(record.content_hash for record in new)
    gone_by_hash = {row["content_hash"]: row for row in gone}
    moved_from: set[str] = set()
    for record in current:
        before = previous.get(record.id)
        if before is not None:
            same = before["content_hash"] == record.content_hash and before["ref"] == record.ref
            (changes.unchanged if same else changes.update).append(record.id)
            continue
        digest = record.content_hash
        if gone_hashes[digest] == 1 and new_hashes[digest] == 1:
            kept = gone_by_hash[digest]["id"]
            moved_from.add(kept)
            changes.moved.append((kept, record.ref))
        else:
            changes.add.append(record.id)
    changes.delete = [row["id"] for row in gone if row["id"] not in moved_from]
    return changes


def build_report(
    tree: Tree, run: Run, *, length_cap: int, changes: Changes | None = None, write: dict | None = None
) -> dict:
    """``write`` is what a write did (``write.Outcome.to_json()`` with the store
    and the agent it was for), or None when the run only read."""
    records = tree.records
    held = [record for record in records if record.held]
    carried = {
        "timestamp": sum(1 for record in records if record.timestamp),
        "category": sum(1 for record in records if record.category),
        "title": sum(1 for record in records if record.title),
        "summary": sum(1 for record in records if record.summary),
    }
    links = [link for record in records for link in record.links]
    return {
        **run.header(),
        "files_read": tree.files_read,
        "records": len(records),
        "would_write": len(records) - len(held),
        "written": 0 if write is None or write["dry_run"] else write["added"] + write["rewritten"],
        "held_back": [
            {"id": record.id, "ref": record.ref, "lines": [finding.to_json() for finding in record.held]}
            for record in held
        ],
        "skipped": tree.skipped,
        "fields": {
            name: {"in_source": tree.in_source.get(name, 0), "carried": carried[name]}
            for name in sorted(tree.in_source)
        },
        "without_time": sum(1 for record in records if not record.timestamp),
        "links": {"found": len(links), "to_a_record_in_this_run": sum(1 for link in links if link.target_id)},
        "frontmatter_partly_read": tree.frontmatter_partial,
        "over_length_cap": {
            "cap": length_cap,
            "refs": [record.ref for record in records if len(run.content(record)) > length_cap],
        },
        "index": tree.index.to_json() if tree.index else None,
        "changes": changes.to_json() if changes else None,
        "write": write,
    }


# bug-1012: names and text from the source folder reach a terminal. Controls
# (C0, DEL, C1) and bidirectional controls in them are shown escaped, so a
# file cannot move the cursor, rewrite a line of the report or reorder it.
# So are lone surrogates: a byte of a file name that is not UTF-8 arrives as
# one, and an output that writes it back as the byte would send a raw C1
# control.
_BIDI = {0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)}


def _unsafe(char: str) -> bool:
    return unicodedata.category(char) in ("Cc", "Cs") or ord(char) in _BIDI


def _shown(text: str) -> str:
    return "".join(char.encode("unicode_escape").decode("ascii") if _unsafe(char) else char for char in text)


def terminal_json(value) -> str:
    """``value`` as the JSON the command prints, safe to show on a terminal.

    bug-1067: ``--json`` printed the report with ``ensure_ascii=False``, which
    escapes C0 but writes DEL, C1 and the bidirectional controls from the
    source's names and text as they are, so the JSON reached the terminal with
    the characters bug-1012 escapes in the plain report. They are written as
    ``\\uXXXX`` here, which a JSON reader takes back as the same character, and
    every other character, Japanese and emoji included, stays readable. The
    characters escaped are all in the Basic Multilingual Plane, and none can
    stand outside a string in JSON, so replacing them in the serialised text
    changes no value. The one exception is the newline: json.dumps escapes every
    C0 character inside a string, so a raw newline is always the indentation's,
    and it is kept.
    """
    text = json.dumps(value, ensure_ascii=False, indent=1)
    return "".join(f"\\u{ord(char):04x}" if char != "\n" and _unsafe(char) else char for char in text)


def _listed(items: list[str], limit: int = 5) -> str:
    shown = ", ".join(_shown(item) for item in items[:limit])
    return shown + (f", and {len(items) - limit} more" if len(items) > limit else "")


def render(report: dict) -> str:
    """The report as the lines a person reads."""
    out = [
        f"{report['source']} ({report['mode']}, profile {report['profile']} v{report['profile_version']})",
        f"  files read: {report['files_read']}",
        f"  records: {report['records']}",
        f"  would be written: {report['would_write']}",
        f"  held back: {len(report['held_back'])}",
    ]
    for item in report["held_back"]:
        for line in item["lines"]:
            out.append(f"    {_shown(item['ref'])}:{line['line']}  {line['reason']}  {_shown(line['detail'])}")
    out.append(f"  skipped: {len(report['skipped'])}")
    for item in report["skipped"]:
        out.append(f"    {_shown(item['ref'])}  {_shown(item['reason'])}")
    for name, counts in report["fields"].items():
        out.append(f"  {name}: {counts['carried']} carried of {counts['in_source']} in the source")
    out.append(f"  records without a time: {report['without_time']}")
    links = report["links"]
    out.append(f"  links: {links['found']} found, {links['to_a_record_in_this_run']} to a record in this run")
    if report["frontmatter_partly_read"]:
        out.append(f"  frontmatter partly read: {_listed(report['frontmatter_partly_read'])}")
    over = report["over_length_cap"]
    if over["refs"]:
        out.append(
            f"  longer than the store keeps ({over['cap']} characters, the end would be cut): {_listed(over['refs'])}"
        )
    index = report["index"]
    if index:
        out.append(
            f"  {index['file']}: {index['entries']} entries, {len(index['without_file'])} name a file "
            f"that was not read, {len(index['not_listed'])} files read are not listed"
        )
    changes = report["changes"]
    if changes:
        out.append(
            f"  against the earlier run: {len(changes['add'])} to add, {len(changes['update'])} to update, "
            f"{len(changes['moved'])} moved, {len(changes['delete'])} to delete, {changes['unchanged']} unchanged"
        )
        if changes["moved"]:
            out.append(
                "  a moved file is the same text under a new name. A row belongs to a name: where the files stay "
                "the original, the old row is deleted and one is added; after an import nothing is written"
            )
    out.extend(render_write(report["write"]))
    return "\n".join(out)


def render_write(write: dict | None) -> list[str]:
    """What a write did, as the last lines of a report."""
    if write is None:
        return ["Nothing was written to CPersona: this command reads the source and reports."]
    would = "would be " if write["dry_run"] else ""
    out = [
        f"  {would}written to {_shown(write['store'])} for agent {_shown(write['agent'])}: "
        f"{write['added']} added, {write['rewritten']} rewritten, {write['deleted']} deleted, "
        f"{write['already_there']} already there"
    ]
    if write["left_changed"] or write["left_gone"]:
        out.append(
            f"  left as the store has them, which is the original after an import: {write['left_changed']} changed "
            f"in the source since, {write['left_gone']} gone from it"
        )
    if write["refused"]:
        out.append(f"  not done: {len(write['refused'])}")
        for item in write["refused"]:
            out.append(f"    {_shown(item['ref'])}  {item['op']}  {_shown(item['why'])}")
    if write["stopped"]:
        out.append(f"  stopped before the end: {_shown(write['stopped'])}")
    if write.get("unkept"):
        out.append(
            "  no records file was kept (--out): a later run cannot tell what has left the source, "
            "and finds these rows again only by asking the store"
        )
    if write["dry_run"]:
        out.append("Nothing was written to CPersona: --dry-run asks the store what a write would do.")
    return out
