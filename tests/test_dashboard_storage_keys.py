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
        pytest.skip("node is not installed; the dashboard-a11y job runs the page's script with it")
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
    assert old and old.group(1) == names["LAYOUT_KEY"] == "cp.layout"
    assert "localStorage.setItem(LAYOUT_MODE_KEY, chosen)" in SCRIPT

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
