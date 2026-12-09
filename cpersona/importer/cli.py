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
        help="also write the records to FILE, one JSON object per line. After --write it lists what the store "
        "holds for this folder, each record with its row; keep it and give it to the next run as --previous",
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
    # One spelling of the file, so the records file names the store the same way
    # whichever way a later run is told of it.
    chosen = os.path.realpath(os.path.expanduser(chosen))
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


def _written_elsewhere(file: str, header: dict, store: write.ServiceStore) -> str:
    """Why a records file is not this store's and agent's to act on, or ""."""
    for name, mine in (("store", store.db_path), ("agent", store.agent_id)):
        theirs = header.get(name)
        if theirs is not None and theirs != mine:
            return (
                f"{file} lists rows of {name} {theirs}, and this run is for {name} {mine}. "
                "A row is found by its number, which means another row anywhere else."
            )
    return ""


def _keep(path: str, header: dict, lines: list[dict]) -> None:
    """Write a records file, whole or not at all.

    The file is what a later run rebuilds and removes by, and it is often
    written over the one the run was given. It is written beside itself and
    moved into place, so a write that fails leaves the earlier file.
    """
    from cpersona import fileperms

    beside = f"{path}.{os.getpid()}.tmp"
    try:
        # The records are the user's memories in full, so the file starts owner-only.
        with fileperms.open_private(beside, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(header, ensure_ascii=False) + "\n")
            for line in lines:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")
        if os.path.exists(path):
            # A file that was there keeps the mode its owner gave it.
            os.chmod(beside, os.stat(path).st_mode & 0o7777)
        os.replace(beside, path)
    finally:
        if os.path.exists(beside):
            os.unlink(beside)


def _remove(args) -> int:
    try:
        header, rows = plan.read_file(Path(args.remove).read_text(encoding="utf-8"))
    except (plan.FormatError, OSError, UnicodeDecodeError) as error:
        return _fail(str(error))
    store, why = _store(args)
    if store is None:
        return _fail(why)
    elsewhere = _written_elsewhere(args.remove, header, store)
    if elsewhere:
        return _fail(elsewhere)
    outcome, left = write.remove(header, list(rows.values()), store, dry_run=args.dry_run)
    named = sum(1 for row in rows.values() if isinstance(row.get("row_id"), int))
    if not args.dry_run:
        # The file goes on saying what the store holds: the rows that are still there.
        _keep(args.remove, header, left)
    said = {**outcome.to_json(), "store": store.db_path, "agent": args.agent, "rows_named": named}
    if args.json:
        print(json.dumps(said, ensure_ascii=False, indent=1))
    else:
        would = "would be " if outcome.dry_run else ""
        lines = [f"{args.remove}: {named} rows named", f"  {would}deleted from {store.db_path}: {outcome.deleted}"]
        lines += plan.render_write({**said, "added": 0, "rewritten": 0, "already_there": 0})[1:]
        print("\n".join(lines))
    return 0 if outcome.complete else 1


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
        earlier, previous = (
            plan.read_file(Path(args.previous).read_text(encoding="utf-8")) if args.previous else ({}, None)
        )
    except (markdown_tree.ProfileError, plan.FormatError, OSError, UnicodeDecodeError) as error:
        return _fail(str(error))
    run = Run(
        profile.source, profile.name, profile.version, args.mode or profile.mode, day.isoformat(),
        root=root_mark(str(root.resolve())),
    )
    tracked = previous is not None and any(isinstance(row.get("row_id"), int) for row in previous.values())
    if tracked:
        # The file lists rows of a store. Used for another folder, every row in it
        # would read as a record that is gone, and in another mode its rows would
        # be rewritten or left by the wrong rule.
        if earlier.get("root") != run.root:
            return _fail(
                f"{args.previous} lists the rows of another folder than {args.root}, or of this one before it was "
                "moved. To bring a moved folder in again, remove what that run wrote (--remove) and write it anew."
            )
        if earlier.get("mode") != run.mode:
            return _fail(f"{args.previous} is of a run in {earlier.get('mode')} mode, and this run is in {run.mode} mode")
    store = None
    if args.write:
        # Before the source is read: a run that cannot write says so at once.
        store, why = _store(args)
        if store is None:
            return _fail(why)
        elsewhere = _written_elsewhere(args.previous, earlier, store) if tracked else ""
        if elsewhere:
            return _fail(elsewhere + " Without --previous, a run settles every record with the store it is given.")

    tree = markdown_tree.read_tree(root, profile)
    changes = None
    if previous is not None:
        write.keep_ids(previous, tree.records)
        changes = plan.compare(previous, tree.records)
        write.keep_moved_ids(tree.records, changes)

    header = run.header()
    written = None
    if store is not None:
        outcome, lines = write.write(run, tree.records, store, previous=previous, dry_run=args.dry_run)
        written = {**outcome.to_json(), "store": store.db_path, "agent": args.agent, "unkept": not args.out}
        header = {**header, "store": store.db_path, "agent": args.agent}
    else:
        # What the store holds does not change in a run that only reads, so the
        # file keeps saying it: the earlier line of each record that has a row.
        lines = write.Book(run, tree.records, previous).lines()
        header = {**header, **{name: earlier[name] for name in ("store", "agent") if tracked and name in earlier}}

    # The store cuts content at this length. Imported lazily: the cap is the
    # only thing this command needs from the server's configuration.
    from cpersona import config

    report = plan.build_report(tree, run, length_cap=config.MAX_CONTENT_LENGTH, changes=changes, write=written)
    if args.out:
        _keep(args.out, header, lines)
    print(json.dumps(report, ensure_ascii=False, indent=1) if args.json else plan.render(report))
    return 1 if written is not None and (written["stopped"] or written["refused"]) else 0
