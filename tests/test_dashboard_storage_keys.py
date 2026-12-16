"""The page keeps each thing it remembers in the browser under a key of its own.

2.6.15 kept the chosen layout under "cp.layout", which is also where the network
keeps where its points were left: drawing a network overwrote the choice, and
choosing a layout discarded the points. These tests read the page's script and
pin that no key is written both as JSON and as a plain value, and that a choice
an earlier version left under the old key is still read; that carry-over is
also executed in node against a stubbed localStorage.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import defaultdict

import pytest

from cpersona.dashboard import web

SCRIPT = web._static("app.js").decode()

# Runs the page's layout start-up against a stubbed localStorage and document, and
# reports the layout it settled on and every write it made.
LAYOUT_RUNNER = r"""
const vm = require("vm");
const [block, storedJson] = process.argv.slice(1);
const store = JSON.parse(storedJson), writes = [];
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { writes.push([k, String(v)]); store[k] = String(v); },
};
const document = { body: { dataset: {} } };
const sandbox = { localStorage, document };
vm.createContext(sandbox);
const layout = vm.runInContext(block + "\n;layout", sandbox);
console.log(JSON.stringify({ layout, shown: document.body.dataset.layout, writes, store }));
"""


def _start_layout(stored: dict[str, str]) -> dict:
    """The layout the page starts in when the browser already holds `stored`."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed, so the old-key carry-over is not executed here")
    start = SCRIPT.index("const LAYOUT_MODE_KEY")
    end_marker = "document.body.dataset.layout = layout;"
    block = SCRIPT[start : SCRIPT.index(end_marker, start) + len(end_marker)]
    out = subprocess.run(
        [node, "-e", LAYOUT_RUNNER, block, json.dumps(stored)], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)


def _constants(text: str) -> dict[str, str]:
    """`const NAME = "value"`, including names declared together after a comma."""
    return dict(re.findall(r'\b([A-Z][A-Z_]*)\s*=\s*"([^"]*)"', text))


def _writes(text: str) -> dict[str, list[str]]:
    """Each storage key, resolved through the constants, to the values written to it."""
    names = _constants(text)
    writes: dict[str, list[str]] = defaultdict(list)
    for key, value in re.findall(r"localStorage\.setItem\(\s*([^,]+?)\s*,\s*(.+?)\);", text):
        resolved = key.strip('"') if key.startswith('"') else names.get(key, key)
        writes[resolved].append(value.strip())
    return writes


def test_no_key_holds_both_json_and_a_plain_value():
    writes = _writes(SCRIPT)
    # The page writes a JSON key and plain keys; without both the check has no subject.
    assert any(all(v.startswith("JSON.stringify(") for v in vs) for vs in writes.values()), writes
    assert any(not any(v.startswith("JSON.stringify(") for v in vs) for vs in writes.values()), writes
    shared = {
        key: values
        for key, values in writes.items()
        if {v.startswith("JSON.stringify(") for v in values} == {True, False}
    }
    assert shared == {}, shared


def test_the_layout_choice_and_the_network_places_use_different_keys():
    names = _constants(SCRIPT)
    assert names["LAYOUT_MODE_KEY"] != names["LAYOUT_KEY"]
    assert "localStorage.setItem(LAYOUT_MODE_KEY, l)" in SCRIPT


def test_a_tabs_choice_left_under_the_old_key_is_carried_over():
    names = _constants(SCRIPT)
    old = re.search(r'localStorage\.getItem\("([^"]+)"\) === "tabs"', SCRIPT)
    # 2.6.15 kept the choice under "cp.layout". bug-999: the network's points moved
    # to a key of their own, and what was kept under the old one is dropped, but
    # only after the choice has been carried over.
    assert old and old.group(1) == "cp.layout" != names["LAYOUT_KEY"]
    assert "localStorage.setItem(LAYOUT_MODE_KEY, chosen)" in SCRIPT
    dropped = SCRIPT.index('localStorage.removeItem("cp.layout")')
    assert old.start() < dropped

    # A "tabs" under the old key alone opens the tabbed layout and is written under the
    # new key; without this the tabbed choice is lost on upgrade (or "null" is saved)
    # while both strings above are still in the script.
    carried = _start_layout({"cp.layout": "tabs"})
    assert carried["layout"] == carried["shown"] == "tabs", carried
    assert carried["writes"] == [["cp.layoutMode", "tabs"]], carried

    # The next start reads the new key, so the choice is carried over once, not rewritten.
    again = _start_layout(carried["store"])
    assert again["layout"] == again["shown"] == "tabs", again
    assert again["writes"] == [], again

    # A choice already under the new key wins over the old one and is left as it is.
    kept = _start_layout({"cp.layoutMode": "classic", "cp.layout": "tabs"})
    assert kept["layout"] == kept["shown"] == "classic", kept
    assert kept["writes"] == [], kept

    # The old key now holds the network's points; anything but "tabs" there is not a
    # layout choice and must not switch the layout or write one.
    for stored in ({}, {"cp.layout": json.dumps({"1": [0.5, 0.25]})}):
        fresh = _start_layout(stored)
        assert fresh["layout"] == fresh["shown"] == "classic", (stored, fresh)
        assert fresh["writes"] == [], (stored, fresh)


# Runs the page's own layout keeping (LAYOUT_KEY .. saveLayout) against a stubbed
# localStorage: saves a picture of a folder and its points, reads it back, and
# reports what the browser was left holding.
POINTS_RUNNER = r"""
const vm = require("vm");
const [block, storedJson, now] = process.argv.slice(1);
const store = JSON.parse(storedJson);
const localStorage = {
  getItem: k => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: k => { delete store[k]; },
};
const ctx = { localStorage, Date: { now: () => Number(now) }, JSON, Math, Object, String };
ctx.state = { around: null, cluster: null, entity: null, path: ["secret-agent", "secret-project"], month: "2026-11" };
ctx.overviewData = { db: "private-store.db" };
vm.createContext(ctx);
vm.runInContext(block + `
const key = layoutKey();
saveLayout(key, [{ id: "a:secret-agent", x: 1.23, y: 4.56 }, { id: "m:4242", x: -7, y: 8 }]);
const back = loadLayout(layoutKey()) || {};
globalThis.kept = [back[opaque("a:secret-agent")], back[opaque("m:4242")]];
`, ctx);
process.stdout.write(JSON.stringify({ held: store, kept: ctx.kept }));
"""


# The clock the page reads when it stamps the points it keeps. The stamp is stored
# with them in milliseconds, so with the real clock the check below that the
# memory id 4242 is not held failed whenever the time's digits contained 4242.
NOW_MS = 1_700_000_000_000


def _points(stored: dict) -> dict:
    start = SCRIPT.index("const LAYOUT_KEY = ")
    block = SCRIPT[start : SCRIPT.index("function stopGraph()", start)]
    done = subprocess.run(
        ["node", "-e", POINTS_RUNNER, block, json.dumps(stored), str(NOW_MS)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_bug_999_the_network_points_are_kept_under_digests_not_names():
    # A page another program serves later at the same address can read this
    # browser's storage there: what the network keeps must not name the store, its
    # folders, its agents or its memories.
    names = ("secret-agent", "secret-project", "private-store", "2026-11", "4242", "old-agent")
    assert not [name for name in names if name in str(NOW_MS)]  # the stamp cannot spell one
    out = _points({"cp.layout": json.dumps({"private-store.db|f:old": {"t": 1, "pos": {"a:old-agent": [0, 0]}}})})
    # The points were stamped by the fixed clock, not the real one.
    assert {picture["t"] for picture in json.loads(out["held"]["cp.points"]).values()} == {NOW_MS}
    held = json.dumps(out["held"])
    for name in names:
        assert name not in held, (name, held)
    # What the earlier version kept under the old key, in plain text, is gone.
    assert list(out["held"]) == ["cp.points"]
    # And the points are still found again where they were left, by the picture
    # that reads them under the same digest.
    assert out["kept"] == [[1.2, 4.6], [-7, 8]]
    assert SCRIPT.count("saved[opaque(n.id)]") == 1
