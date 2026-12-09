"""Declared folders keep their listings and summaries bounded (2.7.0a2).

bug-1009: a refused folder operation names the folders that exist where its path
stopped. It named every one of them, once per refused operation, so one call of
many refused operations copied a whole level's listing into the response again and
again. It now names the first 64 by name and counts the rest in
``existing_omitted``; a delete reads one name to learn a folder is not empty.

bug-1010: list_memories' folder view summarised each child folder by scanning
every record again, so its work grew with child folders times records. It now
groups the records under the child folders in one pass.
"""

import os
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio

from cpersona import admin_handlers, folders
from cpersona.database import get_db

# The names one refused operation lists before it counts the rest.
EXISTING_BOUND = 64


@pytest_asyncio.fixture
async def clean_db():
    db = await get_db()
    for table in (
        "memories",
        "episodes",
        "folders",
        "folder_members",
        "pending_memory_tasks",
    ):
        await db.execute(f"DELETE FROM {table}")
    await db.commit()
    return db


async def _memory(db, agent="fa", project="p1", stamp="2026-12-08T00:00:00+00:00"):
    cursor = await db.execute(
        "INSERT INTO memories (agent_id, project_id, content, timestamp) VALUES (?, ?, ?, ?)",
        (agent, project, f"note {os.urandom(6).hex()}", stamp),
    )
    await db.commit()
    return cursor.lastrowid


def _name(n: int) -> str:
    return f"f{n:03d}"


async def _roots(start: int, stop: int, parent=()):
    """Folders _name(start) .. _name(stop - 1) below `parent`, created through organize.

    They are created last name first, so their ids run against their names and a
    listing ordered by id instead of by name does not match the expected names.
    """
    numbers = list(range(stop - 1, start - 1, -1))
    for first in range(0, len(numbers), folders.MAX_OPERATIONS):
        chunk = numbers[first : first + folders.MAX_OPERATIONS]
        ops = [{"op": "create", "path": [*parent, _name(n)]} for n in chunk]
        report = await folders.organize("fa", ops, project_id="p1")
        assert len(report["applied"]) == len(ops), report["dropped"]


# --- bug-1009 -------------------------------------------------------------------


def _count_reads(monkeypatch) -> list[int]:
    """How many names each folders.children call returned."""
    read: list[int] = []
    real = folders.children

    async def counting(*args, **kwargs):
        names = await real(*args, **kwargs)
        read.append(len(names))
        return names

    monkeypatch.setattr(folders, "children", counting)
    return read


@pytest.mark.asyncio
async def test_bug_1009_a_refused_operation_lists_at_most_64_existing_names(
    clean_db, monkeypatch
):
    ref = f"mem:{await _memory(clean_db)}"
    refused = [
        {"op": "delete", "path": ["nope"]},
        {"op": "rename", "path": ["nope"], "name": "other"},
        {"op": "create", "path": ["nope", "below"]},
        {"op": "move", "path": [_name(0)], "parent": ["nope"]},
        {"op": "file", "ref": ref, "path": ["nope"]},
    ]
    names = [_name(n) for n in range(EXISTING_BOUND + 3)]
    # Every project level has parent id 0, so root folders of another agent and of
    # another project share it. They sort before f000: neither the listed names nor
    # the count of the rest may take them in.
    for agent, project in (("fb", "p1"), ("fa", "p2")):
        ops = [{"op": "create", "path": [f"a{n}"]} for n in range(5)]
        report = await folders.organize(agent, ops, project_id=project)
        assert len(report["applied"]) == len(ops), report["dropped"]

    # At the bound every name is listed and nothing is counted as left out.
    await _roots(0, EXISTING_BOUND)
    report = await folders.organize("fa", refused, project_id="p1")
    assert [entry["op"] for entry in report["dropped"]] == [op["op"] for op in refused]
    for entry in report["dropped"]:
        assert entry["missing"] == "nope", entry
        assert entry["existing"] == names[:EXISTING_BOUND], entry["op"]
        assert "existing_omitted" not in entry, entry["op"]
    stored = await folders.file_stored("fa", "p1", ref, ["nope"])
    assert stored["filed"] is False and stored["existing"] == names[:EXISTING_BOUND]
    assert "existing_omitted" not in stored

    # Past it the first 64 by name are listed and the rest are counted.
    await _roots(EXISTING_BOUND, EXISTING_BOUND + 3)
    read = _count_reads(monkeypatch)
    report = await folders.organize("fa", refused, project_id="p1")
    assert [entry["op"] for entry in report["dropped"]] == [op["op"] for op in refused]
    for entry in report["dropped"]:
        assert len(entry["existing"]) == EXISTING_BOUND, (
            f"a refused {entry['op']} listed {len(entry['existing'])} existing folders, "
            f"more than the {EXISTING_BOUND} it may name"
        )
        assert entry["existing"] == names[:EXISTING_BOUND], entry["op"]
        assert entry["existing_omitted"] == 3, entry
    # The level is read only as far as the cut needs; the rest is counted in SQL.
    assert read and max(read) <= EXISTING_BOUND + 1, read
    stored = await folders.file_stored("fa", "p1", ref, ["nope"])
    assert stored["filed"] is False and stored["existing"] == names[:EXISTING_BOUND]
    assert stored["existing_omitted"] == 3


@pytest.mark.asyncio
async def test_bug_1009_a_refused_operation_below_the_project_counts_its_own_level(clean_db):
    """The cut and the count are the level's where the path stopped, not the project's."""
    await _roots(0, 1)
    await _roots(0, EXISTING_BOUND + 1, parent=(_name(0),))
    await _roots(1, 5)  # siblings at the project level are not counted below it
    report = await folders.organize(
        "fa", [{"op": "delete", "path": [_name(0), "nope"]}], project_id="p1"
    )
    [entry] = report["dropped"]
    assert len(entry["existing"]) == EXISTING_BOUND, len(entry["existing"])
    assert entry["existing"] == [_name(n) for n in range(EXISTING_BOUND)]
    assert entry["existing_omitted"] == 1, entry


@pytest.mark.asyncio
async def test_bug_1009_delete_reads_one_name_to_learn_a_folder_is_not_empty(
    clean_db, monkeypatch
):
    await _roots(0, 1)
    await _roots(0, 70, parent=(_name(0),))
    read = _count_reads(monkeypatch)
    report = await folders.organize(
        "fa", [{"op": "delete", "path": [_name(0)]}], project_id="p1"
    )
    [entry] = report["dropped"]
    assert entry["reason"] == "the folder has folders below it"
    assert read == [1], (
        f"the delete read {read} names below the folder to learn it is not empty"
    )


def test_bug_1009_both_folder_descriptions_state_the_cap():
    """organize_folders and store's folder both carry the capped list, so both say so."""
    from cpersona import server

    described: dict[str, str] = {}
    stub = SimpleNamespace(
        _tools=list(server.registry._tools), _handlers=dict(server.registry._handlers)
    )
    stub.auto_tool = lambda name, description, *a, **k: described.setdefault(name, description)
    server._enable_declared_folders(stub)
    described["store"] = next(t.description for t in stub._tools if t.name == "store")
    cap = f"(the first {EXISTING_BOUND} by name; existing_omitted counts the rest)"
    for name in ("organize_folders", "store"):
        assert cap in described[name], f"the {name} description does not state the cap"


# --- bug-1010 -------------------------------------------------------------------


def _work_in(package_dir: str):
    """A trace hook counting the Python work done in frames of the package at `package_dir`.

    One event for each call into a frame of any module in the package (a generator
    or coroutine resuming counts as one) and one for each line it runs. A loop or a
    comprehension jumps back to its line on every iteration, so each iteration
    counts once whether or not it calls anything, and work the handler hands to a
    helper in another module of the package counts as well.
    """
    counted = {"events": 0}
    prefix = os.path.join(package_dir, "")

    def local(frame, event, arg):
        if event == "line":
            counted["events"] += 1
        return local

    def hook(frame, event, arg):
        if not frame.f_code.co_filename.startswith(prefix):
            return None
        counted["events"] += 1
        return local

    return hook, counted


async def _folder_view_work(path: list[str]) -> tuple[dict, int]:
    """The folder view at `path`, and the work cpersona did to build it."""
    hook, counted = _work_in(os.path.dirname(admin_handlers.__file__))
    previous = sys.gettrace()
    # The hook is per thread; the handler's Python runs on this loop's thread.
    sys.settrace(hook)
    try:
        view = await admin_handlers.do_list_folder_view("fa", 100, path)
    finally:
        sys.settrace(previous)
    assert counted["events"], "no work of the handler was counted"
    return view, counted["events"]


async def _file_into(db, folder_id: int) -> str:
    ref = f"mem:{await _memory(db)}"
    await db.execute(
        "INSERT INTO folder_members (ref, folder_id, declared_by, declared_at) "
        "VALUES (?, ?, 'agent', '2026-12-08T00:00:00+00:00')",
        (ref, folder_id),
    )
    await db.commit()
    return ref


async def _ids_below(db, parent_id: int) -> dict[str, int]:
    rows = await db.execute_fetchall(
        "SELECT normalized, id FROM folders WHERE agent_id = 'fa' AND project_id = 'p1' "
        "AND parent_id = ?",
        (parent_id,),
    )
    return {row[0]: row[1] for row in rows}


def _children(view: dict) -> dict[str, tuple[int, int]]:
    return {c["name"]: (c["memory_count"], c["episode_count"]) for c in view["children"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("top", [(), ("top",)], ids=["project", "folder"])
async def test_bug_1010_the_folder_view_groups_the_records_in_one_pass(clean_db, top):
    """The view at the project level and below a folder: a child folder costs a few lines."""
    kids, per_kid = 120, 4
    level = 0
    if top:
        report = await folders.organize("fa", [{"op": "create", "path": list(top)}], project_id="p1")
        assert report["applied"], report["dropped"]
        level = (await _ids_below(clean_db, 0))["top"]
    path = ["fa", "p1", *top]
    await _roots(0, kids, parent=top)
    await _roots(0, 1, parent=(*top, _name(0)))  # f000/f000: its record counts in f000
    ids = await _ids_below(clean_db, level)
    nested = (await _ids_below(clean_db, ids[_name(0)]))[_name(0)]
    for n in range(kids):
        for _ in range(per_kid):
            await _file_into(clean_db, ids[_name(n)])
    await _file_into(clean_db, nested)
    if top:
        direct = await _file_into(clean_db, level)
        await _memory(clean_db)  # unfiled, so outside the folder and not counted
    else:
        direct = f"mem:{await _memory(clean_db)}"  # unfiled: the project's own record
    records = kids * per_kid + 2

    expected = {_name(n): (per_kid + (1 if n == 0 else 0), 0) for n in range(kids)}
    view, before = await _folder_view_work(path)
    assert _children(view) == expected, _children(view)
    assert view["memory_count"] == records and view["refs"] == [direct]

    # As many child folders again, holding nothing: the records are the same, so
    # what the view does more is what each added child folder costs it.
    await _roots(kids, 2 * kids, parent=top)
    view, after = await _folder_view_work(path)
    expected.update({_name(n): (0, 0) for n in range(kids, 2 * kids)})
    assert _children(view) == expected, _children(view)
    assert view["memory_count"] == records and view["refs"] == [direct]
    per_child = (after - before) / kids
    # A child folder costs the view a few lines of its own. Scanning the records
    # for it costs at least one event per record, so a quarter of a pass over the
    # records separates the two.
    assert per_child < records / 4, (
        f"each of {kids} added child folders cost the view {per_child:.0f} events of "
        f"work over {records} records ({before} -> {after}): each child folder "
        "rescans the records"
    )

    # One record of each of the first child folders moves to its twin among the added
    # ones, so every child folder now holds records. The records and the child
    # folders are the same as before, so the work may not grow; a view that rescans
    # the records for each child folder holding some would do more again.
    ids = await _ids_below(clean_db, level)
    for n in range(kids):
        [(ref,)] = await clean_db.execute_fetchall(
            "SELECT ref FROM folder_members WHERE folder_id = ? LIMIT 1", (ids[_name(n)],)
        )
        await clean_db.execute(
            "UPDATE folder_members SET folder_id = ? WHERE ref = ?", (ids[_name(kids + n)], ref)
        )
    await clean_db.commit()
    view, refiled = await _folder_view_work(path)
    # f000 keeps the record of f000/f000 besides its three own.
    expected = {_name(n): (per_kid - (1 if n else 0), 0) for n in range(kids)}
    expected.update({_name(n): (1, 0) for n in range(kids, 2 * kids)})
    assert _children(view) == expected, _children(view)
    assert view["memory_count"] == records and view["refs"] == [direct]
    per_filled = (refiled - after) / kids
    assert per_filled < records / 4, (
        f"each of {kids} child folders that came to hold records cost the view "
        f"{per_filled:.0f} events of work over {records} records ({after} -> {refiled}): "
        "each child folder holding records rescans them"
    )

    # Every child folder gains a subfolder. The records and the folders they are in are
    # the same, so the work may not grow; a view that rescans the records for each child
    # folder that has subfolders would do more again.
    creates = [{"op": "create", "path": [*top, _name(n), "sub"]} for n in range(2 * kids)]
    for at in range(0, len(creates), folders.MAX_OPERATIONS):
        report = await folders.organize("fa", creates[at : at + folders.MAX_OPERATIONS], project_id="p1")
        assert not report["dropped"], report["dropped"]
    view, with_subfolders = await _folder_view_work(path)
    assert _children(view) == expected, _children(view)
    assert view["memory_count"] == records and view["refs"] == [direct]
    per_parent = (with_subfolders - refiled) / (2 * kids)
    assert per_parent < records / 4, (
        f"each of {2 * kids} child folders that came to hold a subfolder cost the view "
        f"{per_parent:.0f} events of work over {records} records ({refiled} -> {with_subfolders}): "
        "each child folder with subfolders rescans the records"
    )

    # One more record in each child folder, so every one holds records and a subfolder:
    # an added record may cost the view a few lines, not one event per child folder.
    for n in range(2 * kids):
        await _file_into(clean_db, ids[_name(n)])
    view, more = await _folder_view_work(path)
    expected = {name: (count + 1, episodes) for name, (count, episodes) in expected.items()}
    assert _children(view) == expected, _children(view)
    assert view["memory_count"] == records + 2 * kids and view["refs"] == [direct]
    per_record = (more - with_subfolders) / (2 * kids)
    assert per_record < (2 * kids) / 4, (
        f"each of {2 * kids} added records cost the view {per_record:.0f} events of work "
        f"over {2 * kids} child folders ({with_subfolders} -> {more}): each child folder "
        "rescans the records"
    )
