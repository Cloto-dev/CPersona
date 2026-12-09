"""Input-size bounds in ``cpersona.utils`` (2.7.0a2).

bug-953: the annotation strip ran a pattern whose greedy body runs to the next ']'
(or the end of the text) from every opening it tries, so text made of many openings
cost the square of its length, before any cap applied.

bug-1008: the strip's slow path held the kept text as a list of one-character
strings, one object per character of uncapped input.

bug-957: the surrogate pre-scan built the full path of every value, so a long key
holding many children was copied once per child.

bug-966: the exclusion prefix walk could shorten the row's head by one character a
pass, each pass comparing the head again character by character.

Each fix keeps every result: the functions as they were are kept here, verbatim, as
the oracles the new ones are compared with.
"""

import bisect
import os
import random
import re
import sys
import tracemalloc

import pytest

from cpersona import utils

# --------------------------------------------------------------------------
# The functions as they were (07c0432), verbatim, as oracles
# --------------------------------------------------------------------------

_OLD_MEMORY_ANNOTATION_PATTERN = re.compile(r"\[Memory from [^\]]+\]\s*")
_OLD_ANNOTATION_OPEN = "[Memory from "


def _old_strip_annotations(content: str) -> str:
    original = content
    content = _OLD_MEMORY_ANNOTATION_PATTERN.sub("", content)
    if not _OLD_MEMORY_ANNOTATION_PATTERN.search(content):
        return content
    reach = len(_OLD_ANNOTATION_OPEN) - 1
    kept: list[str] = []
    region = 0
    after_removal = False
    pieces = original.split("]")
    for i, piece in enumerate(pieces):
        if after_removal:
            piece = piece.lstrip()
            after_removal = False
        if i == len(pieces) - 1:
            kept.extend(piece)
            break
        base = max(region, len(kept) - reach)
        carried = len(kept) - base
        look = "".join(kept[base:]) + piece
        start = look.find(_OLD_ANNOTATION_OPEN)
        if start != -1 and start + len(_OLD_ANNOTATION_OPEN) < len(look):
            if start < carried:
                del kept[base + start:]
            else:
                kept.extend(piece[: start - carried])
            after_removal = True
        else:
            kept.extend(piece)
            kept.append("]")
            region = len(kept)
    return "".join(kept)


def _old_lone_surrogate_issue(**fields: object) -> str | None:
    for name, value in fields.items():
        if not isinstance(value, str):
            continue
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            return (
                f"{name} holds a lone UTF-16 surrogate (U+{ord(value[exc.start]):04X} at "
                f"position {exc.start}), half of a character that cannot be stored or "
                "searched; send the whole character"
            )
    return None


def _old_lone_surrogate_in(arguments: dict) -> str | None:
    pending: list[tuple[str, object]] = [("", arguments)]
    while pending:
        path, value = pending.pop()
        if isinstance(value, str):
            issue = _old_lone_surrogate_issue(**{path: value})
            if issue:
                return issue
        elif isinstance(value, dict):
            children = []
            for key, item in value.items():
                if isinstance(key, str):
                    issue = _old_lone_surrogate_issue(**{f"a key in {path or 'the arguments'}": key})
                    if issue:
                        return issue
                children.append((f"{path}.{key}" if path else str(key), item))
            pending.extend(reversed(children))
        elif isinstance(value, (list, tuple)):
            pending.extend(reversed([(f"{path}[{i}]", item) for i, item in enumerate(value)]))
    return None


_OLD_EXCLUDE_PREFIX_MIN_CHARS = 32


class _OldExcludeSet(frozenset):
    def __new__(cls, entries=()):
        self = super().__new__(cls, entries)
        self.prefix_entries = sorted(e for e in self if len(e) >= _OLD_EXCLUDE_PREFIX_MIN_CHARS)
        return self


def _old_content_excluded(content: str, exclude_set: set[str]) -> bool:
    if not exclude_set:
        return False
    normalized = content.strip().lower()
    if not normalized:
        return False
    index = exclude_set if isinstance(exclude_set, _OldExcludeSet) else _OldExcludeSet(exclude_set)
    if normalized in index:
        return True
    prefixed = index.prefix_entries
    if not prefixed:
        return False
    at = bisect.bisect_left(prefixed, normalized)
    if at < len(prefixed) and prefixed[at].startswith(normalized):
        return True
    head = normalized
    while len(head) >= _OLD_EXCLUDE_PREFIX_MIN_CHARS:
        at = bisect.bisect_right(prefixed, head) - 1
        if at < 0:
            return False
        nearest = prefixed[at]
        if head.startswith(nearest):
            return True
        head = head[: len(os.path.commonprefix((head, nearest)))]
    return False


def _peak_bytes(fn, *args):
    """``fn(*args)`` and the most memory traced as allocated at once while it ran."""
    tracemalloc.start()
    try:
        result = fn(*args)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return result, peak


# --------------------------------------------------------------------------
# bug-953: the annotation strip does work linear in the content
# --------------------------------------------------------------------------

_OPEN = _OLD_ANNOTATION_OPEN


def _pattern_steps(text: str, pos: int, first_only: bool) -> int:
    """Characters the annotation pattern's body runs over in one search of ``text``.

    sre tries the pattern at every opening from ``pos`` on. Its greedy body runs to
    the next ']' or, when there is none, to the end of the text and back, so each
    try costs that distance; after a match the search goes on past it.
    """
    steps = 0
    at = pos
    while (start := str.find(text, _OPEN, at)) != -1:
        close = str.find(text, "]", start + len(_OPEN))
        steps += (len(text) if close == -1 else close) - start
        if close > start + len(_OPEN):
            if first_only:
                break
            at = close + 1
        else:
            at = start + 1
    return steps


class _MeteredPattern:
    """Stands in for the annotation pattern and adds up what each call makes sre scan."""

    def __init__(self, pattern):
        self._pattern = pattern
        self.steps = 0

    def sub(self, repl, string, count=0):
        self.steps += _pattern_steps(string, 0, first_only=bool(count == 1))
        return self._pattern.sub(repl, string, count)

    def search(self, string, pos=0, *args):
        self.steps += _pattern_steps(string, pos, first_only=True)
        return self._pattern.search(string, pos, *args)

    def finditer(self, string, pos=0, *args):
        self.steps += _pattern_steps(string, pos, first_only=False)
        return self._pattern.finditer(string, pos, *args)

    def findall(self, string, pos=0, *args):
        self.steps += _pattern_steps(string, pos, first_only=False)
        return self._pattern.findall(string, pos, *args)

    def match(self, string, pos=0, *args):
        if str.startswith(string, _OPEN, pos):
            close = str.find(string, "]", pos + len(_OPEN))
            self.steps += (len(string) if close == -1 else close) - pos
        return self._pattern.match(string, pos, *args)

    def __getattr__(self, name):
        return getattr(self._pattern, name)


class _MeteredText(str):
    """A text that counts the characters its own ``find`` calls run over and its slices copy."""

    scanned = 0

    def find(self, sub, start=None, end=None):
        begin = 0 if start is None else start
        stop = len(self) if end is None else end
        found = str.find(self, sub, begin, stop)
        self.scanned += (stop if found == -1 else found + len(sub)) - begin
        return found

    def __getitem__(self, key):
        piece = str.__getitem__(self, key)
        self.scanned += len(piece)
        return piece


# Text made of many openings sharing one tail with no ']' after them: every opening
# a search tries runs to the end of the text. The last one is many closed
# annotations: work done once per annotation must not reach to the end of the text.
_MANY_OPENINGS = [
    _OPEN * 2000,
    "[Memory fr[Memory from a] om b] " + _OPEN * 2000,
    "[Memory from a] " + _OPEN * 2000 + "x",
    (_OPEN + "x") * 2000,
    "]" + "[Memory from [Memory from " * 1000,
    "[Memory from a] " * 2000,
    "[Memory fr[Memory from a] om b] " + "[Memory from a] x" * 2000,
]


@pytest.mark.parametrize("text", _MANY_OPENINGS, ids=range(len(_MANY_OPENINGS)))
def test_bug_953_stripping_annotations_scans_the_content_a_bounded_number_of_times(monkeypatch, text):
    expected = _old_strip_annotations(text)
    pattern = _MeteredPattern(utils._MEMORY_ANNOTATION_PATTERN)
    monkeypatch.setattr(utils, "_MEMORY_ANNOTATION_PATTERN", pattern)
    metered = _MeteredText(text)

    stripped = utils._strip_annotations(metered)

    work = pattern.steps + metered.scanned
    assert work <= 4 * len(text) + 64, (
        f"stripping {len(text)} characters scanned {work}: every opening is scanned to "
        "the end of the text again"
    )
    assert stripped == expected


_PIECES = [
    "[Memory from ", "[Memory fr", "[Memory", "[", "Memory from ", "om ", "a", "b",
    "]", "]", "] ", " ", "\n", "\t", "\x1c", "\x85", "\u3000", "\u00a0", "字", "😀", "\ud83d", "\ude00",
    "keep", "[Memory from]", "[Memory from ]",
]


def _annotated_texts(seed: int, count: int):
    rng = random.Random(seed)
    for _ in range(count):
        yield "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 40)))


_EDGE_TEXTS = [
    "",
    " ",
    "]",
    "[Memory from ]",
    "[Memory from ] x",
    "[Memory from a]",
    "[Memory from a]   \n keep",
    "keep [Memory from a]",
    "[Memory from abc",
    "[Memory from abc [Memory from",
    "[Memory fr[Memory from a] om b] keep this",
    "[Memory fr[Memory fr[Memory from a] om b] om c] keep",
    "[Memory from [Memory from a]]",
    "[Memory from a]] keep",
    "[Memory fr" * 5 + "[Memory from a]" + " om b]" * 5 + " keep",
    "[Memory fr[Memory from a] om ]",
    "[Memory fr[Memory from a]\u3000om b]\u00a0keep",
    "\ud83d[Memory from 😀]\ude00",
    "字[Memory fr[Memory from 字] om 字]字",
]


def test_bug_953_stripping_annotations_gives_the_text_it_gave_before():
    for text in [*_EDGE_TEXTS, *_annotated_texts(953, 6000)]:
        assert utils._strip_annotations(text) == _old_strip_annotations(text), repr(text)


def test_bug_953_the_write_seam_still_strips_what_one_pass_leaves():
    # One pass would assemble '[Memory from b] ' out of the text around the first.
    assert utils.sanitize_content_with_flag("[Memory fr[Memory from a] om b] keep this") == ("keep this", False)
    assert utils.sanitize_content_with_flag("[Memory from x]  " + "y" * 20) == ("y" * 20, False)


# --------------------------------------------------------------------------
# bug-1008: the slow path holds slices of the text, not its characters
# --------------------------------------------------------------------------


def test_bug_1008_the_slow_path_does_not_hold_one_object_per_character():
    # One pass leaves an annotation, so the slow path runs; the long tail holds no ']'.
    text = "[Memory fr[Memory from a] om b]" + "字" * 100_000
    expected = _old_strip_annotations(text)

    stripped, peak = _peak_bytes(utils._strip_annotations, text)

    assert stripped == expected
    assert peak <= 6 * sys.getsizeof(text), (
        f"stripping a text of {sys.getsizeof(text)} bytes held {peak} bytes at once: "
        "the kept text is a list of one-character strings"
    )


def test_bug_1008_a_text_dense_in_brackets_is_not_held_per_piece():
    # Every other character closes a piece; the slow path still runs.
    text = "[Memory fr[Memory from a] om b]" + "字]" * 50_000
    expected = _old_strip_annotations(text)

    stripped, peak = _peak_bytes(utils._strip_annotations, text)

    assert stripped == expected
    assert peak <= 6 * sys.getsizeof(text), (
        f"stripping a text of {sys.getsizeof(text)} bytes held {peak} bytes at once"
    )


@pytest.mark.parametrize("kept", ["xy", "字字"], ids=["ascii", "cjk"])
def test_bug_1008_a_text_that_removes_many_annotations_is_not_held_per_range(kept):
    # The slow path runs and removes an annotation after every few kept characters,
    # so the kept text is many short ranges that do not touch.
    text = "[Memory fr[Memory from a] om b]" + (kept + "[Memory from a]") * 20_000
    expected = _old_strip_annotations(text)

    stripped, peak = _peak_bytes(utils._strip_annotations, text)

    assert stripped == expected
    assert peak <= 6 * sys.getsizeof(text), (
        f"stripping a text of {sys.getsizeof(text)} bytes held {peak} bytes at once: "
        "the kept text is held as many small objects"
    )


# --------------------------------------------------------------------------
# bug-957: the surrogate pre-scan copies no key path per child
# --------------------------------------------------------------------------

_LONG_KEY = "k" * 20_000


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"op": "x", "args": {_LONG_KEY: [0] * 500}}, id="list-items"),
        pytest.param({"op": "x", "args": {_LONG_KEY: {f"f{i}": 0 for i in range(500)}}}, id="object-keys"),
        pytest.param({"op": "x", "args": {_LONG_KEY: [{"a": [0, 1], "b": "fine"}] * 200}}, id="nested"),
    ],
)
def test_bug_957_the_surrogate_scan_does_not_copy_the_path_for_each_child(arguments):
    assert _old_lone_surrogate_in(arguments) is None

    issue, peak = _peak_bytes(utils.lone_surrogate_in, arguments)

    assert issue is None
    assert peak < len(_LONG_KEY), (
        f"scanning the arguments held {peak} bytes at once, more than one copy of a "
        f"{len(_LONG_KEY)}-character key: its path is copied for every child"
    )


def test_bug_957_a_refusal_still_names_the_full_path():
    arguments = {"args": {_LONG_KEY: [0, {"name": "fine"}, {"name": "x\udfff"}]}}

    issue = utils.lone_surrogate_in(arguments)

    assert issue == _old_lone_surrogate_in(arguments)
    assert issue.startswith(f"args.{_LONG_KEY}[2].name holds a lone UTF-16 surrogate (U+DFFF at position 1)")


_KEYS = ["", "a", "b", "x.y", "[0]", "😀", "k\ud800", "\udfffk", 0, 7, None, ("t", 1)]
_STRINGS = ["", "fine", "😀", "字", "\ud83dabc", "abc\ude00", "a\ud83d\ude00b", "\udfff", "a\ud800\ud800"]


def _arguments(rng: random.Random, depth: int):
    roll = rng.random()
    if depth <= 0 or roll < 0.3:
        return rng.choice([*_STRINGS, *_STRINGS, 0, 1.5, None, True])
    if roll < 0.65:
        return {rng.choice(_KEYS): _arguments(rng, depth - 1) for _ in range(rng.randint(0, 4))}
    items = [_arguments(rng, depth - 1) for _ in range(rng.randint(0, 4))]
    return tuple(items) if rng.random() < 0.2 else items


def test_bug_957_every_refusal_is_the_one_it_was():
    rng = random.Random(957)
    cases = [
        {},
        {"": "\ud800"},
        {"": {"": "\ud800"}},
        {"": {"x": {"y": "\udfff"}}},
        {"a": ["fine", "\ud800tail"]},
        {"a": ["fine", "head\udfff"]},
        {"\ud800": "fine", "b": "\udfff"},
        {"b": "\udfff", "\ud800": "fine"},
        {"a": {"\ud800": 1}},
        {0: {"x": "\ud800"}},
        {"a": ("t", ["\ud800"])},
        {"a": [[["😀", "\ude00"]]]},
    ]
    cases += [{"root": _arguments(rng, 4)} for _ in range(3000)]
    cases += [_arguments(rng, 4) for _ in range(1000)]
    for arguments in cases:
        assert utils.lone_surrogate_in(arguments) == _old_lone_surrogate_in(arguments), repr(arguments)


# --------------------------------------------------------------------------
# bug-966: one exclusion check costs the same whatever the entries hold
# --------------------------------------------------------------------------


def _counted(fn, *args):
    """``fn(*args)``, the Python lines it ran and the builtins it called, callees included."""
    lines = calls = 0

    def tracer(frame, event, arg):
        nonlocal lines
        if event == "line":
            lines += 1
        return tracer

    def profiler(frame, event, arg):
        nonlocal calls
        if event == "c_call":
            calls += 1

    trace, profile = sys.gettrace(), sys.getprofile()
    sys.settrace(tracer)
    sys.setprofile(profiler)
    try:
        result = fn(*args)
    finally:
        sys.setprofile(profile)
        sys.settrace(trace)
    return result, lines, calls


def test_bug_966_an_exclusion_check_does_not_walk_the_row_one_character_a_pass():
    length = 400
    floor = utils.EXCLUDE_PREFIX_MIN_CHARS
    # Each entry agrees with the row one character further than the last, and none
    # is a prefix of it.
    entries = ["a" * k + "0" for k in range(floor, length)]
    row = "a" * length + "z"
    index = utils.ExcludeSet(entries)
    assert _old_content_excluded(row, _OldExcludeSet(entries)) is False

    excluded, lines, calls = _counted(utils._content_excluded, row, index)

    assert excluded is False
    assert lines <= 40 and calls <= 30, (
        f"one exclusion check of a {len(row)}-character row ran {lines} lines and "
        f"{calls} builtin calls: the walk shortens the row one character a pass"
    )


def test_bug_966_an_entry_the_row_starts_with_is_still_found_past_a_long_chain():
    floor = utils.EXCLUDE_PREFIX_MIN_CHARS
    entries = ["a" * k + "0" for k in range(floor, 400)] + ["a" * floor]
    row = "a" * 400 + "z"
    index = utils.ExcludeSet(entries)

    excluded, lines, calls = _counted(utils._content_excluded, row, index)

    assert excluded is True
    assert lines <= 40 and calls <= 30, (lines, calls)


def _exclusion_cases(seed: int):
    rng = random.Random(seed)
    alphabet = "ab"
    for _ in range(400):
        stem = "".join(rng.choice(alphabet) for _ in range(rng.randint(20, 60)))
        entries = set()
        for _ in range(rng.randint(0, 16)):
            cut = rng.randint(0, len(stem))
            tail = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
            entries.add(stem[:cut] + tail)
        entries.discard("")
        rows = []
        for _ in range(12):
            cut = rng.randint(0, len(stem))
            rows.append(stem[:cut] + "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12))))
        yield entries, rows


def test_bug_966_every_answer_is_the_one_it_was():
    for entries, rows in _exclusion_cases(966):
        new_index, old_index = utils.ExcludeSet(entries), _OldExcludeSet(entries)
        for row in [*rows, "", "  ", *entries]:
            expected = _old_content_excluded(row, old_index)
            assert utils._content_excluded(row, new_index) is expected, (row, sorted(entries))
            assert utils._content_excluded(row.upper() + "  ", set(entries)) is expected
