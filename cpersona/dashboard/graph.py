"""The memory network the dashboard draws: computed from the store, never written to it.

Three kinds of line join the points:

- **declared**: what an agent declared — the entities a memory mentions, and the
  relations between entities and memories. Drawn on top.
- **similar**: each memory to its ``K`` nearest memories by stored vector, when the
  cosine is at least ``FLOOR``. Nothing declared these; they are computed here from
  the vectors the server stored, and the page says so. A vector is compared only with
  vectors of the same width, the rule recall follows. Vectors are read to compare and
  are never sent to the page.
- **structure**: each agent to its memories.

Two views:

- **A folder** (the same path and month as the list): its memories, the newest
  ``MAX_NODES``, with the similar lines among them, as a notes app draws its notes.
  The answer says how many it holds, so the page says how many were left out.
  Set to None, nothing is left out. The neighbours are found a block
  of ``NEIGHBOUR_BLOCK`` rows at a time, so the similarities held at once grow with
  the folder, not with its square.
- **Around one memory**: the memory, its ``K`` nearest across the whole store, their
  nearest, and so on for ``hops`` steps. Each step compares the step's memories with
  every vector of that width once.

The vectors read for "around" are kept in this process for ``CACHE_SECONDS`` while
the store keeps the same rows (count, highest id and the sum of ids), so walking from
memory to memory does not read every vector again. A vector replaced in place keeps
those three numbers, so it can be seen at most ``CACHE_SECONDS`` late. A store whose
vectors are larger than ``CACHE_MAX_BYTES`` is not held: each step reads it in chunks.
"""

import json
import os
import sqlite3
import threading
import time

import numpy as np

from cpersona.dashboard import store

#: Nearest memories each memory is joined to.
K = 3
#: Cosine below which two memories are not called similar.
FLOOR = 0.55
#: Memories a folder view draws, the newest first; None draws every one. bug-968:
#: bounded by default, since each one drawn is compared with every other. The page
#: lays out more than 1,000 points by Barnes-Hut and strokes its lines in batches, so
#: 5,000 points with their 20,000 or so lines stay drawable; a block of the
#: neighbour search then holds 1,024 x 5,000 similarities (20 MB), whatever the
#: store's size.
MAX_NODES: int | None = 5_000
#: Rows whose neighbours are found at once: bounds the similarities held to this many
#: rows by the folder's size.
NEIGHBOUR_BLOCK = 1024
#: Steps the "around" view walks by default, and at most.
DEFAULT_HOPS = 2
MAX_HOPS = 3

CACHE_SECONDS = 300
CACHE_MAX_BYTES = 128 * 1024 * 1024
#: Rows read at a time when the vectors are not held.
SCAN_CHUNK = 4096

_lock = threading.Lock()
# absolute path -> (signature, born, {width: (ids, unit vectors)})
_cache: dict[str, tuple] = {}


def _unit(blob) -> np.ndarray | None:
    """A stored vector scaled to length 1, or None for one that cannot be compared."""
    if not blob or len(blob) % 4:
        return None
    vec = np.frombuffer(blob, dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    if not np.isfinite(vec).all() or norm == 0.0:
        return None
    return vec / norm


def _group(rows) -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """``(id, blob)`` rows grouped by vector width, as (ids, unit vectors)."""
    by_width: dict[int, tuple[list, list]] = {}
    for rid, blob in rows:
        vec = _unit(blob)
        if vec is None:
            continue
        ids, vecs = by_width.setdefault(len(vec), ([], []))
        ids.append(rid)
        vecs.append(vec)
    return {
        w: (np.asarray(ids, dtype=np.int64), np.stack(vecs))
        for w, (ids, vecs) in by_width.items()
    }


def _signature(conn) -> tuple:
    return tuple(
        conn.execute(
            "SELECT count(*), max(id), total(id), total(length(embedding)) "
            "FROM memories WHERE embedding IS NOT NULL"
        ).fetchone()
    )


def _expire(cache: dict, now: float) -> None:
    """Drop the entries older than CACHE_SECONDS (bug-819: they were never released)."""
    for k in [k for k, v in cache.items() if now - v[1] >= CACHE_SECONDS]:
        del cache[k]


def _held(conn, db_path: str) -> dict | None:
    """Every vector of the store by width, from the cache when it is still the same store."""
    key = os.path.abspath(db_path)
    sig = _signature(conn)
    with _lock:
        _expire(_cache, time.monotonic())
        if sig[3] > CACHE_MAX_BYTES:
            _cache.pop(key, None)  # bug-819: a store grown past the cap keeps no old copy
            return None
        hit = _cache.get(key)
        if hit and hit[0] == sig[:3] and time.monotonic() - hit[1] < CACHE_SECONDS:
            return hit[2]
        groups = _group(
            conn.execute("SELECT id, embedding FROM memories WHERE embedding IS NOT NULL")
        )
        _cache[key] = (sig[:3], time.monotonic(), groups)
        return groups


def _chunks(conn, db_path: str, width: int):
    """(ids, unit vectors) of one width, held or read a chunk at a time."""
    held = _held(conn, db_path)
    if held is not None:
        if width in held:
            yield held[width]
        return
    after = -1
    while True:
        rows = conn.execute(
            "SELECT id, embedding FROM memories WHERE embedding IS NOT NULL "
            "AND length(embedding) = ? AND id > ? ORDER BY id LIMIT ?",
            (width * 4, after, SCAN_CHUNK),
        ).fetchall()
        if not rows:
            return
        after = rows[-1][0]
        got = _group(rows).get(width)
        if got is not None:
            yield got


def _nearest_within(ids: np.ndarray, vecs: np.ndarray) -> dict[tuple[int, int], float]:
    """Similar pairs inside one set: each row to its K nearest at or above FLOOR.

    Equal similarities go to the earlier row, whatever the block size.
    """
    pairs: dict[tuple[int, int], float] = {}
    n = len(ids)
    take = min(K, n - 1)
    if take <= 0:
        return pairs
    for at in range(0, n, NEIGHBOUR_BLOCK):
        sim = vecs[at : at + NEIGHBOUR_BLOCK] @ vecs.T
        here = np.arange(len(sim))
        sim[here, at + here] = -np.inf
        # Every column as similar as the K-th best is a candidate, so a tie at the cut
        # is settled by position below, not by how the partition fell.
        cut = -np.partition(-sim, take - 1, axis=1)[:, take - 1]
        for r in here:
            cand = np.flatnonzero(sim[r] >= cut[r])
            for j in sorted(cand, key=lambda c: (-sim[r, c], c))[:K]:
                w = float(sim[r, j])
                if w < FLOOR:
                    break
                a, b = sorted((int(ids[at + r]), int(ids[j])))
                pairs[(a, b)] = max(pairs.get((a, b), -1.0), w)
    return pairs


def _nearest_across(conn, db_path, seeds: list[int], width: int, seed_vecs) -> dict:
    """For each seed, its K nearest memories of the whole store at or above FLOOR."""
    best: dict[int, list[tuple[float, int]]] = {s: [] for s in seeds}
    for ids, vecs in _chunks(conn, db_path, width):
        sim = vecs @ seed_vecs.T
        for col, seed in enumerate(seeds):
            column = sim[:, col]
            take = min(K + 1, len(column))
            # bug-929: every row as similar as the cut is kept, so a tie is settled by id below.
            cut = -np.partition(-column, take - 1)[take - 1]
            for j in np.flatnonzero(column >= cut):
                if int(ids[j]) != seed and column[j] >= FLOOR:
                    best[seed].append((float(column[j]), int(ids[j])))
            # Only the K best can survive the final sort, so a long tie never piles up.
            best[seed] = sorted(best[seed], key=lambda x: (-x[0], x[1]))[:K]
    # Highest first; equal scores by the lower id, so the answer does not depend on chunks.
    return {
        s: sorted(c, key=lambda x: (-x[0], x[1]))[:K] for s, c in best.items()
    }


#: Ids asked for at a time, under SQLite's oldest limit on bound parameters.
_ID_BATCH = 900
#: Lines an agent declared (a mention, a relation, or for the entities' map two names
#: one memory mentions) read and drawn at most in one picture; the picture says how
#: many there are in all (bug-1072).
MAX_LINES = 2_000


def _declared(conn, mem_ids: set[int]) -> tuple[list[dict], list[dict], int]:
    """Entity points and declared lines that touch the shown memories, and how many
    such lines there are in all.

    bug-1072: every mention of the shown memories and every relation of their
    entities was read and drawn, so a memory declared to mention many entities, or
    an entity with many relations, made a picture of any size. At most MAX_LINES are
    read: the mentions of the newest memories first, then the newest relations
    between the points drawn. The total counts the relations between every entity
    the shown memories mention, drawn or not.
    """
    if not mem_ids or not store._has_table(conn, "entity_mentions"):
        return [], [], 0
    # bug-820: the ids go as one JSON parameter, so no read binds more parameters
    # than SQLite allows however many memories are drawn.
    refs = json.dumps([f"mem:{i}" for i in sorted(mem_ids)])
    named = (
        "FROM entity_mentions em JOIN entities e ON e.id = em.entity_id "
        "WHERE em.ref IN (SELECT value FROM json_each(?))"
    )
    total = conn.execute(f"SELECT count(*) {named}", (refs,)).fetchone()[0]
    mentions = conn.execute(
        f"SELECT em.entity_id, em.ref {named} ORDER BY CAST(substr(em.ref, 5) AS INTEGER) DESC, em.entity_id LIMIT ?",
        (refs, MAX_LINES),
    ).fetchall()
    known = sorted({m[0] for m in mentions})
    entities = conn.execute(
        "SELECT id, name, agent_id FROM entities WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
        (json.dumps(known),),
    ).fetchall()
    links = [{"s": f"e:{m[0]}", "t": "m:" + m[1][4:], "kind": "declared", "label": "mentions"} for m in mentions]
    mems = json.dumps(sorted(mem_ids))
    every_entity = f"SELECT em.entity_id {named}"
    total += _relations_between(conn, every_entity, (refs,), mems, count=True)
    room = MAX_LINES - len(links)
    if room:
        name = {"entity": "e", "mem": "m"}
        for r in _relations_between(conn, "SELECT value FROM json_each(?)", (json.dumps(known),), mems, limit=room):
            links.append(
                {
                    "s": f"{name[r[1]]}:{r[2]}",
                    "t": f"{name[r[4]]}:{r[5]}",
                    "kind": "declared",
                    "label": r[3],
                }
            )
    nodes = [
        {"id": f"e:{e[0]}", "kind": "entity", "entity": e[0], "label": e[1], "agent": e[2]}
        for e in entities
    ]
    return nodes, links, total


def _relations_between(conn, entity_ids: str, entity_args: tuple, mems: str, *, count=False, limit=0):
    """The relations both of whose ends are a memory of ``mems`` (a JSON list) or an
    entity ``entity_ids`` (a query of ids, with ``entity_args``) selects: how many,
    or the newest ``limit`` in declaration order. Each kind of subject goes through
    the subject index on its own."""
    ends = (
        "((r.object_kind = 'entity' AND r.object_id IN ({e})) "
        "OR (r.object_kind = 'mem' AND r.object_id IN (SELECT value FROM json_each(?))))"
    ).format(e=entity_ids)
    parts, args = [], []
    for kind, ids, ids_args in (("entity", entity_ids, entity_args), ("mem", "SELECT value FROM json_each(?)", (mems,))):
        parts.append(
            "SELECT r.id, r.subject_kind, r.subject_id, r.predicate, r.object_kind, r.object_id FROM relations r "
            f"WHERE r.subject_kind = '{kind}' AND r.subject_id IN ({ids}) AND {ends}"
        )
        args += [*ids_args, *entity_args, mems]
    union = " UNION ALL ".join(parts)
    if count:
        return conn.execute(f"SELECT count(*) FROM ({union})", args).fetchone()[0]
    rows = conn.execute(f"SELECT * FROM ({union}) ORDER BY id DESC LIMIT ?", [*args, limit]).fetchall()
    return rows[::-1]


def _points(conn, rows, similar: dict, hops: dict | None = None) -> dict:
    """The page's nodes and links for these memory rows and their similar pairs."""
    agents = sorted({r["agent_id"] for r in rows})
    labels = store.distinct_labels(agents)
    nodes = [
        {"id": f"a:{a}", "kind": "agent", "agent": a, "label": labels.get(a, a)}
        for a in agents
    ]
    for r in rows:
        node = {
            "id": f"m:{r['id']}",
            "kind": "memory",
            "mem": r["id"],
            "agent": r["agent_id"],
            "timestamp": r["timestamp"],
        }
        if hops is not None:
            node["hop"] = hops[r["id"]]
        nodes.append(node)
    links = [
        {"s": f"a:{r['agent_id']}", "t": f"m:{r['id']}", "kind": "structure"}
        for r in rows
    ]
    links += [
        {"s": f"m:{a}", "t": f"m:{b}", "kind": "similar", "w": round(w, 3)}
        for (a, b), w in sorted(similar.items())
    ]
    ent_nodes, declared, in_all = _declared(conn, {r["id"] for r in rows})
    return {
        "nodes": nodes + ent_nodes,
        "links": links + declared,
        "lines": {"shown": len(declared), "total": in_all, "max": MAX_LINES},
    }


def folder(conn, path: list[str] | None = None, month: str = "") -> dict:
    """The memories of a folder and month (the newest MAX_NODES, when set), joined as above."""
    where, args = store._path_where(path or [])
    if month:
        # bug-821: the month of the UTC instant, as the memory list filters it.
        where.append("substr(utc_time(timestamp), 1, 7) = ?")
        args.append(month)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(f"SELECT count(*) FROM memories{clause}", args).fetchone()[0]
    rows = conn.execute(
        "SELECT id, agent_id, timestamp, embedding FROM memories"
        f"{clause} ORDER BY utc_time(timestamp) DESC, id DESC LIMIT ?",
        [*args, -1 if MAX_NODES is None else MAX_NODES],
    ).fetchall()
    return _drawn(conn, rows, total, "folder")


def _drawn(conn, rows, total: int, view: str, **extra) -> dict:
    """A set of memory rows drawn with the similar lines among them."""
    similar: dict[tuple[int, int], float] = {}
    groups = _group((r["id"], r["embedding"]) for r in rows)
    for ids, vecs in groups.values():
        similar.update(_nearest_within(ids, vecs))
    compared = sum(len(ids) for ids, _ in groups.values())
    return {
        "view": view,
        "total": total,
        "shown": len(rows),
        "without_vector": len(rows) - compared,
        "max_nodes": MAX_NODES,
        "k": K,
        "floor": FLOOR,
        **extra,
        **_points(conn, rows, similar),
    }


def members(conn, ids: list[int], view: str, **extra) -> dict:
    """These memories (the newest MAX_NODES, when set), drawn as a folder is."""
    dated = []
    for at in range(0, len(ids), _ID_BATCH):
        part = ids[at : at + _ID_BATCH]
        dated += conn.execute(
            f"SELECT id, utc_time(timestamp) FROM memories WHERE id IN ({','.join('?' * len(part))})",
            part,
        ).fetchall()
    # bug-821: newest by the instant; a time that cannot be read sorts last.
    dated.sort(key=lambda r: (r[1] or "", r[0]), reverse=True)
    keep = [r[0] for r in dated[:MAX_NODES]]
    rows = []
    # Batched like the ids above: undrawn by a cap, a group can hold thousands.
    for at in range(0, len(keep), _ID_BATCH):
        part = keep[at : at + _ID_BATCH]
        rows += conn.execute(
            "SELECT id, agent_id, timestamp, embedding, utc_time(timestamp) AS utc FROM memories "
            f"WHERE id IN ({','.join('?' * len(part))})",
            part,
        ).fetchall()
    rows.sort(key=lambda r: (r["utc"] or "", r["id"]), reverse=True)
    return _drawn(conn, rows, len(dated), view, **extra)


def mentioning(conn, entity_id: int) -> dict | None:
    """The memories that mention one entity, with the entity among them."""
    entity = conn.execute(
        "SELECT id, name FROM entities WHERE id = ?", (entity_id,)
    ).fetchone()
    if entity is None:
        return None
    ids = [
        int(r[0][4:])
        for r in conn.execute(
            "SELECT ref FROM entity_mentions WHERE entity_id = ? AND ref LIKE 'mem:%'",
            (entity_id,),
        )
        if r[0][4:].isdigit()
    ]
    return members(conn, ids, "entity", entity=entity_id, label=entity["name"])


def around(conn, db_path: str, memory_id: int, hops: int = DEFAULT_HOPS) -> dict | None:
    """One memory and the memories reached from it in ``hops`` nearest-neighbour steps."""
    hops = max(1, min(int(hops), MAX_HOPS))
    center = conn.execute(
        "SELECT id, embedding FROM memories WHERE id = ?", (memory_id,)
    ).fetchone()
    if center is None:
        return None
    reached = {memory_id: 0}
    similar: dict[tuple[int, int], float] = {}
    start = _unit(center["embedding"])
    if start is not None:
        width, frontier, frontier_vecs = len(start), [memory_id], start[None, :]
        for step in range(1, hops + 1):
            found = _nearest_across(conn, db_path, frontier, width, frontier_vecs)
            nxt = []
            for seed, near in found.items():
                for w, other in near:
                    a, b = sorted((seed, other))
                    similar[(a, b)] = max(similar.get((a, b), -1.0), w)
                    if other not in reached:
                        reached[other] = step
                        nxt.append(other)
            if not nxt:
                break
            marks = ",".join("?" * len(nxt))
            got = {
                r[0]: r[1]
                for r in conn.execute(
                    f"SELECT id, embedding FROM memories WHERE id IN ({marks})", nxt
                )
            }
            frontier = [i for i in nxt if _unit(got.get(i)) is not None]
            if not frontier:
                break
            frontier_vecs = np.stack([_unit(got[i]) for i in frontier])
    marks = ",".join("?" * len(reached))
    rows = conn.execute(
        f"SELECT id, agent_id, timestamp FROM memories WHERE id IN ({marks}) "
        "ORDER BY utc_time(timestamp) DESC, id DESC",
        list(reached),
    ).fetchall()
    return {
        "view": "around",
        "center": memory_id,
        "hops": hops,
        "has_vector": start is not None,
        "k": K,
        "floor": FLOOR,
        **_points(conn, rows, similar, reached),
    }


# ---- The network of a folder, answered from the last picture
#
# Finding every memory's nearest takes about a second on a small server at several
# thousand memories, and agents write often, so a picture computed per request made
# opening the network slow almost every time. A folder's picture is kept per viewer;
# when the store has changed since, the kept one is answered at once and a new one is
# computed in the background for the next request. Only a picture never computed for
# that viewer (after a start, or for a folder not opened before) makes a request wait.

#: A kept picture is recomputed in the background at least this often, to catch a
#: record changed in place, which the signature below does not see.
PICTURE_SECONDS = 600
#: Pictures kept at once (viewer, folder and month). When one more is kept, the
#: least recently used of those that took no longer to draw goes (bug-1071).
PICTURE_MAX = 16

_pictures_lock = threading.Lock()
# (cache key, path, month) -> (signature, made at, picture, seconds it took to draw)
_pictures: dict[tuple, tuple] = {}
_refreshing: set[tuple] = set()


def _picture_signature(conn) -> tuple:
    """What a viewer's network is drawn from, cheaply: the memories, mentions and
    relations they can see (count, highest id and sum of ids of each)."""
    sig = [tuple(conn.execute("SELECT count(*), max(id), total(id) FROM memories").fetchone())]
    for table in ("entity_mentions", "relations"):
        try:
            sig.append(tuple(conn.execute(f"SELECT count(*), max(rowid), total(rowid) FROM {table}").fetchone()))
        except sqlite3.OperationalError:  # a store from before the table
            sig.append(None)
    return tuple(sig)


def _keep(at: tuple, sig: tuple, picture: dict, cost: float) -> None:
    """Keep ``picture``, which took ``cost`` seconds to draw.

    bug-1071: the least recently used picture went first, so a few requests for
    small folders, each drawn at once, pushed out the store's whole picture that took
    seconds, and the next viewer of it waited for it again. A picture now pushes out
    only one that took no longer to draw, and is not kept when every other did."""
    with _pictures_lock:
        _pictures.pop(at, None)
        _pictures[at] = (sig, time.monotonic(), picture, cost)
        while len(_pictures) > PICTURE_MAX:
            cheaper = next((k for k, v in _pictures.items() if k != at and v[3] <= cost), at)
            del _pictures[cheaper]


def _timed_folder(conn, path: list, month: str) -> tuple[dict, float]:
    """``folder``, and the seconds it took."""
    began = time.monotonic()
    picture = folder(conn, path, month)
    return picture, time.monotonic() - began


def _refresh(at: tuple, db_path: str, scope, path: list, month: str) -> None:
    """Compute one picture again on a connection of its own, narrowed as the request's was."""
    try:
        conn = store.open_store(db_path)
        try:
            if scope is not None:
                scope.apply(conn)
            with conn:
                sig = _picture_signature(conn)
                _keep(at, sig, *_timed_folder(conn, path, month))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - the kept picture stays; the next request tries again
        pass
    finally:
        with _pictures_lock:
            _refreshing.discard(at)


def folder_picture(conn, db_path: str, key: str, scope, path: list, month: str) -> dict:
    """``folder``, answered from the picture kept for this viewer (``key`` names the
    store and the viewer's scope, so a picture is never shown to another viewer)."""
    at = (key, json.dumps(path), month)
    sig = _picture_signature(conn)
    with _pictures_lock:
        kept = _pictures.get(at)
        if kept is not None:
            _pictures[at] = _pictures.pop(at)  # the most recently used goes last
            stale = kept[0] != sig or time.monotonic() - kept[1] >= PICTURE_SECONDS
            if stale and at not in _refreshing:
                _refreshing.add(at)
                threading.Thread(target=_refresh, args=(at, db_path, scope, path, month), daemon=True).start()
            return kept[2]
    picture, cost = _timed_folder(conn, path, month)
    _keep(at, sig, picture, cost)
    return picture


def warm(db_path: str, key: str, scope) -> None:
    """Start computing the whole store's picture for this viewer in the background,
    unless it is kept or under way: the page asks for the overview first, so the
    network is usually ready by the time it is opened."""
    at = (key, json.dumps([]), "")
    with _pictures_lock:
        if at in _pictures or at in _refreshing:
            return
        _refreshing.add(at)
    threading.Thread(target=_refresh, args=(at, db_path, scope, [], ""), daemon=True).start()


def clear_cache() -> None:
    """Drop the held vectors and pictures (tests, and a store that was replaced on disk)."""
    with _lock:
        _cache.clear()
    with _pictures_lock:
        _pictures.clear()
        _refreshing.clear()
