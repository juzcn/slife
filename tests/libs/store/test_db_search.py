"""Finding a message by what it was about: the two legs, the fusion, the indexes.

The parts worth testing are the ones a reader would otherwise have to take on
faith.  That a Chinese word is found at all — FTS5's tokenizer sees a run of
them as one token, so this only works because `slife.libs.store.textindex`
separated the characters.  That the save is atomic, because a save that raised
and stored a row anyway is the failure this design exists to prevent.  And that
the event loop keeps running while a message is embedded, because `async` alone
does not make that true.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading

import pytest

from slife.helpers.timeutil import InvalidTimeBound
from slife.libs.store import db, textindex
from slife.libs.store.db import (
    MessageStore,
    embed_text,
    searchable_text,
)
from slife.libs.store.index import (
    EMBED_CHUNK_CHARS,
    MAX_SQL_VARS,
    VectorIndexUnavailable,
    embed_chunks,
    fuse_ranked,
    rows_in_order,
)
from slife.libs.store.textindex import EmptyQuery
from tests.fakes import FailingEmbedder, StubEmbedder

pytestmark = pytest.mark.unit

#: One message per row: a Chinese word, a Latin one, a number, and rows that
#: share no word with the others.
CORPUS = [
    {"role": "user", "content": "你现在有哪些工具"},
    {"role": "assistant", "content": "工具很多，按类别如下"},
    {"role": "user", "content": "google搜索一下近期trump的活动"},
    {"role": "assistant", "content": "找到了三条"},
    {"role": "user", "content": "99*8=？"},
    {"role": "assistant", "content": "792"},
]


async def _corpus(store: MessageStore, embedder: StubEmbedder) -> list[int]:
    return await store.save_messages(messages=CORPUS, embedder=embedder, channel="tui")


def _ids(ranked) -> list[int]:
    return [message_id for message_id, _ in ranked]


# --- what gets indexed --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_keyword_index_holds_the_normalized_text(tmp_path) -> None:
    """The stored string is the one a query is built to match, not the original."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await store.save_messages(messages=[CORPUS[0]], embedder=StubEmbedder())

    with sqlite3.connect(path) as connection:
        indexed = connection.execute("SELECT search FROM message_fts").fetchone()[0]

    assert indexed == "你 现 在 有 哪 些 工 具"


@pytest.mark.asyncio
async def test_a_term_that_survives_only_in_a_summary_is_still_found(tmp_path) -> None:
    """`summary` is a retrieval hook, and indexing it is what makes it one."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    embedder = StubEmbedder()
    await store.save_messages(messages=[CORPUS[0]], embedder=embedder)

    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE message SET summary = ? WHERE rowid = 1", ("关于水电站的会议",)
        )
    store._sync_text_index()

    expression = textindex.match_expression("水电站")
    assert store._keyword_hits(expression, 10, [], []) == [1]


def test_every_row_is_embedded_with_its_own_text() -> None:
    """Every message row is embedded — content, tool calls and thinking alike.

    A tool result is as searchable by meaning as any other row: a semantic
    recall may look for anything a message said.  The keyword leg keeps the same
    text plus the summary and tags.
    """
    call = {
        "role": "assistant",
        "content": "算好了",
        "thinking": "想一想",
        "tool_calls": [
            {"id": "c1", "function": {"name": "calc", "arguments": '{"e": "99*8"}'}}
        ],
    }
    result = {"role": "tool", "content": "792", "tool_call_id": "c1"}

    assert "算好了" in embed_text(call)
    assert "想一想" in embed_text(call)
    assert "calc" in embed_text(call) and "99*8" in embed_text(call)
    assert embed_text(result) == "792"
    assert embed_text({"role": "user", "content": "算一下"}) == "算一下"


def test_the_reasoning_is_part_of_what_a_message_is_about() -> None:
    """`thinking` lives on the message and not in `content`; embed_text reads it."""
    message = {
        "role": "assistant",
        "content": "",
        "thinking": "我先查一下挂载点。",
        "tool_calls": [{"id": "c1", "function": {"name": "df", "arguments": "{}"}}],
    }

    text = embed_text(message)

    assert "我先查一下挂载点。" in text


def test_a_long_message_becomes_several_chunks_overlapping_by_a_paragraph() -> None:
    """One vector for a long text describes all of it a little and none of it well."""
    paragraphs = [f"段落{number}" + "内容" * 400 for number in range(4)]
    chunks = embed_chunks("\n\n".join(paragraphs))

    assert len(chunks) > 1
    assert all(len(chunk) <= EMBED_CHUNK_CHARS for chunk in chunks)
    first_lines = [chunk.split("\n\n")[0] for chunk in chunks[1:]]
    assert all(line.startswith("段落") for line in first_lines)
    assert len(set(chunks)) == len(chunks)


def test_a_limit_below_the_chunk_size_bounds_the_packing_and_loses_nothing() -> None:
    """A small limit is the window's bound, not a cut taken off its end."""
    long_paragraphs = [f"段落{number}" + "内容" * 149 for number in range(4)]
    long_chunks = embed_chunks("\n\n".join(long_paragraphs), limit=512)

    assert all(len(chunk) <= 512 for chunk in long_chunks), long_chunks
    assert len(long_chunks) == len(long_paragraphs)
    assert all(
        paragraph in chunk
        for paragraph, chunk in zip(long_paragraphs, long_chunks, strict=True)
    )

    short_paragraphs = [f"段落{number}" + "内容" * 55 for number in range(6)]
    short_chunks = embed_chunks("\n\n".join(short_paragraphs), limit=512)
    packed = "\n\n".join(short_chunks)

    assert all(len(chunk) <= 512 for chunk in short_chunks), short_chunks
    assert len(short_chunks) > 1
    assert all(paragraph in packed for paragraph in short_paragraphs)
    assert short_chunks[0].split("\n\n")[-1] == short_chunks[1].split("\n\n")[0]


def test_a_chunk_is_packed_by_the_text_it_joins_not_by_its_parts() -> None:
    """The blank line between paragraphs is part of the window."""
    paragraphs = [f"paragraph-{number:02d} " + "x" * 8 for number in range(7)]
    chunks = embed_chunks("\n\n".join(paragraphs), limit=64)
    packed = "\n\n".join(chunks)

    assert all(len(chunk) <= 64 for chunk in chunks), chunks
    assert all(paragraph in packed for paragraph in paragraphs)


def test_a_message_with_nothing_to_embed_gets_no_vector() -> None:
    """A blank message renders as nothing: keyword-only, not an error."""
    message = {"role": "assistant", "content": ""}

    assert embed_text(message) == ""
    assert embed_chunks(embed_text(message)) == []


@pytest.mark.asyncio
async def test_a_message_with_nothing_to_embed_is_not_pending(tmp_path) -> None:
    """And it does not make the index unready."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await store.save_messages(
        messages=[{"role": "assistant", "content": ""}],
        embedder=embedder,
    )

    status = store.index_status(embedder)

    assert status["pending"] == 0
    assert status["ready"] is True, status["problems"]


def test_a_summary_is_keyword_only() -> None:
    """The keyword leg keeps the summary; the vector leg must not."""
    message = {"role": "user", "content": "问题"}

    assert "水 电 站" in searchable_text(message, summary="水电站")
    assert "水电站" not in embed_text(message)


def test_tool_calls_are_in_both_the_keyword_and_vector_text() -> None:
    message = {
        "role": "assistant",
        "content": "算好了",
        "tool_calls": [
            {"id": "c1", "function": {"name": "calc", "arguments": '{"e": "99*8"}'}}
        ],
    }

    text = searchable_text(message)

    assert "calc" in text and "99*8" in text
    assert "calc" in embed_text(message) and "99*8" in embed_text(message)


# --- the keyword leg ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_two_character_chinese_word_is_found(tmp_path) -> None:
    """The case FTS5 cannot do on its own: its tokenizer makes a run one token."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await _corpus(store, embedder)

    assert 1 in _ids(await store.recall(query="工具", embedder=embedder))
    assert 2 in _ids(await store.recall(query="工具", embedder=embedder))


@pytest.mark.asyncio
async def test_an_english_word_and_a_number_are_found(tmp_path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await _corpus(store, embedder)

    assert 3 in _ids(await store.recall(query="trump", embedder=embedder))
    assert 6 in _ids(await store.recall(query="792", embedder=embedder))


@pytest.mark.asyncio
async def test_a_term_that_survives_only_in_a_tool_result_is_found(tmp_path) -> None:
    """The keyword leg keeps every row's whole text, the tool result included."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(
        messages=[
            {
                "role": "assistant",
                "content": "算好了",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "calc", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "content": "792", "tool_call_id": "c1"},
        ],
        embedder=StubEmbedder(),
    )

    assert store._keyword_hits(textindex.match_expression("792"), 10, [], []) == [2]
    assert store._keyword_hits(textindex.match_expression("calc"), 10, [], []) == [1]


@pytest.mark.asyncio
async def test_characters_that_are_not_adjacent_do_not_match(tmp_path) -> None:
    """A term is a phrase, so adjacency is required — and only adjacency."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(
        messages=[{"role": "user", "content": "我 工"}], embedder=StubEmbedder()
    )

    expression = textindex.match_expression("工具")
    assert store._keyword_hits(expression, 10, [], []) == []
    assert store._keyword_hits(textindex.match_expression("我 工"), 10, [], []) == [1]


@pytest.mark.asyncio
async def test_every_term_has_to_be_present(tmp_path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await _corpus(store, embedder)

    both = textindex.match_expression("工具 类别")
    narrower = textindex.match_expression("工具 类别 水电站")

    assert store._keyword_hits(both, 10, [], []) == [2]
    assert store._keyword_hits(narrower, 10, [], []) == []


@pytest.mark.asyncio
async def test_a_query_with_no_term_is_refused(tmp_path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    with pytest.raises(EmptyQuery):
        await store.recall(query="***", embedder=StubEmbedder())


@pytest.mark.asyncio
async def test_a_bound_in_no_grammar_is_refused(tmp_path) -> None:
    """An unreadable bound is not "no results"."""
    store = MessageStore(tmp_path / "jack.messages.db")
    with pytest.raises(InvalidTimeBound):
        await store.recall(query="工具", embedder=StubEmbedder(), since="上个月")


@pytest.mark.asyncio
async def test_a_window_narrows_a_search(tmp_path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await store.save_messages(
        messages=[CORPUS[0]], embedder=embedder, created_at="2026-01-01T10:00:00+08:00"
    )

    assert _ids(await store.recall(query="工具", embedder=embedder)) == [1]
    assert await store.recall(query="工具", embedder=embedder, since="2026-06-01") == []


@pytest.mark.asyncio
async def test_a_narrow_window_reaches_the_messages_inside_it(tmp_path) -> None:
    """The window restricts the semantic page, it does not filter it after."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    old = await store.save_messages(
        messages=[{"role": "user", "content": "trump trump"}],
        embedder=embedder,
        created_at="2020-01-01T10:00:00+08:00",
    )
    inside = await store.save_messages(
        messages=[{"role": "user", "content": "trump 工具"}],
        embedder=embedder,
        created_at="2026-11-17T10:00:00+08:00",
    )

    assert _ids(
        await store.recall(sentences=["trump"], embedder=embedder, limit=1)
    ) == [old[0]]
    assert _ids(
        await store.recall(
            sentences=["trump"], embedder=embedder, limit=1, since="2026-11-16"
        )
    ) == [inside[0]]


# --- the semantic leg ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_query_no_keyword_can_match_still_returns_messages(tmp_path) -> None:
    """The semantic leg is not a refinement of the keyword one."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await _corpus(store, embedder)

    hits = await store.recall(query="计算", embedder=embedder)

    assert hits, "the semantic leg contributed nothing"
    assert store._keyword_hits(textindex.match_expression("计算"), 10, [], []) == []


@pytest.mark.asyncio
async def test_the_nearest_message_comes_first(tmp_path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await _corpus(store, embedder)

    nearest = (await store._semantic_lists(["trump"], embedder, 3, [], [], set()))[0]

    assert nearest[0][0] == 3
    assert nearest[0][1] > 0.0
    scores = [score for _, score in nearest]
    assert scores == sorted(scores, reverse=True)


@pytest.mark.asyncio
async def test_a_message_with_several_chunks_is_a_hit_once(tmp_path) -> None:
    """`k` counts chunks, and the answer is messages — so the dedup is load-bearing."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    long_message = {
        "role": "user",
        "content": "\n\n".join("工具" * 400 for _ in range(4)),
    }
    await store.save_messages(messages=[long_message], embedder=embedder)

    with sqlite3.connect(store.path) as connection:
        chunks = connection.execute("SELECT COUNT(*) FROM message_chunk").fetchone()[0]
    assert chunks > 1

    hits = await store.recall(query="工具", embedder=embedder)
    assert _ids(hits) == [1]


@pytest.mark.asyncio
async def test_a_second_sentence_can_only_add_a_message(tmp_path) -> None:
    """Several questions are several chances; one cannot cost another's find."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    for said in ("工具", "trump", "计算"):
        await store.save_messages(
            messages=[{"role": "user", "content": said}], embedder=embedder
        )

    ranked = await store.recall(sentences=["工具", "trump"], embedder=embedder)

    found = [message_id for message_id, _ in ranked]
    assert 1 in found and 2 in found, found


@pytest.mark.asyncio
async def test_a_recall_leaves_out_the_messages_already_in_hand(tmp_path) -> None:
    """A keep-list and a recall are one decision; a message in both is spent twice."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await store.save_messages(
        messages=[{"role": "user", "content": "工具 工具"}], embedder=embedder
    )
    await store.save_messages(
        messages=[{"role": "user", "content": "工具 trump"}], embedder=embedder
    )

    ranked = await store.recall(query="工具", embedder=embedder, limit=1, exclude=[1])

    assert [message_id for message_id, _ in ranked] == [2]


@pytest.mark.asyncio
async def test_a_recall_looks_past_a_chunked_excluded_message(tmp_path) -> None:
    """The keep-list is applied inside the KNN, so its chunks take no place."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    kept = "\n\n".join(["工具 工具 工具"] * 400)
    for _ in range(2):
        await store.save_messages(
            messages=[{"role": "user", "content": kept}],
            embedder=embedder,
        )
    await store.save_messages(
        messages=[{"role": "user", "content": "trump"}],
        embedder=embedder,
    )

    ranked = await store.recall(
        query="", sentences=["工具"], embedder=embedder, limit=1, exclude={1, 2}
    )

    assert [message_id for message_id, _ in ranked] == [3]


@pytest.mark.asyncio
async def test_a_recall_with_a_large_keep_list_stays_under_the_knn_ceiling(
    tmp_path,
) -> None:
    """`k` is the page, not the page plus everything already in hand."""
    import sqlite_vec

    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await store.save_messages(
        messages=[{"role": "user", "content": "工具"}], embedder=embedder
    )
    await store.save_messages(
        messages=[{"role": "user", "content": "trump"}], embedder=embedder
    )
    with store._connect() as connection:
        for index in range(4097):
            row = connection.execute(
                "INSERT INTO message_chunk (message_id, chunk_index) VALUES (1, ?)",
                (1000 + index,),
            )
            connection.execute(
                "INSERT INTO message_vec (rowid, embedding) VALUES (?, ?)",
                (
                    row.lastrowid,
                    sqlite_vec.serialize_float32([1.0, 0.0, 0.0, 0.0, 0.0]),
                ),
            )

    ranked = await store.recall(
        sentences=["工具"], embedder=embedder, limit=1, exclude={1}
    )

    assert [message_id for message_id, _ in ranked] == [2]


@pytest.mark.asyncio
async def test_a_period_recall_leaves_out_the_messages_already_in_hand(
    tmp_path,
) -> None:
    """The time-ranked branch has no similarity, so it filters the same way."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    for said in ("一", "二", "三"):
        await store.save_messages(
            messages=[{"role": "user", "content": said}], embedder=embedder
        )

    ranked = await store.recall(anchor="newest", limit=2, exclude=[2, 3])

    assert [message_id for message_id, _ in ranked] == [1]


@pytest.mark.asyncio
async def test_a_large_keep_list_is_excluded_from_the_keyword_leg_too(
    tmp_path,
) -> None:
    """The keyword leg excludes past `MAX_SQL_VARS` through its temp table."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await store.save_messages(
        embedder=embedder, messages=[{"role": "user", "content": "trump"}]
    )
    await store.save_messages(
        embedder=embedder,
        messages=[{"role": "tool", "content": "trump 工具 计算 测试"}],
    )
    big = [1, *range(10_000, 10_000 + MAX_SQL_VARS)]
    assert len(big) > MAX_SQL_VARS

    small = await store.recall(query="trump", embedder=embedder, limit=1, exclude=[1])
    large = await store.recall(query="trump", embedder=embedder, limit=1, exclude=big)

    assert [message_id for message_id, _ in small] == [2]
    assert [message_id for message_id, _ in large] == [2]


@pytest.mark.asyncio
async def test_an_excluded_id_past_sqlite_is_dropped_not_bound(tmp_path) -> None:
    """An id no row can have excludes nothing and must not reach a bind."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await store.save_messages(
        embedder=embedder, messages=[{"role": "user", "content": "trump"}]
    )
    huge = 2**70

    by_word = await store.recall(query="trump", embedder=embedder, exclude=[huge])
    by_meaning = await store.recall(
        sentences=["trump"], embedder=embedder, exclude=[huge]
    )
    by_time = await store.recall(since="2020-01-01", exclude=[huge])

    assert [message_id for message_id, _ in by_word] == [1]
    assert [message_id for message_id, _ in by_meaning] == [1]
    assert [message_id for message_id, _ in by_time] == [1]
    assert store.matched_words("trump", [1, huge]) == {1}


class _Utf8Embedder(StubEmbedder):
    """A stand-in that fails the way the real hop does on an unencodable query."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        for text in texts:
            text.encode("utf-8")
        return await super().embed(texts)


@pytest.mark.asyncio
async def test_a_lone_surrogate_question_is_repaired_before_the_embedder(
    tmp_path,
) -> None:
    """A question must reach the embedder as `storable` text."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = _Utf8Embedder()
    await store.save_messages(
        embedder=embedder, messages=[{"role": "user", "content": "工具"}]
    )
    embedder.calls.clear()

    await store.recall(sentences=["bad\ud800term"], embedder=embedder)
    await store.recall(query="bad\ud800word", embedder=embedder)

    asked = [text for call in embedder.calls for text in call]
    assert len(asked) == 2
    assert all("\ufffd" in text for text in asked)


# --- fusion, as a pure function -----------------------------------------------


def test_a_message_both_legs_found_outranks_one_leg() -> None:
    fused = fuse_ranked({"keyword": [1, 2], "semantic": [2, 3]})
    assert [message_id for message_id, _ in fused][0] == 2


def test_one_leg_alone_still_answers() -> None:
    fused = fuse_ranked({"keyword": [7, 8], "semantic": []})
    assert [message_id for message_id, _ in fused] == [7, 8]
    assert fuse_ranked({"keyword": [], "semantic": []}) == []


def test_a_weight_of_zero_leaves_a_leg_out() -> None:
    """Weighted RRF's off switch is the same arithmetic as its turning down."""
    assert fuse_ranked({"keyword": [1], "semantic": []}, weights={"keyword": 0.0}) == []
    fused = fuse_ranked({"keyword": [1], "semantic": [2]}, weights={"keyword": 0.0})
    assert [message_id for message_id, _ in fused] == [2]


def test_a_tie_falls_to_the_newer_message() -> None:
    """Deliberately arbitrary, and deliberately stable."""
    fused = fuse_ranked({"keyword": [1, 2], "semantic": [1, 2]})
    assert [message_id for message_id, _ in fused] == [1, 2]
    assert fused == fuse_ranked({"keyword": [1, 2], "semantic": [1, 2]})


def test_agreement_between_the_legs_outweighs_one_first_place() -> None:
    """Second in both legs beats first in one: 2/62 against 1/61."""
    fused = dict(fuse_ranked({"keyword": [1, 2, 3], "semantic": [4, 2]}))
    assert fused[2] > fused[4]


def test_the_keyword_leg_is_fused_into_each_question() -> None:
    """The words are evidence about a question, not about the merged list."""
    assert db._fuse_questions([], [[1, 2], [3, 4]]) == [3, 1, 4, 2]
    assert db._fuse_questions([5], [[1, 2], [3, 4]]) == [5, 3, 1, 4, 2]


# --- the index is written with the message, or not at all ---------------------


@pytest.mark.asyncio
async def test_saving_a_message_writes_both_indexes(tmp_path) -> None:
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await store.save_messages(messages=[CORPUS[0]], embedder=StubEmbedder())

    with sqlite3.connect(path) as connection:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("message", "message_fts", "message_chunk")
        }

    assert counts == {"message": 1, "message_fts": 1, "message_chunk": 1}


@pytest.mark.asyncio
async def test_a_save_that_cannot_embed_stores_nothing(tmp_path) -> None:
    """Atomic means a save that raised stored nothing."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    embedder = StubEmbedder()
    await store.save_messages(messages=[CORPUS[0]], embedder=embedder)

    with pytest.raises(RuntimeError, match="endpoint is down"):
        await store.save_messages(messages=[CORPUS[2]], embedder=FailingEmbedder())

    with sqlite3.connect(path) as connection:
        counts = [
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("message", "message_fts", "message_chunk")
        ]
    assert counts == [1, 1, 1], counts
    assert store.count() == 1


@pytest.mark.asyncio
async def test_changing_the_model_reindexes_every_message(tmp_path) -> None:
    """The cost of a new model, paid at startup rather than found at search time."""
    store = MessageStore(tmp_path / "jack.messages.db")
    first = StubEmbedder()
    await _corpus(store, first)

    second = StubEmbedder(identity="stub:two")
    await store.sync_indexes(second)

    assert sum(len(call) for call in second.calls) == len(CORPUS)
    assert store._messages_without_vectors() == []
    status = store.index_status(second)
    assert status["ready"] and status["vectors"] == len(CORPUS)


@pytest.mark.asyncio
async def test_a_changed_vector_text_contract_rebuilds_the_index(
    tmp_path, monkeypatch
) -> None:
    """The text contract is part of the vector identity, and it has to be."""
    store = MessageStore(tmp_path / "jack.messages.db")
    embedder = StubEmbedder()
    await _corpus(store, embedder)
    embedded = sum(len(call) for call in embedder.calls)

    monkeypatch.setattr(db, "EMBED_TEXT_VERSION", "next")
    status = store.index_status(embedder)
    assert not status["ready"]
    assert any("text contract" in problem for problem in status["problems"])

    await store.sync_indexes(embedder)

    assert sum(len(call) for call in embedder.calls) > embedded
    assert store.index_status(embedder)["ready"]


@pytest.mark.asyncio
async def test_a_changed_keyword_text_contract_rebuilds_the_index(
    tmp_path, monkeypatch
) -> None:
    """The fields are part of the keyword stamp, not only the tokenizer."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(messages=[CORPUS[0]], embedder=StubEmbedder())
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE message_fts SET search = 'stale'")
        connection.execute(
            "INSERT OR REPLACE INTO index_meta (key, value)"
            " VALUES ('text_version', 'old')"
        )

    monkeypatch.setattr(db, "SEARCH_TEXT_VERSION", "next")
    store._sync_text_index()

    with sqlite3.connect(store.path) as connection:
        indexed = connection.execute("SELECT search FROM message_fts").fetchone()[0]
        stamp = connection.execute(
            "SELECT value FROM index_meta WHERE key = 'text_version'"
        ).fetchone()[0]
    assert indexed == searchable_text(CORPUS[0])
    assert stamp == f"next|{textindex.RULES_VERSION}"


@pytest.mark.asyncio
async def test_a_rebuild_embeds_the_messages_in_batches(tmp_path, monkeypatch) -> None:
    """A changed model makes every message missing: one request per batch."""
    monkeypatch.setattr(db, "SYNC_BATCH", 2)
    store = MessageStore(tmp_path / "jack.messages.db")
    await _corpus(store, StubEmbedder())
    second = StubEmbedder(identity="stub:two")

    await store.sync_indexes(second)

    assert [len(call) for call in second.calls] == [2, 2, 2]
    assert store.index_status(second)["ready"]


@pytest.mark.asyncio
async def test_a_bound_list_longer_than_sqlite_takes_is_bound_in_chunks(
    tmp_path,
) -> None:
    """The cap is on the statement, not on the answer."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(messages=[CORPUS[0]], embedder=StubEmbedder())
    await store.save_messages(messages=[CORPUS[1]], embedder=StubEmbedder())

    with store._connect() as connection:
        rows = rows_in_order(
            connection,
            [1, *range(3, 40_000), 2],
            select="SELECT rowid AS message_id, * FROM message",
            column="rowid",
            key="message_id",
            limit=5,
        )

    assert [int(row["message_id"]) for row in rows] == [1, 2]


@pytest.mark.asyncio
async def test_changing_the_width_rebuilds_the_table(tmp_path) -> None:
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await _corpus(store, StubEmbedder())

    narrow = StubEmbedder(identity="stub:three", vocab=("工具", "trump"))
    await store.sync_indexes(narrow)

    with sqlite3.connect(path) as connection:
        ddl = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'message_vec'"
        ).fetchone()[0]
    assert f"float[{narrow.dimension}]" in ddl
    assert "distance_metric=cosine" in ddl
    assert store.index_status(narrow)["ready"]


@pytest.mark.asyncio
async def test_index_status_names_what_is_missing(tmp_path) -> None:
    """Readiness is looked at, not remembered."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    embedder = StubEmbedder()
    await _corpus(store, embedder)
    assert store.index_status(embedder) == {
        "messages": len(CORPUS),
        "vectors": len(CORPUS),
        "keyword": len(CORPUS),
        "pending": 0,
        "ready": True,
        "problems": [],
    }

    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM message_chunk WHERE message_id = 2")

    status = store.index_status(embedder)
    assert not status["ready"]
    assert status["problems"] == [f"1 of {len(CORPUS)} messages have no vector"]


@pytest.mark.asyncio
async def test_a_recorded_vector_table_that_is_gone_is_not_ready(tmp_path) -> None:
    """A recorded index whose table vanished cannot run a semantic search."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    embedder = StubEmbedder()
    await _corpus(store, embedder)
    with db.connection_to(path) as connection:
        connection.execute("DROP TABLE message_vec")

    status = store.index_status(embedder)

    assert not status["ready"]
    assert any("message_vec" in problem for problem in status["problems"])


@pytest.mark.asyncio
async def test_a_restart_rebuilds_a_vector_table_that_went_missing(tmp_path) -> None:
    """The advice a damaged index gives has to be true."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    embedder = StubEmbedder()
    await _corpus(store, embedder)
    with db.connection_to(path) as connection:
        connection.execute("DROP TABLE message_vec")

    await store.sync_indexes(embedder)

    assert store.index_status(embedder)["ready"] is True


# --- and the loop is not held while it happens --------------------------------


@pytest.mark.asyncio
async def test_the_writes_happen_on_another_thread(tmp_path) -> None:
    """`async` is not what keeps the loop free; the thread hop is."""
    store = MessageStore(tmp_path / "jack.messages.db")
    seen: dict[str, int] = {}
    original = store._write_messages

    def spy(rows, vectors, messages, live):
        seen["writes"] = threading.get_ident()
        return original(rows, vectors, messages, live)

    store._write_messages = spy  # type: ignore[method-assign]
    seen["loop"] = threading.get_ident()
    await store.save_messages(messages=[CORPUS[0]], embedder=StubEmbedder())

    assert seen["writes"] != seen["loop"]


@pytest.mark.asyncio
async def test_a_model_that_answers_nothing_is_not_a_finished_index(tmp_path) -> None:
    """An empty answer is a failure, not the end of the work."""

    class Silent(StubEmbedder):
        async def embed(self, texts):
            return []

    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(messages=[CORPUS[0]], embedder=StubEmbedder())

    with pytest.raises(RuntimeError) as raised:
        await store.sync_indexes(Silent(identity="stub:silent"))

    assert "searchable only by keyword" in str(raised.value)


@pytest.mark.asyncio
async def test_a_partial_embedding_is_refused_before_the_message_is_written(
    tmp_path,
) -> None:
    """A short answer at the save path is refused before anything is written."""

    class Partial(StubEmbedder):
        async def embed(self, texts):
            return await super().embed(texts[:-1])

    store = MessageStore(tmp_path / "jack.messages.db")
    messages = [
        {"role": "user", "content": "x" * 1200},
        {"role": "assistant", "content": "y" * 1200},
    ]

    with pytest.raises(RuntimeError) as raised:
        await store.save_messages(messages=messages, embedder=Partial())

    assert "searchable only by keyword" in str(raised.value)
    assert store.count() == 0, "a save that raised stored nothing"


@pytest.mark.asyncio
async def test_the_loop_keeps_running_while_a_message_is_embedded(tmp_path) -> None:
    """Coordination rather than a stopwatch: something else gets to run during a save."""
    ran = asyncio.Event()

    class Slow(StubEmbedder):
        async def embed(self, texts):
            await asyncio.wait_for(ran.wait(), timeout=30)
            return await super().embed(texts)

    async def heartbeat() -> None:
        await asyncio.sleep(0.005)
        ran.set()

    store = MessageStore(tmp_path / "jack.messages.db")
    beat = asyncio.create_task(heartbeat())
    try:
        await store.save_messages(messages=[CORPUS[0]], embedder=Slow())
    finally:
        beat.cancel()

    assert ran.is_set(), "the loop was held while the message was embedded"


def test_a_python_that_cannot_load_the_extension_says_which_it_is(
    tmp_path, monkeypatch
) -> None:
    """The hard dependency failing, and failing legibly."""
    import sqlite_vec

    def explode(connection):
        raise OSError("cannot open shared object file")

    monkeypatch.setattr(sqlite_vec, "load", explode)

    with pytest.raises(VectorIndexUnavailable, match="cannot load sqlite-vec"):
        MessageStore(tmp_path / "jack.messages.db")
