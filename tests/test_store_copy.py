"""The copy tests take of the shared store keeps its rows and drops its free pages."""

import os
import sqlite3

from store_copy import copy_store


def test_a_copy_keeps_the_rows_and_leaves_the_free_pages_behind(tmp_path):
    source = tmp_path / "source.db"
    db = sqlite3.connect(source)
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body BLOB)")
    db.execute("PRAGMA user_version = 7")
    db.execute("INSERT INTO t VALUES (5, 'kept')")
    db.executemany("INSERT INTO t (body) VALUES (zeroblob(65536))", [()] * 32)
    db.execute("DELETE FROM t WHERE body <> 'kept'")
    db.commit()
    assert db.execute("PRAGMA freelist_count").fetchone()[0] > 400
    db.close()

    path = copy_store(source, tmp_path / "copy.db")

    copy = sqlite3.connect(path)
    assert copy.execute("SELECT id, body FROM t").fetchall() == [(5, "kept")]
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 7
    assert copy.execute("PRAGMA freelist_count").fetchone()[0] == 0
    copy.close()
    assert os.path.getsize(path) * 100 < os.path.getsize(source)
