"""bug-1047: recall's full-text expression reads Japanese and full-width punctuation as spaces.

Those marks are outside _CJK_CLASS, so a mark next to an ASCII run used to join that run's token:
'SQLite、Python' compiled to the single phrase "SQLite、Python" and '「bge-m3」' kept its brackets, and
neither matched a row that wrote the words without those marks.
"""
import uuid

import pytest

from cpersona import memory_handlers as M
from cpersona.database import get_db


@pytest.mark.parametrize("query,expected", [
    ("SQLite、Python の比較", '"SQLite" OR "Python" OR "の比較"'),
    ("「bge-m3」の設定", '"bge-m3" OR "の設定"'),
    ("『bge-m3』", '"bge-m3"'),
    ("SQLite。", '"SQLite"'),
    ("（bug-215）", '"bug-215"'),
    ("CVE-2024-3094、", '"CVE-2024-3094"'),
    ("payload！", '"payload"'),
    ("［payload］", '"payload"'),
    ("｢payload｣", '"payload"'),
    ("SQLite　Python", '"SQLite" OR "Python"'),
])
def test_bug_1047_the_recall_expression_splits_at_japanese_and_full_width_punctuation(query, expected):
    assert M._build_fts_recall_query(query) == expected


@pytest.mark.parametrize("query,expected", [
    # Full-width letters and digits are words, not punctuation.
    ("ＳＱＬｉｔｅ３", '"ＳＱＬｉｔｅ３"'),
    # The katakana middle dot sits inside a katakana run (U+30FB), not in the punctuation block.
    ("コード・レビュー", '"コード" OR "ード・" OR "ド・レ" OR "・レビ" OR "レビュ" OR "ビュー"'),
    # bug-215: hyphens, dots and slashes inside an ASCII identifier stay.
    ("v2.5.4、api/v1/store", '"v2.5.4" OR "api/v1/store"'),
])
def test_bug_1047_words_and_identifiers_are_not_split(query, expected):
    assert M._build_fts_recall_query(query) == expected


def test_bug_1047_the_literal_compiler_is_unchanged():
    # _build_fts_query is kept as it was so earlier measurements reproduce.
    assert M._build_fts_query("SQLite、Python") == '"SQLite、Python"'


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["memory", "episode"])
@pytest.mark.parametrize("needle,query", [
    ("SQLite", "SQLite、Python"),
    ("bge-m3", "「bge-m3」の設定"),
    ("SQLite", "SQLite。"),
    ("bug-215", "（bug-215）"),
    ("CVE-2024-3094", "CVE-2024-3094、"),
    ("payload", "payload！"),
])
async def test_bug_1047_keyword_search_finds_a_word_written_next_to_japanese_punctuation(reader, needle, query):
    agent = "bug1047-" + uuid.uuid4().hex
    target = needle + " reference text"
    noise = "find unrelated reference text"
    db = await get_db()
    for content in [target, noise]:
        if reader == "memory":
            result = await M.do_store(agent, {"content": content, "source": {"type": "System", "id": "fixture"}})
            assert result["result"] == "stored", result
        else:
            await db.execute("INSERT INTO episodes (agent_id, summary) VALUES (?, ?)", (agent, content))
    await db.commit()
    search = M._search_memories_keyword if reader == "memory" else M._search_episodes_fts
    rows = await search(db, agent, "find " + query, limit=10)
    assert any(target in row["content"] for row in rows), rows
    # The noise row matches 'find', so the FTS answer is not empty and the LIKE fallback does not run.
    assert any(noise in row["content"] for row in rows), "the nonempty FTS answer must be exercised"
    assert all(row["_bm25"] is not None for row in rows), "no row may come from the LIKE fallback"
