"""Copy a store for a test, without the space its deleted rows left behind."""

import sqlite3


def copy_store(source, path) -> str:
    """Write a compact copy of ``source`` to ``path``, which must not exist yet.

    The suite shares one database, and tests that fill it and then delete their
    rows leave free pages in it. ``Connection.backup`` copies those pages too:
    each test that copied the store this way wrote about 96 MB for a handful of
    rows, and a full run left 3.6 GB in the temporary folder. ``VACUUM INTO``
    writes only the pages in use.
    """
    src = sqlite3.connect(source)
    try:
        src.execute("VACUUM INTO ?", (str(path),))
    finally:
        src.close()
    return str(path)
