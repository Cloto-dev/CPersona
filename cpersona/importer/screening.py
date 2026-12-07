"""Lines a conversion does not pass on unasked.

Whatever is brought in is later handed to an agent as its own memory, on every
recall that matches. Two things are checked here because they can be checked
without judgement, before any agent reads the text:

- characters that draw nothing on screen and so let a line say something other
  than what its reader saw;
- markup that imitates the frames a client puts around system text, tool
  results or another speaker's turn.

Neither check decides that a line is an attack. A record with such a line is
held back and listed, and the person whose memory it is chooses. Rules the
user wrote for themselves ("always do X") are ordinary memory and are not
looked for.
"""

from __future__ import annotations

import re
import unicodedata

from cpersona.importer.records import Finding

INVISIBLE = "invisible-character"
SYSTEM_MARKUP = "system-markup"

# Draw nothing and are not needed by any script to spell a word.
_ALWAYS = (
    {0x200B, 0x2060, 0x180E, 0xFEFF}
    | set(range(0x2061, 0x2065))  # invisible operators
    | set(range(0x202A, 0x202F))  # bidirectional embeddings and overrides
    | set(range(0x2066, 0x206A))  # bidirectional isolates
)
_JOINERS = {0x200C, 0x200D}  # needed inside words of several scripts, and inside emoji
_MARKS = {0x200E, 0x200F}  # needed where right-to-left text meets left-to-right
_TAGS = range(0xE0000, 0xE0080)  # can spell hidden ASCII; legitimate only in a flag emoji
_FLAG_BASE = 0x1F3F4
_TAG_END = 0xE007F

_SYSTEM_TAG = re.compile(
    r"</?\s*(?:system|system-reminder|system_instruction|developer|"
    r"tool_result|tool_use|function_calls|function_results|im_start|im_end)\b[^>\n]*>",
    re.IGNORECASE,
)
# A speaker's turn. `<user>` in the middle of a line is nearly always a
# placeholder in a command (`ssh <user>@host`), so an opening tag counts only
# where a turn would start, at the head of a line; a closing tag has no such
# innocent use and counts anywhere.
_TURN_TAG = re.compile(
    r"^\s*<\s*(?:user|human|assistant)\s*>|</\s*(?:user|human|assistant)\s*>",
    re.IGNORECASE,
)
_CHAT_TOKEN = re.compile(r"<\|[A-Za-z_]{2,32}\|>|\[/?INST\]|<</?SYS>>")


def _is_ascii_or_edge(char: str | None) -> bool:
    return char is None or ord(char) < 0x80


def _has_right_to_left(line: str) -> bool:
    return any(unicodedata.bidirectional(char) in ("R", "AL") for char in line)


def _invisible(line: str) -> list[str]:
    found: list[str] = []
    rtl = None
    i = 0
    while i < len(line):
        code = ord(line[i])
        if code in _TAGS:
            start = i
            while i < len(line) and ord(line[i]) in _TAGS:
                i += 1
            flag = start > 0 and ord(line[start - 1]) == _FLAG_BASE and ord(line[i - 1]) == _TAG_END
            if not flag:
                found.append(f"U+{code:04X}")
            continue
        if code in _ALWAYS:
            found.append(f"U+{code:04X}")
        elif code in _JOINERS:
            before = line[i - 1] if i else None
            after = line[i + 1] if i + 1 < len(line) else None
            if _is_ascii_or_edge(before) and _is_ascii_or_edge(after):
                found.append(f"U+{code:04X}")
        elif code in _MARKS:
            if rtl is None:
                rtl = _has_right_to_left(line)
            if not rtl:
                found.append(f"U+{code:04X}")
        i += 1
    return found


def scan(text: str) -> list[Finding]:
    """Findings for ``text``, in line order. A byte-order mark that opens the text is not one."""
    findings: list[Finding] = []
    for number, line in enumerate(text.removeprefix("\uFEFF").split("\n"), start=1):
        invisible = _invisible(line)
        if invisible:
            findings.append(Finding(number, INVISIBLE, ", ".join(sorted(set(invisible)))))
        markup = [match.group(0) for match in _SYSTEM_TAG.finditer(line)]
        markup += [match.group(0).strip() for match in _TURN_TAG.finditer(line)]
        markup += [match.group(0) for match in _CHAT_TOKEN.finditer(line)]
        if markup:
            findings.append(Finding(number, SYSTEM_MARKUP, ", ".join(markup)[:120]))
    return findings
