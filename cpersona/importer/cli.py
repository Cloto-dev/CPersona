"""``cpersona import``: read another system's memories, report what a write would carry, and write them."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

from cpersona.importer import markdown_tree, plan, write
from cpersona.importer.records import MODES, Run, root_mark


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cpersona import",
        description=(
            "Read memories another system keeps as files and report what bringing them into "
            "CPersona would carry: how many records, which fields came across, which lines are "
            "held back and why. With --write the records are then written to a store, through "
            "the store's local service; without it nothing is written."
        ),
    )
    parser.add_argument("root", nargs="?", help="the folder that holds the memories")
    parser.add_argument(
        "--profile",
        help=f"which system wrote them: {', '.join(markdown_tree.available_profiles())}, or a path to a profile file",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        help="index: the files stay the original and the records are rebuilt from them. "
        "import: CPersona becomes the original. Default: the profile's.",
    )
    parser.add_argument(
        "--out",
        metavar="FILE",
        help="also write the records to FILE, one JSON object per line; after --write each names its row in the store",
    )
    parser.add_argument(
        "--previous",
        metavar="FILE",
        help="the records file of an earlier run; the report then says what changed, and --write rebuilds from it",
    )
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="the day the records say they were read (default: today)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--write", action="store_true", help="write the records to the store, as --agent's memories")
    parser.add_argument("--agent", metavar="ID", help="the agent whose memories the records become (with --write or --remove)")
    parser.add_argument(
        "--db",
        metavar="PATH",
        help="the store's database file (default: $CPERSONA_DB_PATH, else the only store a CPersona server has opened)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="with --write or --remove: ask the store what would be written or deleted, and change nothing",
    )
    parser.add_argument(
        "--remove",
        metavar="FILE",
        help="delete from the store the rows that an earlier run's records file names, instead of reading a folder",
    )
    return parser


def _fail(said: str) -> int:
    print(f"cpersona import: {said}", file=sys.stderr)
    return 2


def _database(named: str | None) -> tuple[str, str]:
    """The store to write to, or "" and why none was chosen.

    A write does not fall back on the store opened last, as the read-only
    dashboard does: with several stores, that is a guess about where a person's
    memories go.
    """
    from cpersona import known_stores

    chosen = named or os.environ.get("CPERSONA_DB_PATH")
    if not chosen:
        seen = [row["path"] for row in known_stores.known()]
        if len(seen) != 1:
            listed = "".join(f"\n  {path}" for path in seen) or " none"
            return "", f"which store? Pass --db <path>, or set CPERSONA_DB_PATH. Stores CPersona servers have opened:{listed}"
        chosen = seen[0]
    chosen = os.path.abspath(os.path.expanduser(chosen))
    if not os.path.isfile(chosen):
        return "", f"{chosen} is not a store: no such file"
    return chosen, ""


def _store(args) -> tuple[write.ServiceStore | None, str]:
    db, why = _database(args.db)
    if not db:
        return None, why
    try:
        return write.ServiceStore(db, args.agent), ""
    except write.WriteError as error:
        return None, str(error)


def _remove(args) -> int:
    try:
        rows = plan.read_records(Path(args.remove).read_text(encoding="utf-8"))
    except (plan.FormatError, OSError, UnicodeDecodeError) as error:
        return _fail(str(error))
    store, why = _store(args)
    if store is None:
        return _fail(why)
    outcome = write.remove(list(rows.values()), store, dry_run=args.dry_run)
    said = {**outcome.to_json(), "store": store.db_path, "agent": args.agent, "rows_named": len(rows)}
    if args.json:
        print(json.dumps(said, ensure_ascii=False, indent=1))
    else:
        would = "would be " if outcome.dry_run else ""
        lines = [f"{args.remove}: {len(rows)} records", f"  {would}deleted from {store.db_path}: {outcome.deleted}"]
        lines += plan.render_write({**said, "added": 0, "rewritten": 0, "already_there": 0})[1:]
        print("\n".join(lines))
    return 1 if outcome.stopped else 0


def main(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.dry_run and not (args.write or args.remove):
        return _fail("--dry-run goes with --write or --remove; without them nothing is written anyway")
    if (args.write or args.remove) and not args.agent:
        return _fail("--agent says whose memories these are; a write needs it")
    if args.agent and not (args.write or args.remove):
        return _fail("--agent goes with --write or --remove")
    if args.remove:
        if args.root or args.write:
            return _fail("--remove deletes what an earlier run wrote; it takes no folder and no --write")
        return _remove(args)
    if not args.root or not args.profile:
        return _fail("a folder and --profile are needed (see --help)")
    root = Path(args.root).expanduser()
    if not root.is_dir():
        return _fail(f"{args.root} is not a folder")
    try:
        day = date.fromisoformat(args.date) if args.date else datetime.now().astimezone().date()
    except ValueError:
        return _fail(f"--date {args.date!r} is not a YYYY-MM-DD date")
    try:
        profile = markdown_tree.load_profile(args.profile)
        previous = plan.read_records(Path(args.previous).read_text(encoding="utf-8")) if args.previous else None
    except (markdown_tree.ProfileError, plan.FormatError, OSError, UnicodeDecodeError) as error:
        return _fail(str(error))
    store = None
    if args.write:
        # Before the source is read: a run that cannot write says so at once.
        store, why = _store(args)
        if store is None:
            return _fail(why)

    run = Run(
        profile.source, profile.name, profile.version, args.mode or profile.mode, day.isoformat(),
        root=root_mark(str(root.resolve())),
    )
    tree = markdown_tree.read_tree(root, profile)
    changes = plan.compare(previous, tree.records) if previous is not None else None

    written = None
    if store is not None:
        outcome = write.write(run, tree.records, store, previous=previous, changes=changes, dry_run=args.dry_run)
        written = {**outcome.to_json(), "store": store.db_path, "agent": args.agent, "unkept": not args.out}
    elif previous is not None:
        # A record that reads as it did keeps the row the earlier run noted, so
        # writing this run's file over that one loses nothing.
        write.carry_rows(tree.records, write.earlier_rows(previous, changes, tree.records))

    # The store cuts content at this length. Imported lazily: the cap is the
    # only thing this command needs from the server's configuration.
    from cpersona import config, fileperms

    report = plan.build_report(tree, run, length_cap=config.MAX_CONTENT_LENGTH, changes=changes, write=written)
    if args.out:
        # The records are the user's memories in full, so the file starts owner-only.
        with fileperms.open_private(args.out, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(run.header(), ensure_ascii=False) + "\n")
            for record in tree.records:
                handle.write(json.dumps(record.to_json(run), ensure_ascii=False) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=1) if args.json else plan.render(report))
    return 1 if written is not None and written["stopped"] else 0
