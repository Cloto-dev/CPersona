"""The project's design tokens: one file sets them, every surface reads them, and
the colours hold WCAG 2.2 contrast in both themes.

cpersona/dashboard/static/tokens.css sets the shared colours and typeface: the
dashboard's look became the project's look in 2.7. The dashboard loads it before
app.css, which adds tokens of its own (bars, search matches, overlays, how a
memory is split, the memory network). The documentation takes it into its build
(scripts/docs_tokens.py) and maps the theme's variables onto it in
docs/stylesheets/extra.css. A surface that set one of the shared names itself,
or wrote a colour of its own, would drift from the others while every page still
rendered; so that is checked here first, and the names each stylesheet reads are
checked against the names that exist, since a misspelt var() falls back silently.

Contrast (from 2.6.16): text tokens against every surface they sit on (SC 1.4.3,
4.5:1), and the bars and legend lines that carry information against what is
behind them (SC 1.4.11, 3:1). The memory network follows the theme (2.6.17): its
canvas reads the --net-* tokens, so its ground, marks, names and legend lines are
checked per theme against that ground, as the canvas and the legend draw them.
The documentation draws only with the shared tokens, so the same pairs cover it.
"""

import colorsys
import functools
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from cpersona.dashboard import web

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "cpersona" / "dashboard" / "static"
TOKENS_CSS = (STATIC / "tokens.css").read_text(encoding="utf-8")
CSS = (STATIC / "app.css").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")
DOCS_CSS = (ROOT / "docs" / "stylesheets" / "extra.css").read_text(encoding="utf-8")


def _block(pattern: str, text: str) -> str:
    m = re.search(pattern + r"\s*\{([^}]*)\}", text, re.M)
    assert m, pattern
    return m.group(1)


def _declared(block: str) -> dict[str, str]:
    """Every custom property a block sets, with its value as written."""
    return {k: " ".join(v.split()) for k, v in re.findall(r"--([a-z0-9-]+):\s*([^;]+);", block)}


def _tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})", block))


SHARED_LIGHT = _block(r'^:root,\s*\[data-theme="light"\],\s*\[data-md-color-scheme="default"\]', TOKENS_CSS)
SHARED_DARK = _block(r'@media \(prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme="light"\]\)', TOKENS_CSS)
SHARED_DARK_CHOSEN = _block(r'^\[data-theme="dark"\],\s*\[data-md-color-scheme="slate"\]', TOKENS_CSS)
SHARED = set(_declared(SHARED_LIGHT))
OWN_LIGHT = _block(r"^  :root", CSS)
OWN_DARK = _block(r"@media \(prefers-color-scheme: dark\) \{\s*:root", CSS)

# What the dashboard draws with: the shared tokens and its own, per theme.
LIGHT = {**_tokens(SHARED_LIGHT), **_tokens(OWN_LIGHT)}
DARK = {**_tokens(SHARED_DARK), **_tokens(OWN_DARK)}


def test_the_tokens_name_their_version():
    # The website carries a copy of this file; its check compares the version it names.
    assert re.match(r"/\* CPersona design tokens, version \d+\.\d+\.\d+\.\n", TOKENS_CSS)


def test_dark_is_the_same_whichever_way_it_is_chosen():
    # The system's setting and a page's own choice (data-theme, or the documentation
    # theme's scheme attribute) are two copies of one list; they must not drift.
    assert _declared(SHARED_DARK) == _declared(SHARED_DARK_CHOSEN)
    # Every colour has both a light and a dark value; the typeface has one for both.
    assert set(_declared(SHARED_DARK)) == SHARED - {"font-sans"}


def test_no_other_stylesheet_sets_a_shared_token():
    sheets = [*STATIC.glob("*.css"), *(ROOT / "docs" / "stylesheets").glob("*.css")]
    assert len(sheets) >= 3, sheets
    set_elsewhere = {
        (sheet.name, name)
        for sheet in sheets
        if sheet.name != "tokens.css"
        for name in re.findall(r"--([a-z0-9-]+)\s*:", sheet.read_text(encoding="utf-8"))
        if name in SHARED
    }
    assert not set_elsewhere, set_elsewhere


def _outside_custom_properties(css: str) -> str:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return re.sub(r"--[a-z0-9-]+\s*:[^;]*;", "", css)


def test_the_documentation_writes_no_colour_of_its_own():
    literal = re.findall(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color-mix)\(", re.sub(r"/\*.*?\*/", "", DOCS_CSS, flags=re.S))
    assert not literal, literal


def test_the_dashboard_writes_colours_only_as_tokens():
    # Outside its token declarations the dashboard writes no colour, bar the black of
    # its shadows and the scrims behind a dialog.
    rest = _outside_custom_properties(CSS)
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b", rest)
    others = [c for c in re.findall(r"\b(?:rgba?|hsla?)\([^)]*\)", rest) if not re.fullmatch(r"rgba\(0,\s*0,\s*0,\s*\.\d+\)", c)]
    assert not others, others


def test_every_token_a_stylesheet_reads_exists():
    # A misspelt var() is not an error: the property silently falls back.
    own = set(_declared(OWN_LIGHT)) | set(_declared(OWN_DARK))
    unknown = set(re.findall(r"var\(--([a-z0-9-]+)", CSS)) - SHARED - own
    assert not unknown, ("app.css", unknown)
    docs_own = set(re.findall(r"--((?:md|cp)-[a-z0-9-]+)\s*:", DOCS_CSS))
    unknown = {n for n in re.findall(r"var\(--([a-z0-9-]+)", DOCS_CSS) if not n.startswith("md-")} - SHARED - docs_own
    assert not unknown, ("extra.css", unknown)


def test_the_typeface_is_named_in_one_place():
    for name, text in (("app.css", CSS), ("app.js", JS), ("extra.css", DOCS_CSS)):
        assert "Hiragino" not in text and "system-ui" not in text, name
    assert re.search(r"body \{[^}]*font: 14px/1\.55 var\(--font-sans\);", CSS)
    assert 'const FONT = css("--font-sans");' in JS
    assert "--md-text-font: var(--font-sans);" in DOCS_CSS


def test_the_dashboard_serves_the_tokens_and_loads_them_first():
    assert web._STATIC["/tokens.css"] == ("tokens.css", "text/css; charset=utf-8")
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    links = re.findall(r'<link rel="stylesheet" href="([^"]+)">', page)
    assert links == ["tokens.css", "app.css"], links


def test_the_documentation_builds_the_tokens_in_and_loads_them_first(monkeypatch):
    mkdocs = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    hooks = mkdocs[mkdocs.index("\nhooks:\n") :].split("\n\n", 1)[0]
    assert "  - scripts/docs_tokens.py" in hooks
    extra = mkdocs[mkdocs.index("\nextra_css:\n") :].split("\n\n", 1)[0]
    assert re.findall(r"^  - (\S+)$", extra, re.M) == ["stylesheets/tokens.css", "stylesheets/extra.css"]
    hook = (ROOT / "scripts" / "docs_tokens.py").read_text(encoding="utf-8")
    assert '"cpersona" / "dashboard" / "static" / "tokens.css"' in hook
    assert 'SITE_PATH = "stylesheets/tokens.css"' in hook
    # Run the hook against a stand-in for mkdocs' File: listing the hook and the
    # stylesheet in mkdocs.yml proves nothing if on_files hands the build back
    # without the tokens file, since the page then falls back to the theme's colours.
    generated = []

    class File:
        @classmethod
        def generated(cls, config, src_uri, *, abs_src_path):
            generated.append((config, src_uri, abs_src_path))
            return ("file", src_uri)

    files_module = types.ModuleType("mkdocs.structure.files")
    files_module.File = File
    monkeypatch.setitem(sys.modules, "mkdocs", types.ModuleType("mkdocs"))
    monkeypatch.setitem(sys.modules, "mkdocs.structure", types.ModuleType("mkdocs.structure"))
    monkeypatch.setitem(sys.modules, "mkdocs.structure.files", files_module)
    spec = importlib.util.spec_from_file_location("docs_tokens_under_test", ROOT / "scripts" / "docs_tokens.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config, files = object(), [("file", "index.md")]
    returned = module.on_files(files, config)
    # The build's own files come back with exactly one more: the tokens, at the path
    # extra_css asks for, read from the file the dashboard serves.
    assert returned is files and returned == [("file", "index.md"), ("file", "stylesheets/tokens.css")], returned
    assert len(generated) == 1, generated
    (passed_config, src_uri, abs_src_path) = generated[0]
    assert passed_config is config and src_uri == "stylesheets/tokens.css"
    assert Path(abs_src_path).resolve() == (STATIC / "tokens.css").resolve(), abs_src_path
    assert Path(abs_src_path).read_text(encoding="utf-8") == TOKENS_CSS


def test_the_pages_own_colour_settings_match_the_tokens():
    # The browser's bar and an installed app's splash take colours from markup that
    # cannot read a CSS variable; they must say what the tokens say.
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    meta = dict((m, c) for c, m in re.findall(r'<meta name="theme-color" content="([^"]+)" media="\(prefers-color-scheme: (\w+)\)">', page))
    assert meta == {"light": LIGHT["base"], "dark": DARK["base"]}, meta
    manifest = json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["background_color"] == manifest["theme_color"] == LIGHT["base"]


def _rgb(h: str) -> tuple[float, ...]:
    return tuple(int(h[i : i + 2], 16) / 255 for i in (1, 3, 5))


def _luminance(rgb: tuple[float, ...]) -> float:
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def ratio(a, b) -> float:
    la, lb = sorted((_luminance(_rgb(a) if isinstance(a, str) else a), _luminance(_rgb(b) if isinstance(b, str) else b)))
    return (lb + 0.05) / (la + 0.05)


def _hue_apart(a: str, b: str) -> float:
    ha, hb = (colorsys.rgb_to_hls(*_rgb(c))[0] * 360 for c in (a, b))
    d = abs(ha - hb) % 360
    return min(d, 360 - d)


def over(colour: str, alpha: float, ground: str) -> tuple[float, ...]:
    """A stroke of ``colour`` at ``alpha`` as it lands on ``ground``."""
    return tuple(alpha * c + (1 - alpha) * g for c, g in zip(_rgb(colour), _rgb(ground)))


TEXT = ("text", "muted", "faint", "accent")
# The --net-* tokens the canvas reads; each must be declared in both themes.
NET_DRAWN = ("ground", "dot", "dot-bold", "on", "ink", "accent", "label", "label-strong", "hub", "hub-ink")
SURFACES = ("base", "recessed", "raised", "accent-soft")


def test_the_tokens_were_read():
    for theme in (LIGHT, DARK):
        assert set(TEXT + SURFACES + ("bar", "mark", "on-accent")) <= set(theme), theme
        assert {f"net-{k}" for k in NET_DRAWN} <= set(theme), theme
    assert DARK["net-ground"] == "#0f131c" and LIGHT["net-ground"] == LIGHT["base"]


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_every_text_colour_reads_on_every_surface(theme_name):
    theme = LIGHT if theme_name == "light" else DARK
    failing = {
        (fg, bg): round(ratio(theme[fg], theme[bg]), 2)
        for fg in TEXT
        for bg in SURFACES
        if ratio(theme[fg], theme[bg]) < 4.5
    }
    assert not failing, failing


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_selected_text_marks_and_bars_hold_their_contrast(theme_name):
    theme = LIGHT if theme_name == "light" else DARK
    # A pressed segment is filled with the accent and lettered in on-accent.
    assert ratio(theme["on-accent"], theme["accent"]) >= 4.5
    # A search match keeps the text over it readable, and does not look like the
    # selection: the first palette row is selected and its match was invisible when
    # both used the accent's tint. Their lightness can be close, so they differ in hue.
    assert ratio(theme["text"], theme["mark"]) >= 4.5
    assert _hue_apart(theme["mark"], theme["accent-soft"]) >= 90
    # A bar carries a count: 3:1 against the card it sits on and the track behind it.
    assert ratio(theme["bar"], theme["raised"]) >= 3
    assert ratio(theme["bar"], theme["recessed"]) >= 3


def test_the_canvas_draws_with_the_net_tokens():
    # Every colour the network draws comes from the theme's tokens, none fixed in the script.
    drawn = re.search(r"const NET = Object\.fromEntries\(\[([^\]]*)\]", JS).group(1)
    assert set(re.findall(r'"([a-z-]+)"', drawn)) == set(NET_DRAWN)
    start = JS.index("function startGraph(")
    graph = JS[start : JS.index("\nfunction ", start + 1)]
    assert not re.findall(r'"#[0-9a-fA-F]{3,6}"', graph), re.findall(r'"#[0-9a-fA-F]{3,6}"', graph)


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_the_network_reads_on_its_ground(theme_name):
    theme = LIGHT if theme_name == "light" else DARK
    ground = theme["net-ground"]
    # The heading, hints and panels over the canvas use the page's text tokens.
    for fg in ("text", "muted", "faint", "net-label", "net-label-strong", "net-on"):
        assert ratio(theme[fg], ground) >= 4.5, fg
    # Memories and agents are marks that carry information: 3:1.
    for mark in ("net-dot", "net-dot-bold", "net-hub", "net-accent"):
        assert ratio(theme[mark], ground) >= 3, mark


@functools.cache
def _canvas_line_tokens() -> dict[str, set[str]]:
    """The --net-* token the network's draw() strokes each kind of line with.

    draw() runs in node against a recording canvas: NET maps each name to its token
    name, and every link of a kind sits at its own x, so each stroke says which kind
    it drew and in which token.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; the dashboard-a11y job runs the page's script with it")
    start = JS.index("\n  function draw() {")
    draw = JS[start : JS.index("\n  function loop() {", start)]
    kinds = ["structure", "part", "near", "similar", "co", "declared"]
    script = (
        "class Path2D { constructor() { this.xs = []; } moveTo(x) { this.xs.push(x); } lineTo() {} arc() {} }\n"
        "const strokes = [];\n"
        "const noop = () => {};\n"
        "const ctx = { setTransform: noop, fillRect: noop, beginPath: noop, arc: noop, fill: noop,\n"
        "  drawImage: noop, strokeText: noop, fillText: noop,\n"
        "  stroke(p) { strokes.push([this.strokeStyle, p ? p.xs : []]); } };\n"
        f"const NET = Object.fromEntries({json.dumps(list(NET_DRAWN))}.map(k => [k, `net-${{k}}`]));\n"
        "const NIGHT = NET.ground, FONT = 'sans', LINE_GAIN = 1, calmDots = false;\n"
        f"const kinds = {json.dumps(kinds)};\n"
        "const s = { view: { x: 0, y: 0, k: 1 }, DPR: 1, W: 10, H: 10, hover: null, sel: null,\n"
        "  show: Object.fromEntries(kinds.map(k => [k, true])) };\n"
        "const G = { nodes: [], links: kinds.map((kind, i) => ({ kind, w: 0.9, a: { x: i, y: 0 }, b: { x: i, y: 1 } })) };\n"
        "const adj = new Map(), radius = () => 1, drawStar = noop, hub = () => false, day = () => '';\n"
        f"{draw}\n"
        "draw();\n"
        "process.stdout.write(JSON.stringify(strokes));\n"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=30).stdout
    drawn: dict[str, set[str]] = {}
    for colour, xs in json.loads(out):
        for x in xs:
            drawn.setdefault(kinds[x], set()).add(colour)
    return drawn


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_the_legend_draws_each_line_as_the_canvas_does_and_visibly(theme_name):
    theme = LIGHT if theme_name == "light" else DARK
    ground = theme["net-ground"]
    legend = {k: (c, float(a or 1)) for ks, c, a in re.findall(
        r"((?:\.k-[a-z]+(?:, )?)+) \{ stroke: var\(--([a-z-]+)\);(?: stroke-opacity: ([0-9.]+);)? \}", CSS)
        for k in re.findall(r"\.k-([a-z]+)", ks)}
    # Declared relations in the canvas's accent; the lines drawn in its ink use the ink.
    assert legend["declared"][0] == "net-accent"
    for kind in ("co", "part", "structure"):
        assert legend[kind][0] == "net-ink", kind
    # The canvas itself strokes each of those kinds in the token its legend line
    # shows; a canvas that swapped its ink and accent would draw declared relations
    # in a colour the legend gives to the others, while the legend still looked right.
    canvas = _canvas_line_tokens()
    for kind in ("declared", "co", "part", "structure"):
        assert canvas.get(kind) == {legend[kind][0]}, (kind, canvas.get(kind), legend[kind][0])
    for kind, (token, alpha) in legend.items():
        assert ratio(over(theme[token], alpha, ground), ground) >= 3, (kind, token, alpha)


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_the_similarity_swatch_reads_on_the_panel(theme_name):
    # The settings panel's swatch for similar lines runs between two hues; both ends
    # hold 3:1 on the panel it sits on.
    theme = LIGHT if theme_name == "light" else DARK
    for end in ("net-grad-a", "net-grad-b"):
        assert ratio(theme[end], theme["raised"]) >= 3, end


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_the_side_panels_headings_read_on_the_side_panel(theme_name):
    # The group headings and the folder tree's heading are quieter than the views
    # under them, but still text: 4.5:1 on the side panel they sit on. In the light
    # theme there is no room below the faint token, so the label may not be lighter.
    theme = LIGHT if theme_name == "light" else DARK
    assert ratio(theme["label"], theme["recessed"]) >= 4.5
    assert ratio(theme["label"], theme["recessed"]) <= ratio(theme["muted"], theme["recessed"])
    assert re.search(r"\.cnav-h \{[^}]*color: var\(--label\)", CSS)
    assert re.search(r"\.section-label \{[^}]*color: var\(--label\)", CSS)
