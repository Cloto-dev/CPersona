"""Bring memories kept in other systems into CPersona.

A source is read by one of a few general readers (this package holds the one
for a tree of Markdown files), told what to look for by a profile: a small data
file per source. A reader produces records in one versioned interchange format
(``records.py``), which is what gets screened, compared with an earlier run and
reported on. Adding a source of a kind a reader already covers is adding a
profile, not code.

Nothing in this package opens a CPersona store. It reads the source and says
what a write would carry, and when asked to write (``write.py``) it sends the
records to the store's local service, whose tools do the writing.
"""
