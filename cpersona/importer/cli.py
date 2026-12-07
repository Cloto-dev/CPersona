"""``cpersona import``: read another system's memories and report what a write would carry."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

from cpersona.importer import markdown_tree, plan
from cpersona.importer.records import MODES, Run


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cpersona import",
        description=(
            "Read memories another system keeps as files and report what bringing them into "
            "CPersona would carry: how many records, which fields came across, which lines are "
            "held back and why. Nothing is written to CPersona."
        ),
    )
    parser.add_argument("root", help="the folder that holds the memories")
    parser.add_argument(
        "--profile",
        required=True,
        help=f"which system wrote them: {', '.join(markdown_tree.available_profiles())}, or a path to a profile file",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        help="index: the files stay the original and the records are rebuilt from them. "
        "import: CPersona becomes the original. Default: the profile's.",
    )
    parser.add_argument("--out", metavar="FILE", help="also write the records to FILE, one JSON object per line")
    parser.add_argument(
        "--previous", metavar="FILE", help="the records file of an earlier run; the report then says what changed"
    )
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="the day the records say they were read (default: today)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    root = Path(args.root).expanduser()
    if not root.is_dir():
        print(f"cpersona import: {args.root} is not a folder", file=sys.stderr)
        return 2
    try:
        day = date.fromisoformat(args.date) if args.date else datetime.now().astimezone().date()
    except ValueError:
        print(f"cpersona import: --date {args.date!r} is not a YYYY-MM-DD date", file=sys.stderr)
        return 2
    try:
        profile = markdown_tree.load_profile(args.profile)
        previous = plan.read_records(Path(args.previous).read_text(encoding="utf-8")) if args.previous else None
    except (markdown_tree.ProfileError, plan.FormatError, OSError, UnicodeDecodeError) as error:
        print(f"cpersona import: {error}", file=sys.stderr)
        return 2

    run = Run(profile.source, profile.name, profile.version, args.mode or profile.mode, day.isoformat())
    tree = markdown_tree.read_tree(root, profile)
    changes = plan.compare(previous, tree.records) if previous is not None else None

    # The store cuts content at this length. Imported lazily: the cap is the
    # only thing this command needs from the server's configuration.
    from cpersona import config, fileperms

    report = plan.build_report(tree, run, length_cap=config.MAX_CONTENT_LENGTH, changes=changes)
    if args.out:
        # The records are the user's memories in full, so the file starts owner-only.
        with fileperms.open_private(args.out, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(run.header(), ensure_ascii=False) + "\n")
            for record in tree.records:
                handle.write(json.dumps(record.to_json(run), ensure_ascii=False) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=1) if args.json else plan.render(report))
    return 0
