"""Recall without embeddings: what the word search alone has to find (bug-1093, bug-1094).

The records are made up. Beside embeddings nothing here applies, and the last tests
pin that.
"""

from __future__ import annotations

import math
import os
import sqlite3
import tempfile

os.environ.setdefault("CPERSONA_DB_PATH", os.path.join(tempfile.mkdtemp(), "test_words_only.db"))
os.environ.setdefault("CPERSONA_EMBEDDING_MODE", "none")

import pytest  # noqa: E402

from cpersona import memory_handlers as M  # noqa: E402
from cpersona import reconstruct, scope_stats  # noqa: E402
from cpersona import vector as V  # noqa: E402
from cpersona.database import get_db  # noqa: E402
from cpersona.isolation import isolation_where  # noqa: E402

from tests.conftest import FakeEmbeddingClient  # noqa: E402

NOTES = {
    "2026-10-05": "定例会議は毎週月曜の10時に決めた。",
    "2026-10-07": "妹の誕生日プレゼントは赤いマフラーに決めた。",
    "2026-10-09": "コーヒーは苦手。会食の飲み物は紅茶かほうじ茶にする。",
    "2026-10-12": "歯医者の予約は1月8日の15時。",
    "2026-10-15": "The project uses PostgreSQL as its main database.",
    "2026-10-27": "甥の名前は陽向と書いてひなたと読む。",
    "2026-11-30": "定例会議を月曜10時から水曜15時に変えた。",
    "2026-12-02": "The project moved from PostgreSQL to SQLite.",
}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(M, "RECALL_MODE", "rrf")
    monkeypatch.setattr(M, "CONFIDENCE_ENABLED", False)
    monkeypatch.setattr(V, "_embedding_client", None)
    monkeypatch.setattr(V, "VECTOR_SEARCH_MODE", "local")
    scope_stats.clear()


async def _keep(agent: str, day: str, text: str, by: str = "", **scope) -> None:
    source = {"type": "User" if by else "Agent", "id": by or agent}
    answer = await M.do_store(
        agent, {"id": f"{agent}-{day}-{text[:9]}", "content": text, "source": source, "timestamp": f"{day}T03:00:00+00:00"}, **scope
    )
    assert answer["result"] == "stored"


async def _all_kept(agent: str) -> None:
    for day, text in NOTES.items():
        await _keep(agent, day, text)
    scope_stats.clear()


async def _found(agent: str, query: str, limit: int = 5, **scope) -> list[str]:
    """What recall answers, best first."""
    out = await M.do_recall(agent, query, limit, **scope)
    return [m["content"] for m in reversed(out["messages"])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "old", "new"),
    [("定例会議", "2026-10-05", "2026-11-30"), ("PostgreSQL", "2026-10-15", "2026-12-02")],
)
async def test_a_changed_decision_comes_back_beside_the_one_it_replaced(query, old, new):
    agent = f"words.{old}"
    await _all_kept(agent)
    assert set(await _found(agent, query)) == {NOTES[old], NOTES[new]}
    items = (await reconstruct.do_reconstruct(agent, query, count=5))["items"]
    # Weeks apart, so each is an item of its own, with its own time.
    assert {i["content"]: i["claims"][0]["as_of"][:10] for i in items} == {NOTES[old]: old, NOTES[new]: new}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "days"),
    [
        ("予約", ["2026-10-12"]),
        ("通院 予約", ["2026-10-12"]),  # the index holds neither
        ("病院 通院 予約 クリニック", ["2026-10-12"]),
        ("通院、予約", ["2026-10-12"]),
        ("通院・予約", ["2026-10-12"]),
        ("(予約) 通院", ["2026-10-12"]),
        ("年齢 陽向", ["2026-10-27"]),
        ("妹 贈物", ["2026-10-07"]),  # one kanji is a word
        ("宇宙 月面", []),
        ("は の を", []),  # one kana is not, though every record holds one
        ("a7 zz", []),
    ],
)
async def test_each_word_too_short_for_the_index_is_looked_up(query, days):
    agent = f"words.short.{query}"
    await _all_kept(agent)
    assert await _found(agent, query) == [NOTES[day] for day in days]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "holds"),
    [
        ("1月8日", "1月8日に歯医者へ行く。"),
        ("A社", "A社の担当は田中さん。"),
        ("a社", "A社の担当は田中さん。"),  # as the index, which folds ASCII letters
        ("5月", "5月の旅行は京都。"),
        ("時々", "時々腰が痛む。"),
        ("佐々木", "佐々木さんに傘を返す。"),
        ("山﨑", "山﨑さんは左利き。"),
        ("1月8日 通院", "1月8日に歯医者へ行く。"),
    ],
)
async def test_a_word_is_looked_up_whole_and_never_in_parts(query, holds):
    agent = f"words.whole.{query}"
    await _keep(agent, "2026-01-01", "1月8日に歯医者へ行く。")
    for i, text in enumerate(["A社の担当は田中さん。", "5月の旅行は京都。", "時々腰が痛む。", "佐々木さんに傘を返す。", "山﨑さんは左利き。",
                              "社長と月曜日に会う。", "会社の月末の締めは水曜日。", "木曜に佐藤さんと会う。", "来月の誕生日会は時間を守る。", "山の日に登る。"]):
        await _keep(agent, f"2026-02-{i + 1:02d}", text)
    scope_stats.clear()
    assert await _found(agent, query) == [holds]


@pytest.mark.asyncio
async def test_a_record_that_holds_the_query_as_it_is_written_stands_first():
    agent = "words.literal"
    await _keep(agent, "2026-01-01", "合言葉は「C# 予約」。")
    for i in range(6):
        await _keep(agent, f"2026-02-{i + 1:02d}", f"予約{i}を確かめる。")
    scope_stats.clear()
    found = await _found(agent, "C# 予約", 3)
    assert found[0] == "合言葉は「C# 予約」。" and len(found) == 3


@pytest.mark.asyncio
async def test_a_short_word_counts_beside_a_word_the_index_found():
    agent = "words.beside"
    await _all_kept(agent)
    assert set(await _found(agent, "誕生日 予約")) == {NOTES["2026-10-07"], NOTES["2026-10-12"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 3, 10])
async def test_a_record_with_both_kinds_of_word_stands_first_however_few_are_asked_for(limit):
    agent = f"words.both.{limit}"
    await _keep(agent, "2026-01-01", "誕生日の会のために、駅前の店へ電話で席の予約を入れる。人数は五人で、窓の近くを頼む。" * 3)
    for i in range(6):
        await _keep(agent, f"2026-02-{i + 1:02d}", f"誕生日{i}。")
        await _keep(agent, f"2026-03-{i + 1:02d}", f"予約{i}。")
    scope_stats.clear()
    found = await _found(agent, "誕生日 予約", limit)
    assert found[0].startswith("誕生日の会のために") and len(found) == limit


@pytest.mark.asyncio
async def test_a_rare_word_weighs_more_than_a_common_one():
    agent = "words.weight"
    # Kept first, so that being the newest does not put it in front.
    await _keep(agent, "2026-12-05", "契約を更新した。")
    for i in range(12):
        await _keep(agent, f"2026-11-{i + 1:02d}", f"資料{i}を直した。")
    scope_stats.clear()
    found = await _found(agent, "資料 契約", 5)
    assert found[0] == "契約を更新した。" and len(found) == 5
    # Among records that match alike, the newest comes first.
    assert found[1:] == [f"資料{i}を直した。" for i in (11, 10, 9, 8)]


@pytest.mark.asyncio
async def test_a_word_every_record_holds_still_finds_them():
    agent = "words.floor"
    for i in range(3):
        await _keep(agent, f"2026-01-{i + 1:02d}", f"契約{i}を更新した。" if i else "契約の件で月末に会う。")
    scope_stats.clear()
    # Its weight is at the floor, not below it, where holding it would count against a record.
    assert await _found(agent, "契約 会う") == ["契約の件で月末に会う。", "契約2を更新した。", "契約1を更新した。"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [3, 5, 10])
async def test_a_word_most_records_hold_takes_no_place_of_what_the_index_found(limit):
    agent = f"words.common.{limit}"
    for i in range(6):
        await _keep(agent, f"2026-01-{i + 1:02d}", f"人工知能の記録{i}。")
    for i in range(40):
        await _keep(agent, f"2026-02-{i % 28 + 1:02d}", f"note {i} about the email, 担当は彼。")
    scope_stats.clear()
    db = await get_db()
    for query, terms in (("人工知能 担当", None), ("人工知能", ["AI"])):
        found = await M._search_memories_keyword(db, agent, query, limit, extra_terms=terms)
        assert [r["content"].startswith("人工知能") for r in found] == [True] * min(limit, 6), (query, terms)


@pytest.mark.asyncio
async def test_a_deep_read_begins_with_the_rows_of_a_shallow_one():
    db, agent = await get_db(), "words.depth"
    for i in range(8):
        await _keep(agent, f"2026-01-{i + 1:02d}", f"歯医者の記録{i}。")
    for i in range(40):
        await _keep(agent, f"2026-02-{i % 28 + 1:02d}", f"別の件{i}。")
    reads = {n: [r["content"] for r in await M._search_memories_keyword(db, agent, "歯医者 件", n)] for n in (5, 60, 100)}
    assert reads[100] == reads[60] and reads[5] == reads[100][:5]
    assert len(reads[100]) == 8 and all(text.startswith("歯医者") for text in reads[100])


@pytest.mark.asyncio
async def test_what_was_asked_for_stands_before_a_rarer_alias():
    db, agent = await get_db(), "words.rarer"
    for i in range(4):
        await _keep(agent, f"2026-01-{i + 1:02d}", f"5月の予定{i}。")
    await _keep(agent, "2026-02-01", "柿を買う。")
    for i in range(8):
        await _keep(agent, f"2026-03-{i + 1:02d}", f"関係のない記録{i}。")
    found = [r["content"] for r in await M._search_memories_keyword(db, agent, "5月", 5, extra_terms=["柿"])]
    assert found == ["5月の予定3。", "5月の予定2。", "5月の予定1。", "5月の予定0。", "柿を買う。"]


@pytest.mark.asyncio
async def test_a_record_with_one_kind_of_word_stays_under_a_normalised_fusion(monkeypatch):
    monkeypatch.setattr(M, "RECALL_MODE", "rsf")
    agent = "words.rsf"
    await _keep(agent, "2026-01-01", "誕生日の会の予約をした。")
    for i in range(6):
        await _keep(agent, f"2026-02-{i + 1:02d}", f"誕生日の案{i}。")
    for i in range(30):
        await _keep(agent, f"2026-03-{i % 28 + 1:02d}", f"関係のない記録{i}。")
    scope_stats.clear()
    found = await _found(agent, "誕生日 予約", 5)
    assert found[0] == "誕生日の会の予約をした。" and len(found) >= 4


@pytest.mark.asyncio
async def test_another_process_writing_between_the_two_statements_ends_no_recall():
    agent = "words.race"
    await _keep(agent, "2026-01-01", "予約は金曜。")
    db = await get_db()

    class CountedBeforeTheWrite:
        async def execute_fetchall(self, sql, params=()):
            if sql.startswith("SELECT count(*) FROM memories WHERE"):
                return [(0,)]
            return await db.execute_fetchall(sql, params)

    found = await M._search_memories_keyword(CountedBeforeTheWrite(), agent, "予約 通院", 5)
    assert [r["content"] for r in found] == ["予約は金曜。"]


@pytest.mark.asyncio
async def test_records_of_another_agent_do_not_move_the_order():
    agent = "words.neighbour"
    await _keep(agent, "2026-01-01", "契約。")
    for i in range(6):
        await _keep(agent, f"2026-02-{i + 1:02d}", f"誕生日{i}。")
    for i in range(40):
        await _keep("words.neighbour.other", f"2026-03-{i % 28 + 1:02d}", f"関係のない記録{i}。")
    scope_stats.clear()
    assert "契約。" in (await _found(agent, "誕生日 契約", 3))[:2]


@pytest.mark.asyncio
async def test_a_declared_name_too_short_for_the_index_is_looked_up():
    db, agent = await get_db(), "words.alias"
    await _keep(agent, "2026-01-01", "花子に傘を貸した。")
    await _keep(agent, "2026-01-02", "妹が駅に着いた。")
    await M.do_archive_episode(agent, [], summary="花子と話した。")
    memories = await M._search_memories_keyword(db, agent, "妹", 5, extra_terms=["花子"])
    assert {r["content"] for r in memories} == {"花子に傘を貸した。", "妹が駅に着いた。"}
    assert [r["content"] for r in await M._search_episodes_fts(db, agent, "妹", 5, extra_terms=["花子"])] == ["[Episode] 花子と話した。"]
    assert M._unindexed_words("妹", ["花子", "AI", "Miz Eye", " "]) == ["妹", "花子", "AI"]
    # What was asked for is looked up beside its alias, whatever it is written in, and comes first.
    await _keep(agent, "2026-01-03", "PRの文を書いた。")
    assert [r["content"] for r in await M._search_memories_keyword(db, agent, "PR", 5, extra_terms=["花子"])] == [
        "PRの文を書いた。", "花子に傘を貸した。",
    ]
    assert M._unindexed_words("PR", ["花子"]) == ["PR", "花子"]


@pytest.mark.asyncio
async def test_no_more_rows_come_back_than_were_asked_for_where_no_word_is_held():
    db, agent = await get_db(), "words.limit"
    for i in range(9):
        await _keep(agent, f"2026-01-{i + 1:02d}", f"誕生日の案{i}。")
    assert len(await M._search_memories_keyword(db, agent, "誕生日 宇宙", 4)) == 4
    assert await M._search_memories_keyword(db, agent, "%% 宇宙", 4) == []


@pytest.mark.asyncio
async def test_an_absent_episode_index_leaves_the_short_words():
    db, agent = await get_db(), "words.no-index"
    await M.do_archive_episode(
        agent, [{"role": "user", "content": "x", "timestamp": "2026-10-05T00:00:00+00:00"}], summary="席の予約の話。", resolved=True
    )

    class NoIndex:
        async def execute_fetchall(self, sql, params=()):
            if "episodes_fts" in sql:
                raise sqlite3.OperationalError("no such table: episodes_fts")
            return await db.execute_fetchall(sql, params)

    (episode,) = await M._search_episodes_fts(NoIndex(), agent, "誕生日 予約", 5)
    assert episode["content"] == "[Episode] 席の予約の話。" and episode["_resolved"] is True
    assert episode["timestamp"].startswith("2026-10-05") and episode["_bm25"] is None


@pytest.mark.asyncio
async def test_episodes_are_found_by_their_summary_and_their_keywords():
    db, agent = await get_db(), "words.episodes"
    await M.do_archive_episode(agent, [], summary="歯科の予約を取り直した。", keywords="電話")
    await M.do_archive_episode(agent, [], summary="The trip was planned.", keywords="旅行 京都")
    await M.do_archive_episode(agent, [], summary="会議の予約をした。")

    async def found(query, limit=5, **scope):
        return [r["content"].removeprefix("[Episode] ") for r in await M._search_episodes_fts(db, agent, query, limit, **scope)]

    assert await found("予約 通院") == ["会議の予約をした。", "歯科の予約を取り直した。"]
    assert await found("京都 奈良") == ["The trip was planned."]
    # Both kinds of word, one of them among the keywords.
    assert (await found("planned 京都"))[0] == "The trip was planned."
    assert await M._search_episodes_fts(db, "words.nobody", "予約 通院", 5) == []


@pytest.mark.asyncio
async def test_a_short_word_reaches_nothing_outside_what_was_asked_for():
    db, a, b = await get_db(), "words.scope.a", "words.scope.b"
    await _keep(a, "2026-10-01", "歯医者の予約。", project_id="p", channel="c", by="user-1")
    await _keep(a, "2026-11-01", "美容院の予約。", by="user-2")
    await _keep(b, "2026-10-01", "店の予約。")
    await M.do_archive_episode(a, [{"role": "user", "content": "x", "timestamp": "2026-10-05T00:00:00+00:00"}], summary="予約の話。", project_id="p")

    async def memories(agent, **scope):
        return sorted(r["content"] for r in await M._search_memories_keyword(db, agent, "通院 予約", 5, **scope))

    async def episodes(agent, **scope):
        return [r["content"] for r in await M._search_episodes_fts(db, agent, "通院 予約", 5, **scope)]

    assert await memories(a) == ["歯医者の予約。", "美容院の予約。"] and await memories(b) == ["店の予約。"]
    assert await memories(a, project_id="q") == ["美容院の予約。"]
    assert await memories(a, project_id="p", channel="other") == ["美容院の予約。"]
    assert await memories(a, source_id="user-1") == ["歯医者の予約。"]
    october = ("2026-10-01 00:00:00", "2026-10-31 00:00:00")
    assert await memories(a, window=october) == ["歯医者の予約。"]
    assert await episodes(a) == ["[Episode] 予約の話。"] == await episodes(a, window=october)
    assert await episodes(b) == [] == await episodes(a, project_id="q")
    assert await episodes(a, window=("2026-11-01 00:00:00", "2026-11-30 00:00:00")) == []


def test_which_words_are_looked_up():
    words = M._unindexed_words
    assert words("予約 予約 通院 東京都 の 妹 ab C# パン、卵") == ["予約", "通院", "妹", "パン", "卵"]
    assert words("1月8日 佐々木 A社 山﨑 𠮷野") == ["1月8日 佐々木 A社 山﨑 𠮷野", "1月8日", "佐々木", "A社", "山﨑", "𠮷野"]
    assert words("予約,通院/会議(5月)") == ["予約,通院/会議(5月)", "予約", "通院", "会議", "5月"]
    assert words("東京都 " + "月1" * 200) == []  # longer than a LIKE of the fallback may be
    assert words("歯医者の予約はいつだっけ") == words("where is it") == words("") == []
    assert len(words("東京都 " + " ".join(chr(0x4E00 + i) * 2 for i in range(40)))) == M.UNINDEXED_WORDS_MAX


def test_where_the_bounds_on_the_words_are():
    words = M._unindexed_words
    kanji = [chr(0x4E00 + i) * 2 for i in range(9)]
    assert words("東京都 " + " ".join(kanji[:8])) == kanji[:8] == words("東京都 " + " ".join(kanji))
    assert words("東京都", kanji) == kanji[:8]
    # A term of three characters is in the index.
    assert words("妹", ["花子", "花子会"]) == ["妹", "花子"]
    # A word, and the query as a whole, may be as long as the LIKE fallback's longest term.
    assert words("東京都 " + "月1" * 128) == ["月1" * 128]
    assert words("東京都 " + "月1" * 128 + "月") == []
    fits, over = "予約 通院" + " " * 249 + "妹月", "予約 通院" + " " * 250 + "妹月"
    assert (len(fits), len(over)) == (256, 257)
    assert words(fits) == [fits, "予約", "通院", "妹月"] and words(over) == ["予約", "通院", "妹月"]


# ---- The merge of the two rankings, on a table of its own ---------------------------------


async def _merged(contents: list[str], query: str, words: list[str], indexed: dict[int, float], limit: int) -> list[tuple]:
    """The merge over records 1, 2, ... of ``contents``, each newer than the one before.

    ``indexed`` is what the index found, best first, with its bm25.
    """
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, agent_id TEXT, content TEXT, created_at INTEGER)")
        con.executemany("INSERT INTO notes VALUES (?, 'a', ?, ?)", [(i, text, i) for i, text in enumerate(contents, 1)])

        class Table:
            async def execute_fetchall(self, sql, params=()):
                return con.execute(sql, params).fetchall()

        return await M._with_unindexed_words(
            Table(), query, words, [(i, contents[i - 1], score) for i, score in indexed.items()], limit, table="notes", key="id",
            columns="id, content", text="content", iso=isolation_where(agent_id="a"), narrowed="", params=(),
        )
    finally:
        con.close()


def test_a_vote_is_the_reciprocal_of_the_rank():
    assert M._rank_votes([7, 3], [3, 9]) == {7: 1 / 61, 3: 1 / 62 + 1 / 61, 9: 1 / 62}


@pytest.mark.asyncio
async def test_the_order_and_the_scores_of_two_rankings():
    contents = ["予約", "妹 一", "妹 二", "件 一", "件 二", "件 三", "件 四", *["別"] * 13]
    merged = await _merged(contents, "東京都 予約 妹 件", ["予約", "妹", "件"], {1: -4.0, 5: -3.0, 6: -2.0}, 10)
    # By their words: 1, then 3 and 2, then 7, 6, 5 and 4.
    assert [(row[0], row[1]) for row in merged] == [(i, contents[i - 1]) for i in (1, 5, 6, 3, 2, 7, 4)]
    one, two, four = (math.log((20 - n + 0.5) / (n + 0.5)) for n in (1, 2, 4))
    middle = (two - four) / (one - four)
    assert [row[2] for row in merged] == pytest.approx([-2.0, -0.5, 0.0, -middle, -middle, 0.0, 0.0])


@pytest.mark.asyncio
async def test_of_two_records_with_equal_votes_the_better_one_in_the_index_stands_first():
    merged = await _merged(["予約", "予約", "別", "別", "別"], "東京都 予約", ["予約"], {1: -2.0, 2: -1.0}, 5)
    assert [row[0] for row in merged] == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize(("newer", "limit", "first"), [(199, 1, 2), (200, 1, 1), (200, 200, 1), (200, 201, 2)])
async def test_a_ranking_is_read_to_its_two_hundredth_row_or_as_deep_as_was_asked_for(newer, limit, first):
    # Record 2 is second in the index and has ``newer`` records before it by their words.
    contents = ["東京都", "東京都 予約", *["予約"] * newer, *["別"] * 300]
    merged = await _merged(contents, "東京都 予約", ["予約"], {1: -2.0, 2: -1.0}, limit)
    assert merged[0][0] == first and len(merged) == limit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("holders", "total", "common"),
    [(10, 20, False), (11, 22, True), (11, 21, True), (11, 23, False), (12, 12, True)],
)
async def test_a_word_is_common_in_half_the_scope_and_more_than_ten_records(holders, total, common):
    contents = ["東京都", *["予約"] * holders, *["別"] * (total - holders - 1)]
    contents = contents if holders < total else ["東京都 予約", *["予約"] * (holders - 1)]
    merged = await _merged(contents, "東京都 予約", ["予約"], {1: -1.0}, 5)
    assert len(contents) == total and len(merged) == (1 if common else 5)


@pytest.mark.asyncio
async def test_letters_of_either_case_match_beside_another_word():
    contents = ["A社の件", "a社の件", "B社の件", "100%社", "100社"]
    assert [row[0] for row in await _merged(contents, "a社 宇宙", ["a社", "宇宙"], {}, 5)] == [2, 1]
    assert [row[0] for row in await _merged(contents, "A社 宇宙", ["A社", "宇宙"], {}, 5)] == [2, 1]
    assert [row[0] for row in await _merged(contents, "0%社 宇宙", ["0%社", "宇宙"], {}, 5)] == [4]


@pytest.mark.asyncio
async def test_a_memory_of_either_ranking_keeps_its_own_columns():
    db, agent = await get_db(), "words.memory-columns"
    await _keep(agent, "2026-01-01", "誕生日の会。", by="user-1")
    await _keep(agent, "2026-01-02", "席の予約の話。", by="user-2")
    found = {r["content"]: r for r in await M._search_memories_keyword(db, agent, "誕生日 予約", 5)}
    assert len(found) == 2
    for day, text, by in (("2026-01-01", "誕生日の会。", "user-1"), ("2026-01-02", "席の予約の話。", "user-2")):
        row = found[text]
        assert row["msg_id"] == f"{agent}-{day}-{text}" and by in row["source"] and row["timestamp"].startswith(day)


@pytest.mark.asyncio
async def test_an_episode_of_either_ranking_keeps_its_own_columns():
    db, agent = await get_db(), "words.columns"
    for i in range(3):
        await M.do_archive_episode(agent, [], summary=f"誕生日の会{i}。", resolved=True)
    await M.do_archive_episode(agent, [], summary="席の予約の話。")
    await db.execute("UPDATE episodes SET start_time = NULL, created_at = '2026-10-0' || (id % 5 + 1) || ' 08:00:00' WHERE agent_id = ?", (agent,))
    await db.commit()
    made = dict(await db.execute_fetchall("SELECT id, created_at FROM episodes WHERE agent_id = ?", (agent,)))
    both = await M._search_episodes_fts(db, agent, "誕生日 予約", 5)
    assert len(both) == 4
    for row in both:
        assert row["timestamp"] == M.episode_timestamp(None, made[row["id"]]) and row["timestamp"].startswith("2026-10-0")
        assert row["_resolved"] is ("誕生日" in row["content"]) and row["_bm25"] <= 0.0
    # Without a word to look up, no more come back than were asked for, with bm25 as it is.
    one = await M._search_episodes_fts(db, agent, "誕生日", 1)
    assert len(one) == 1 and one[0]["_bm25"] < 0.0


# ---- Beside embeddings nothing changes ----------------------------------------------------


@pytest.mark.asyncio
async def test_beside_embeddings_no_word_is_looked_up(monkeypatch):
    agent = "words.none"
    await _all_kept(agent)
    monkeypatch.setattr(V, "_embedding_client", FakeEmbeddingClient())

    async def called(*args, **kwargs):
        raise AssertionError("a word was looked up")

    monkeypatch.setattr(M, "_with_unindexed_words", called)
    db = await get_db()
    assert await M._search_memories_keyword(db, agent, "通院 予約", 5) == []
    assert [r["content"] for r in await M._search_memories_keyword(db, agent, "誕生日 予約", 5)] == [NOTES["2026-10-07"]]
    assert await M._search_episodes_fts(db, agent, "通院 予約", 5) == []


def test_a_row_the_embeddings_could_have_ranked_keeps_its_line():
    row = {"id": 1, "content": "x", "_rrf_score": 1.0 / (M.RRF_K + 2)}
    line = M._adaptive_min_score(10)
    assert M._apply_quality_gate([dict(row)], line, 10) == []
    assert len(M._apply_quality_gate([{**row, "_rrf_single_arm": True}], line, 10)) == 1


@pytest.mark.asyncio
async def test_a_blank_query_with_an_alias_finds_the_alias_alone():
    db, agent = await get_db(), "words.blank"
    await _keep(agent, "2026-01-01", "妹の予定。")
    await _keep(agent, "2026-01-02", "関係のない記録。")
    for blank in ("  ", " " * 1100 + "通院"):
        assert M._unindexed_words(blank, ["妹"]) == ["妹"]
        found = [r["content"] for r in await M._search_memories_keyword(db, agent, blank, 5, extra_terms=["妹"])]
        assert found == ["妹の予定。"]
