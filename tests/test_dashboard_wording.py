"""The dashboard's Japanese words are the ones chosen in 2.6.16.

Labels that read as literal translations or coinages were replaced: an entity is
エンティティ, the tree is フォルダ, and a count is not split from its counter word
across two lines. A later pass replaced words that read as made up for the page
(関門 for the fusion gate, 決着 for a resolved topic) and took the full stop off the
empty-state headings, which are headings like the others. The Japanese pages and
the Japanese docs that describe them are read here, so a retired word put back in
either is caught.
"""

from __future__ import annotations

import re
from pathlib import Path

from cpersona.dashboard import web

SCRIPT = web._static("app.js").decode()
JA = SCRIPT[SCRIPT.index("\n  ja: {") : SCRIPT.index("\n};", SCRIPT.index("\n  ja: {"))]
DOCS = Path(__file__).resolve().parent.parent / "docs"

# Each retired word, with the word that replaced it. The counts' labels are retired
# only as labels of their own (under a number on another line); "3 件の記憶" in one
# string keeps the counter beside its number and stays.
RETIRED = {
    "実体": "エンティティ",
    "たどる": "フォルダ",
    "月間記憶グラフ": "月別の記憶数",
    "原記憶": "元のデータ (JSON)",
    '"件の記憶"': '"記憶"',
    '"件のエピソード"': '"エピソード"',
    '"件の実体"': '"エンティティ"',
    "関門": "ゲート",
    "決着": "解決",
    "点をつまんで": "点をドラッグで動かす",
    "書き込み待ちのログ": "WAL ファイル",
    "入力して検索を開": "検索語を入力",
    "短く表示": "折りたたむ",
}


def test_the_japanese_strings_were_found():
    assert 'overview: "概要"' in JA and "\n  en: {" not in JA


def test_no_retired_word_is_shown():
    found = {old: new for old, new in RETIRED.items() if old in JA}
    assert not found, found


def test_the_replacements_are_used():
    assert 'entities: "エンティティ"' in JA
    assert 'browse: "フォルダ"' in JA
    assert 'byMonth: "月別の記憶数"' in JA
    assert 'raw: "元のデータ (JSON)"' in JA
    # The overview's counts sit in one sentence, each beside its counter word.
    assert re.search(r"記憶 \$\{m\} 件、エピソード \$\{e\} 件、エンティティ \$\{n\} 件", JA)


def test_the_japanese_docs_call_an_entity_by_the_same_word():
    found = {
        p.name: p.read_text(encoding="utf-8").count("実体")
        for p in DOCS.glob("*.ja.md")
    }
    assert not {k: v for k, v in found.items() if v}, found


def _ja(key):
    m = re.search(rf"\b{key}: (?:\"([^\"]*)\"|[^,]*?=> `([^`]*)`)", JA)
    assert m, key
    return m.group(1) or m.group(2)


def test_the_empty_state_headings_have_no_full_stop():
    # Every heading of an empty page: the ones written as <h2>${t("...")}, and the
    # lists' "none" and "empty" headings that the list view puts in an <h2>.
    keys = set(re.findall(r'<div class="empty"><h2>\$\{t\("(\w+)"\)\}', SCRIPT))
    keys |= set(re.findall(r'none: "(\w+)"', SCRIPT))
    keys |= set(re.findall(r'empty: \["(\w+)"', SCRIPT))
    assert {"noMemories", "noMatch", "noEpisodeMatch", "noEntityMatch", "emptyProfiles"} <= keys
    ended = {k: _ja(k) for k in keys if _ja(k).endswith("。")}
    assert not ended, ended


def test_the_japanese_dashboard_docs_use_the_same_words():
    # The dashboard has a page of its own; the operations page only points to it.
    section = (DOCS / "dashboard.ja.md").read_text(encoding="utf-8")
    found = [w for w in ("関門", "決着", "ベクトルで探す経路") if w in section]
    assert not found, found
