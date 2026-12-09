"""Read a tree of Markdown files into records.

Which files, how a file divides into memories, which frontmatter fields carry
the time and the category, how one note links to another: all of that is the
profile's. This module knows Markdown and files, and nothing about any one
memory tool.
"""

from __future__ import annotations

import fnmatch
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath

from cpersona.importer import frontmatter, screening
from cpersona.importer.records import (
    EMPTY,
    MODES,
    OUTSIDE_LINK,
    TIME_RECORDED,
    Link,
    Record,
    content_hash,
    normalise,
)

READER = "markdown-tree"
SPLIT_FILE = "file"
SPLIT_HEADING = "heading"

_PROFILE_DIR = Path(__file__).parent / "profiles"
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^[ \t]{0,3}(```+|~~~+)")
_WIKILINK = re.compile(r"\[\[([^\[\]|#\n]+)(?:#[^\[\]|\n]*)?(?:\|[^\[\]\n]*)?\]\]")


class ProfileError(ValueError):
    """The profile cannot be used as written."""


@dataclass(frozen=True)
class Profile:
    name: str
    version: int
    source: str
    mode: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    split: str
    heading_level: int
    id_template: str
    content_prefix: str
    id_fields: tuple[str, ...]
    fields: dict
    filename_date: re.Pattern | None
    links: str | None
    link_id: str | None
    index_file: str | None
    index_entry: re.Pattern | None
    tested_with: str


def available_profiles() -> list[str]:
    return sorted(path.stem for path in _PROFILE_DIR.glob("*.json"))


def load_profile(name_or_path: str) -> Profile:
    """A shipped profile by name, or a profile file by path."""
    shipped = name_or_path in available_profiles()
    path = _PROFILE_DIR / f"{name_or_path}.json" if shipped else Path(name_or_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProfileError(
            f"no profile named {name_or_path!r} (shipped: {', '.join(available_profiles())})"
        ) from None
    except (OSError, ValueError) as error:
        raise ProfileError(f"{path}: {error}") from None
    try:
        return _profile(raw)
    except (KeyError, TypeError, re.error) as error:
        raise ProfileError(f"{path}: {error!r}") from None


def _profile(raw: dict) -> Profile:
    if raw.get("reader") != READER:
        raise ProfileError(f"reader {raw.get('reader')!r} is not {READER!r}")
    if raw["mode"] not in MODES:
        raise ProfileError(f"mode {raw['mode']!r} is not one of {MODES}")
    split = raw.get("split", SPLIT_FILE)
    if split not in (SPLIT_FILE, SPLIT_HEADING):
        raise ProfileError(f"split {split!r} is not 'file' or 'heading'")
    index = raw.get("index") or {}
    filename_date = raw.get("filename_date")
    return Profile(
        name=raw["profile"],
        version=int(raw["version"]),
        source=raw["source"],
        mode=raw["mode"],
        include=tuple(raw["include"]),
        exclude=tuple(raw.get("exclude", ())),
        split=split,
        heading_level=int(raw.get("heading_level", 2)),
        id_template=raw["id"],
        content_prefix=raw.get("content_prefix", ""),
        id_fields=tuple(raw.get("id_fields", ())),
        fields={key: tuple(paths) for key, paths in raw.get("fields", {}).items()},
        filename_date=re.compile(filename_date) if filename_date else None,
        links=raw.get("links"),
        link_id=raw.get("link_id"),
        index_file=index.get("file"),
        index_entry=re.compile(index["entry"]) if index.get("entry") else None,
        tested_with=raw.get("tested_with", ""),
    )


@dataclass
class IndexCheck:
    """How the tool's own index file and the files beside it agree."""

    file: str
    entries: int = 0
    without_file: list[str] = field(default_factory=list)  # listed, but no such file was read
    not_listed: list[str] = field(default_factory=list)  # read, but the index does not name it

    def to_json(self) -> dict:
        return {
            "file": self.file,
            "entries": self.entries,
            "without_file": self.without_file,
            "not_listed": self.not_listed,
        }


@dataclass
class Tree:
    records: list[Record] = field(default_factory=list)
    files_read: int = 0
    skipped: list[dict] = field(default_factory=list)  # {"ref", "reason"}
    #: Ids more than one part of the folder gives. The first in path order is the
    #: record; which file that is changes when a file is added or renamed.
    contested: set[str] = field(default_factory=set)
    frontmatter_partial: list[str] = field(default_factory=list)
    in_source: dict = field(default_factory=dict)  # field name -> records whose source had it
    index: IndexCheck | None = None


def _timestamp(value: str) -> str | None:
    """An ISO 8601 time with an offset, or None when ``value`` is not a time.

    A time without a zone is read as UTC, and a bare date as that day's start:
    the source gave no more than that, and a guessed local zone would be a
    second invention on top of it.
    """
    value = value.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            day = date.fromisoformat(value)
            moment = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        else:
            moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.isoformat()


def _anchor(heading: str, seen: dict[str, int], position: int) -> str:
    slug = unicodedata.normalize("NFC", heading).strip().lower()
    slug = re.sub(r"[^\w\- ]", "", slug).replace(" ", "-") or f"section-{position}"
    count = seen.get(slug, 0)
    seen[slug] = count + 1
    return slug if not count else f"{slug}-{count}"


def _sections(body: str, level: int) -> list[tuple[str, str]]:
    """(heading text, section text) pairs; the text before the first heading has heading ""."""
    out: list[tuple[str, list[str]]] = [("", [])]
    fence = None
    for line in body.split("\n"):
        opened = _FENCE.match(line)
        if opened:
            mark = opened.group(1)[0]
            fence = None if fence == mark else (fence or mark)
        heading = None if fence else _HEADING.match(line)
        if heading and len(heading.group(1)) <= level:
            out.append((heading.group(2), [line]))
        else:
            out[-1][1].append(line)
    return [(title, "\n".join(lines)) for title, lines in out]


def _first(front: frontmatter.Frontmatter, paths: tuple[str, ...]) -> str | None:
    for path in paths:
        value = front.get(path)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _matches(rel: str, patterns: tuple[str, ...]) -> bool:
    name = PurePosixPath(rel).name
    return any(fnmatch.fnmatchcase(rel, pattern) or fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _files(root: Path, profile: Profile) -> list[tuple[str, Path]]:
    found: dict[str, Path] = {}
    for pattern in profile.include:
        for path in root.glob(pattern):
            if path.is_file():
                found[path.relative_to(root).as_posix()] = path
    return sorted((rel, path) for rel, path in found.items() if not _matches(rel, profile.exclude))


def read_tree(root: Path, profile: Profile) -> Tree:
    """Every record the profile finds under ``root``, in path order."""
    root = root.resolve()
    tree = Tree(in_source={name: 0 for name in profile.fields})
    seen_ids: set[str] = set()
    by_stem: dict[str, str] = {}  # what a link may name -> the id of the file's first record
    pending_links: list[tuple[Record, list[str]]] = []
    read_refs: set[str] = set()

    for rel, path in _files(root, profile):
        # A link out of the tree would read a file the user did not point at.
        if not path.resolve().is_relative_to(root):
            tree.skipped.append({"ref": rel, "reason": OUTSIDE_LINK})
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            tree.skipped.append({"ref": rel, "reason": "not UTF-8 text"})
            continue
        except OSError as error:
            tree.skipped.append({"ref": rel, "reason": f"could not be read ({error.strerror or error})"})
            continue
        tree.files_read += 1
        read_refs.add(rel)
        text = normalise(raw)
        if not text:
            tree.skipped.append({"ref": rel, "reason": EMPTY})
            continue
        front, body = frontmatter.parse(text)
        if front.partial:
            tree.frontmatter_partial.append(rel)
        stem = PurePosixPath(rel).stem
        if profile.split == SPLIT_FILE:
            parts = [("", "", text)]
        else:
            seen_anchors: dict[str, int] = {}
            head = text[: len(text) - len(body)] if front.present else ""
            parts = []
            for position, (title, section) in enumerate(_sections(body, profile.heading_level)):
                section = normalise((head + section) if not title else section)
                if section:
                    anchor = _anchor(title, seen_anchors, position) if title else ""
                    parts.append((title, anchor, section))

        first_of_file = True
        for title, anchor, section in parts:
            ref = f"{rel}#{anchor}" if anchor else rel
            values = {"relpath": rel, "stem": stem, "anchor": anchor}
            own_id = _first(front, profile.id_fields) if profile.split == SPLIT_FILE else None
            record_id = own_id or profile.id_template.format(**values).rstrip("#")
            if record_id in seen_ids:
                tree.skipped.append({"ref": ref, "reason": f"same id as an earlier record ({record_id})"})
                tree.contested.add(record_id)
                continue
            seen_ids.add(record_id)
            record = Record(
                id=record_id,
                ref=ref,
                text=section,
                content_hash=content_hash(section),
                content_prefix=profile.content_prefix.format(**values),
                held=screening.scan(section),
            )
            # The file's frontmatter describes the file, so in a file cut into
            # sections it is the first section's and nobody else's.
            if first_of_file:
                _carry_fields(record, front, profile, rel, tree)
                by_stem.setdefault(stem, record_id)
                by_stem.setdefault(rel, record_id)
                by_stem.setdefault(str(PurePosixPath(rel).with_suffix("")), record_id)
                first_of_file = False
            if title and not record.title:
                record.title = title
            if profile.links == "wikilink":
                targets = list(dict.fromkeys(match.group(1).strip() for match in _WIKILINK.finditer(section)))
                pending_links.append((record, [target for target in targets if target]))
            tree.records.append(record)

    for record, targets in pending_links:
        for target in targets:
            target_id = by_stem.get(target)
            if target_id != record.id:
                record.links.append(Link(target, target_id))

    if profile.index_file:
        tree.index = _check_index(root, profile, read_refs)
    return tree


def _carry_fields(record: Record, front: frontmatter.Frontmatter, profile: Profile, rel: str, tree: Tree) -> None:
    for name in ("category", "title", "summary"):
        value = _first(front, profile.fields.get(name, ()))
        if value:
            tree.in_source[name] += 1
            setattr(record, name, value)
    stamp = _first(front, profile.fields.get("timestamp", ()))
    if not stamp and profile.filename_date:
        named = profile.filename_date.search(PurePosixPath(rel).name)
        stamp = named.group(1) if named else None
    if stamp:
        tree.in_source["timestamp"] = tree.in_source.get("timestamp", 0) + 1
        moment = _timestamp(stamp)
        if moment:
            record.timestamp, record.time_source = moment, TIME_RECORDED


def _check_index(root: Path, profile: Profile, read_refs: set[str]) -> IndexCheck:
    check = IndexCheck(profile.index_file)
    try:
        lines = (root / profile.index_file).read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError):
        return check
    listed: set[str] = set()
    for line in lines:
        entry = profile.index_entry.match(line) if profile.index_entry else None
        if entry:
            check.entries += 1
            listed.add(entry.group("path"))
    check.without_file = sorted(listed - read_refs)
    check.not_listed = sorted(read_refs - listed)
    return check
