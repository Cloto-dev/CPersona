"""The interchange format every reader produces.

It is deliberately not CPersona's own export format: that one follows the
storage layout, and a migration tool tied to it would have to change whenever
the layout does. This one says only what a source held.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass, field

FORMAT = "cpersona-import"
FORMAT_VERSION = 1

# Where a record's time came from. A date an assistant wrote into its own
# export is "claimed": it may be invented, so it never becomes the timestamp.
TIME_RECORDED = "recorded"
TIME_CLAIMED = "claimed"
TIME_NONE = "none"

MODE_INDEX = "index"  # the source stays the original; the record is a copy rebuilt from it
MODE_IMPORT = "import"  # CPersona becomes the original
#: Why a file was passed over, where the reason says it holds no record at all:
#: nothing can have moved into such a file.
EMPTY = "empty"
OUTSIDE_LINK = "a link that leaves the folder"
HOLDS_NO_RECORD = frozenset({EMPTY, OUTSIDE_LINK})

MODES = (MODE_INDEX, MODE_IMPORT)


def normalise(text: str) -> str:
    """The form of a text that is hashed and compared.

    Two copies of one note that differ only in line endings, Unicode
    composition or surrounding blank space are the same note.
    """
    text = text.removeprefix("\uFEFF").replace("\r\n", "\n").replace("\r", "\n")
    return unicodedata.normalize("NFC", text).strip()


def content_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(normalise(text).encode("utf-8")).hexdigest()


def root_mark(path: str) -> str:
    """A mark for the folder a run read, from its full path.

    A digest, not the path: the mark is stored with every record, and only has
    to be the same for the same folder and different for another one.
    """
    return "sha256:" + hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()[:24]


@dataclass(frozen=True)
class Finding:
    """One line of a record that the screening would not pass on unasked."""

    line: int  # 1-based, within the record's text
    reason: str
    detail: str

    def to_json(self) -> dict:
        return {"line": self.line, "reason": self.reason, "detail": self.detail}


@dataclass(frozen=True)
class Link:
    target: str  # as written in the source
    target_id: str | None  # the record it names, when that record is in the same run

    def to_json(self) -> dict:
        return {"target": self.target, "target_id": self.target_id}


@dataclass
class Record:
    id: str  # fixed the first time the record is seen; a later move changes ``ref`` only
    ref: str  # where it is now: path relative to the source root, plus "#anchor" for a section
    text: str  # normalised
    content_hash: str
    timestamp: str | None = None  # ISO 8601 with an offset, only when a machine recorded it
    time_source: str = TIME_NONE
    claimed_date: str | None = None
    category: str | None = None
    title: str | None = None
    summary: str | None = None
    links: list[Link] = field(default_factory=list)
    held: list[Finding] = field(default_factory=list)
    content_prefix: str = ""
    # The store's row that holds this record as it reads now, once a run has
    # written it or found it there. A later run looks at that row.
    row_id: int | None = None

    def to_json(self, run: "Run") -> dict:
        return {
            "id": self.id,
            "ref": self.ref,
            "provenance_line": run.provenance_line(self),
            "text": self.text,
            "content_hash": self.content_hash,
            "timestamp": self.timestamp,
            "time_source": self.time_source,
            "claimed_date": self.claimed_date,
            "category": self.category,
            "title": self.title,
            "summary": self.summary,
            "links": [link.to_json() for link in self.links],
            "metadata": run.metadata(self),
            "held": [finding.to_json() for finding in self.held],
            "row_id": self.row_id,
        }


@dataclass(frozen=True)
class Run:
    """What one conversion run is: which source, read how, on which day."""

    source: str
    profile: str
    profile_version: int
    mode: str
    date: str  # YYYY-MM-DD
    # Which folder was read, as an opaque mark (``root_mark``). Two folders one
    # tool wrote hold files of the same names, so the records of both carry the
    # same ids and the same source; this is what tells their rows apart.
    root: str = ""

    @property
    def batch(self) -> str:
        # Every record of one run carries it, so the run can be found, and
        # removed, as a whole.
        return f"{self.profile}-{self.date}"

    def header(self) -> dict:
        out = {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "source": self.source,
            "profile": self.profile,
            "profile_version": self.profile_version,
            "mode": self.mode,
            "date": self.date,
            "batch": self.batch,
        }
        if self.root:
            out["root"] = self.root
        return out

    def provenance_line(self, record: Record) -> str:
        """The first line of the stored content.

        Recall returns content, not metadata, so the only provenance an agent
        sees at recall time is what the content itself says.
        """
        if self.mode == MODE_INDEX:
            said = f"(indexed from {self.source}, {record.ref}, {self.date})"
        else:
            said = f"(imported from {self.source}, {self.date})"
        return record.content_prefix + said

    def content(self, record: Record) -> str:
        return self.provenance_line(record) + "\n" + record.text

    def metadata(self, record: Record) -> dict:
        imported_from = {
            "source": self.source,
            "ref": record.ref,
            "mode": self.mode,
            "batch": self.batch,
            "profile": self.profile,
            "profile_version": self.profile_version,
            "content_hash": record.content_hash,
            # A record without a time of its own is dated when it was written to
            # the store; this says that date is not the memory's.
            "time_source": record.time_source,
        }
        if self.root:
            imported_from["root"] = self.root
        out: dict = {"imported_from": imported_from}
        if record.claimed_date:
            out["claimed_date"] = record.claimed_date
        return out
