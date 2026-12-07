"""Read the frontmatter block at the top of a Markdown file.

Only the part of YAML that memory tools write there: scalars, one level of
nesting, and lists of scalars. PyYAML is not a dependency of this package, and
a full YAML reader would be one for the sake of a handful of fields. Anything
outside that part is skipped and the block is reported as partly read, so a
field that was not carried over is counted instead of silently missing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

_FENCE = "---"


@dataclass
class Frontmatter:
    fields: dict = field(default_factory=dict)
    present: bool = False
    partial: bool = False  # something in the block was not read

    def get(self, dotted: str) -> str | list | None:
        value: object = self.fields
        for part in dotted.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value if isinstance(value, (str, list)) else None


def _scalar(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        out, i, body = [], 0, raw[1:-1]
        while i < len(body):
            if body[i] == "\\" and i + 1 < len(body):
                out.append({"n": "\n", "t": "\t"}.get(body[i + 1], body[i + 1]))
                i += 2
            else:
                out.append(body[i])
                i += 1
        return "".join(out)
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    return raw


def _value(raw: str) -> str | list:
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        return [_scalar(item) for item in inner.split(",")] if inner else []
    return _scalar(raw)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def parse(text: str) -> tuple[Frontmatter, str]:
    """Return the frontmatter of ``text`` and the text that follows it."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != _FENCE:
        return Frontmatter(), text
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == _FENCE)
    except StopIteration:
        return Frontmatter(), text  # an opening fence that is never closed is body text
    out = Frontmatter(present=True)
    block = lines[1:end]
    i = 0
    while i < len(block):
        line = block[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if _indent(line) or ":" not in line or line.startswith("- "):
            out.partial = True
            continue
        key, _, rest = line.partition(":")
        key, rest = key.strip(), rest.strip()
        children = []
        while i < len(block) and (not block[i].strip() or _indent(block[i])):
            if block[i].strip():
                children.append(block[i])
            i += 1
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            joiner = "\n" if rest[0] == "|" else " "
            out.fields[key] = joiner.join(child.strip() for child in children)
            continue
        if rest:
            out.fields[key] = _value(rest)
            out.partial = out.partial or bool(children)
            continue
        if not children:
            out.fields[key] = ""
            continue
        depth = _indent(children[0])
        if all(child.strip().startswith("- ") for child in children):
            out.fields[key] = [_scalar(child.strip()[2:]) for child in children]
            continue
        nested: dict = {}
        for child in children:
            stripped = child.strip()
            if _indent(child) != depth or ":" not in stripped or stripped.startswith("- "):
                out.partial = True  # a second level of nesting, or a list among keys
                continue
            child_key, _, child_rest = stripped.partition(":")
            if not child_rest.strip():
                out.partial = True
                continue
            nested[child_key.strip()] = _value(child_rest)
        out.fields[key] = nested
    return out, "\n".join(lines[end + 1:])
