"""The documentation loads no web font and draws its own mark.

mkdocs.yml turns the theme's Google Fonts off (`font: false`); the text is set in
the system's own faces, named once in the project's design tokens
(tests/test_design_tokens.py). The mark is a theme icon, overrides/.icons/
cpersona/logo.svg, so that the theme inlines it and it is drawn in the header's
text colour in either scheme; the favicon is a file under docs/assets/cpersona/.
A path that stops resolving would not fail the build: the header falls back to
the theme's default icon, or the tab shows none, and every gate stays green.
"""

from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = REPO_ROOT / "docs"


def _theme() -> str:
    text = (REPO_ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    return text[text.index("\ntheme:\n") : text.index("\nplugins:\n")]


def test_google_fonts_are_off():
    assert re.search(r"^\s+font:\s*false\s*$", _theme(), re.M), "mkdocs.yml: theme.font must be false"


LOGO = REPO_ROOT / "overrides" / ".icons" / "cpersona" / "logo.svg"


def test_the_mark_and_favicon_exist():
    theme = _theme()
    # An image logo is drawn with an <img>, which cannot take the header's colour.
    assert not re.search(r"^  logo:", theme, re.M), "mkdocs.yml: theme.logo would replace the inlined icon"
    assert re.search(r"^  icon:\n    logo: cpersona/logo$", theme, re.M), "mkdocs.yml: theme.icon.logo is not cpersona/logo"
    assert LOGO.is_file(), f"theme.icon.logo resolves to {LOGO}, which does not exist"
    m = re.search(r"^\s+favicon:\s*(\S+)\s*$", theme, re.M)
    assert m, "mkdocs.yml: theme.favicon is not set"
    assert (DOCS / m.group(1)).is_file(), f"theme.favicon points at docs/{m.group(1)}, which does not exist"


def test_the_mark_takes_the_headers_text_colour():
    svg = LOGO.read_text(encoding="utf-8")
    strokes = re.findall(r'stroke="([^"]+)"', svg)
    assert strokes == ["currentColor"], strokes
    assert "fill=\"none\"" in svg


def test_no_web_font_is_loaded():
    for sheet in (DOCS / "stylesheets").glob("*.css"):
        css = sheet.read_text(encoding="utf-8")
        assert "@font-face" not in css and "@import" not in css, sheet.name
    assert not list(DOCS.rglob("*.woff*")), "a font file is still published with the documentation"


def test_the_palette_takes_the_colours_from_the_stylesheet():
    theme = _theme()
    assert theme.count("primary: custom") == 2 and theme.count("accent: custom") == 2
    css = (DOCS / "stylesheets" / "extra.css").read_text(encoding="utf-8")
    # The header sits on the recessed step and its text and links are the tokens'.
    for mapping in ("--md-primary-fg-color: var(--recessed);", "--md-primary-bg-color: var(--text);",
                    "--md-default-bg-color: var(--base);", "--md-typeset-a-color: var(--accent);"):
        assert mapping in css, mapping


def _arc_extent(svg: str) -> tuple[float, float, float, float]:
    """Ink extent (left, right, top, bottom) of the mark: one stroked arc, butt caps.

    The C is "M x1 y1 A r r 0 1 0 x2 y2" stroked at width w: a large arc through
    the left of its circle. The circle's centre follows from the two end points;
    the ink reaches r + w/2 out on the left, top and bottom, and on the right only
    as far as the outer corner of the cap at each end, which lies on the radius.
    """
    import math

    m = re.search(
        r'd="M([\d.]+) ([\d.]+)A([\d.]+) [\d.]+ 0 1 0 ([\d.]+) ([\d.]+)"[^>]*stroke-width="([\d.]+)"', svg
    )
    assert m, "the mark is no longer a single stroked arc; update this check"
    x1, y1, r, x2, y2, w = map(float, m.groups())
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    half = math.dist((x1, y1), (x2, y2)) / 2
    off = math.sqrt(r * r - half * half)
    # sweep 0 with the large arc: the centre is on the side that puts the arc through the left
    ux, uy = (y2 - y1) / (2 * half), -(x2 - x1) / (2 * half)
    cx, cy = mx - ux * off, my - uy * off
    if cx > mx:
        cx, cy = mx + ux * off, my + uy * off
    outer = r + w / 2
    caps = [(cx + outer * (x - cx) / r, cy + outer * (y - cy) / r) for x, y in ((x1, y1), (x2, y2))]
    return cx - outer, max(x for x, _ in caps), cy - outer, cy + outer


def test_the_mark_is_centred():
    for path in (LOGO, DOCS / "assets" / "cpersona" / "favicon.svg"):
        name = path.name
        svg = path.read_text(encoding="utf-8")
        size = float(re.search(r'viewBox="0 0 ([\d.]+) [\d.]+"', svg).group(1))
        left, right, top, bottom = _arc_extent(svg)
        assert abs((left + right) / 2 - size / 2) < 0.1, f"{name}: the C sits {size / 2 - (left + right) / 2:.2f} units left of centre"
        assert abs((top + bottom) / 2 - size / 2) < 0.1, f"{name}: the C is off centre vertically"
