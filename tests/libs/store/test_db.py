"""The message store, on its own.

Every other test reaches the store through two MCP hops and a scripted model, so
what they can assert is what survives the trip.  These are about the store
itself: the shape of the table, what a saved message reads back as, and the two
rules that live on the save path rather than in any caller — an image becomes a
note, and a damaged row does not take the rest of the history with it.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime

import pytest

from slife.helpers.clock import at, now
from slife.helpers.fs import WINDOWS_RESERVED_NAMES
from slife.helpers.timeutil import InvalidTimeBound
from slife.libs.agent import attachments
from slife.libs.agent.loop import harness_call
from slife.libs.agent.messages import Usage
from slife.libs.agent.tools import CHECK_NEW_ANSWER, CHECK_NEW_INPUT
from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
from slife.libs.store import index
from slife.libs.store.catalogue import ToolStore
from slife.libs.store.db import (
    _MESSAGE_COLUMNS,
    MAX_AGENT_NAME,
    MessageStore,
    MissingMessages,
    RowMeta,
    StaleSchema,
    UnreadableMessages,
    message_kind,
    message_text,
    safe_agent_name,
    store_for,
    strip_images,
)
from slife.libs.store.index import _rowid
from tests.fakes import StubEmbedder

pytestmark = pytest.mark.unit

#: Saving embeds each message, and these tests are about what the store does
#: with a message rather than about the model that produced the vector — so they
#: all save through the same stub.
EMBEDDER = StubEmbedder()


def _pair(name: str, result: str) -> list[dict]:
    """A harness tool pair: the assistant call and its tool result."""
    call = harness_call(name)
    return [
        {"role": "assistant", "content": None, "tool_calls": [call.to_wire()]},
        {"role": "tool", "content": result, "tool_call_id": call.id},
    ]


def test_the_table_is_the_agreed_schema(tmp_path) -> None:
    """The columns are the contract — including the ones nothing writes yet."""
    store = MessageStore(tmp_path / "jack.messages.db")
    with sqlite3.connect(store.path) as connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(message)")]

    assert columns == [
        "message",
        "kind",
        "summary",
        "tags",
        "created_at",
        "channel",
        "who_helped",
        "what_model",
        "token_count",
        "context_tokens",
        "usage",
    ]
    assert frozenset(columns) == _MESSAGE_COLUMNS


@pytest.mark.asyncio
async def test_a_saved_run_reads_back_whole(tmp_path) -> None:
    """Every row comes back with its own message; the bill rides the last row."""
    store = MessageStore(tmp_path / "jack.messages.db")
    messages = [
        *_pair(CHECK_NEW_INPUT, "what is 2+2?"),
        {"role": "assistant", "content": "It is 42."},
        *_pair(CHECK_NEW_ANSWER, "the answer"),
    ]
    usage = Usage(
        prompt_tokens=200, completion_tokens=45, cache_read=150, cache_creation=20
    )
    ids = await store.save_messages(
        embedder=EMBEDDER,
        messages=messages,
        channel="tui",
        who_helped="jack",
        what_model="deepseek/deepseek-flash",
        token_count=usage.total_tokens,
        context_tokens=135,
        usage=usage,
        summary="a question",
        tags="math",
        created_at="2026-10-07T08:00:00+08:00",
        completed_at="2026-10-07T08:00:02+08:00",
    )

    assert ids == [1, 2, 3, 4, 5]
    assert store.count() == 5
    records, total = store.messages()
    assert total == 5
    by_id = {record.message_id: record for record in records}
    assert by_id[2].kind == "input"
    assert by_id[2].message["content"] == "what is 2+2?"
    assert by_id[2].channel == "tui"
    assert by_id[2].created_at == "2026-10-07T08:00:00+08:00"
    assert by_id[2].to_listing()["created_at"] == "2026-10-07T08:00+08:00", (
        "the listing shows time to the minute"
    )
    assert by_id[3].kind == "assistant"
    assert by_id[3].message["content"] == "It is 42."
    assert by_id[5].kind == "answer"
    assert by_id[5].message["content"] == "the answer"
    assert by_id[5].created_at == "2026-10-07T08:00:02+08:00"
    # The summary and tags sit on the answer row; the bill on the last row.
    assert (by_id[5].summary, by_id[5].tags) == ("a question", "math")
    assert by_id[5].who_helped == "jack"
    assert by_id[5].what_model == "deepseek/deepseek-flash"
    assert (by_id[5].token_count, by_id[5].context_tokens) == (245, 135)
    assert by_id[5].usage == usage
    assert by_id[5].to_wire()["usage"] == usage.to_wire()
    assert by_id[3].summary == ""


@pytest.mark.asyncio
async def test_a_usage_object_that_parses_but_is_foreign_drops_the_split(
    tmp_path, caplog
) -> None:
    """A parseable foreign object is not an all-zero split."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    usage = Usage(
        prompt_tokens=200, completion_tokens=45, cache_read=150, cache_creation=20
    )
    ids = await store.save_messages(
        embedder=EMBEDDER,
        messages=[{"role": "user", "content": "hi"}],
        token_count=usage.total_tokens,
        context_tokens=135,
        usage=usage,
    )
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE message SET usage = ? WHERE rowid = ?",
            ('{"prompt": 10}', ids[-1]),
        )

    with caplog.at_level(logging.WARNING, logger="slife.libs.store.db"):
        record = store.message(ids[-1])

    assert record is not None and record.usage is None
    assert record.token_count == usage.total_tokens
    assert "not this build's breakdown" in caplog.text


@pytest.mark.asyncio
async def test_messages_are_newest_first(tmp_path) -> None:
    """The order is the rowid's — not the clock's."""
    store = MessageStore(tmp_path / "jack.messages.db")
    for text in ("first", "second", "third"):
        await store.save_messages(
            embedder=EMBEDDER, messages=[{"role": "user", "content": text}]
        )

    records, total = store.messages()
    assert [r.message["content"] for r in records] == ["third", "second", "first"]
    assert total == 3

    records, _ = store.messages(limit=2)
    assert [r.message["content"] for r in records] == ["third", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "not json",
        '"hello"',
        "5",
        "[1, 2]",
        "null",
        '{"role": "nobody", "content": "hi"}',
        '{"role": "assistant", "content": "hi", "tool_calls": "oops"}',
        '{"role": "assistant", "content": "hi", "tool_calls": [1]}',
        '{"role": "assistant", "content": "hi", "tool_calls": [{"function": "x"}]}',
        '{"role": "assistant", "content": "hi", "tool_calls": [{}]}',
        '{"role": "assistant", "content": "hi", "tool_calls": [{"function": {}}]}',
        '{"role": "assistant", "content": "hi", "tool_calls": [{"function": {"name": ""}}]}',
        '{"role": "assistant", "content": "hi", "tool_calls": [{"function": {"name": 7}}]}',
    ],
)
async def test_a_damaged_row_does_not_hide_the_others(tmp_path, caplog, damage) -> None:
    """One unreadable message is one message, not a history that cannot be read."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await store.save_messages(
        embedder=EMBEDDER, messages=[{"role": "assistant", "content": "one"}]
    )
    await store.save_messages(
        embedder=EMBEDDER, messages=[{"role": "assistant", "content": "two"}]
    )

    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE message SET message = ? WHERE rowid = 1", (damage,))
        connection.execute("DELETE FROM message_chunk WHERE message_id = 1")

    with caplog.at_level(logging.WARNING, logger="slife.libs.store.db"):
        records, _ = store.messages()
        listing = records[1].to_listing()
        status = store.index_status(EMBEDDER)
        await store.sync_indexes(EMBEDDER)

    assert records[0].message == {"role": "assistant", "content": "two"}
    assert records[1].message == {}
    assert records[1].body_unreadable is True, "damage is not an empty message"
    assert records[0].body_unreadable is False
    assert listing["preview"] == "" and listing["message_id"] == 1
    assert listing["unreadable"] is True
    assert status["ready"] is True, status["problems"]
    assert "message 1's body" in caplog.text


@pytest.mark.asyncio
async def test_a_summary_over_a_damaged_row_is_still_written(tmp_path) -> None:
    """`update_summary` reads the row the way every other reader does."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await store.save_messages(
        embedder=EMBEDDER, messages=[{"role": "user", "content": "hi"}]
    )
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE message SET message = ? WHERE rowid = 1", ("[1, 2]",)
        )

    assert store.update_summary(1, summary="a note", tags="filed") is True
    record = store.message(1)
    assert record is not None and (record.summary, record.tags) == ("a note", "filed")


@pytest.mark.asyncio
async def test_a_summary_update_takes_the_write_lock_before_it_reads(
    tmp_path, monkeypatch
) -> None:
    """The read and the write are one transaction, not a read then a write."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await store.save_messages(
        embedder=EMBEDDER, messages=[{"role": "user", "content": "hi"}]
    )

    statements: list[str] = []
    original = index.connect_to

    def traced(target):
        connection = original(target)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(index, "connect_to", traced)
    assert store.update_summary(1, tags="planning") is True

    assert statements[0].strip().upper() == "BEGIN IMMEDIATE", statements


@pytest.mark.asyncio
async def test_the_live_context_is_opaque_json_that_round_trips(tmp_path) -> None:
    """The store keeps the value and never reads its shape — any JSON value."""
    store = MessageStore(tmp_path / "jack.messages.db")
    assert store.context() is None, "a fresh file has no live context recorded"
    for value in (
        {"kind": "any_kind", "state": {"anything": [1, 2]}},
        [3, 1],
        [],
        {"nested": {"a": True}},
    ):
        assert store.set_context(value) == value
        assert store.context() == value


@pytest.mark.asyncio
async def test_a_saved_run_advances_the_live_state_in_the_save(tmp_path) -> None:
    """The on-save hook runs inside the save's transaction with the stored value."""
    from slife.libs.store.db import LiveAppend

    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    seen: list[tuple[object, list[int], list[dict]]] = []

    def extend(payload, message_ids, messages):
        seen.append((payload, list(message_ids), messages))
        base = list((payload or {}).get("kept", []))
        return {"kept": [*base, *message_ids]}

    live = LiveAppend(extend=extend)
    first = await store.save_messages(
        messages=[{"role": "user", "content": "hi"}],
        embedder=EMBEDDER,
        live=live,
    )
    second = await store.save_messages(
        messages=[{"role": "user", "content": "again"}],
        embedder=EMBEDDER,
        live=live,
    )
    assert store.context() == {"kept": [*first, *second]}
    assert seen[0][0] is None, "a fresh conversation's first save builds the state"
    assert seen[1][0] == {"kept": first}, "the next save extends it"
    assert seen[0][1] == first
    assert seen[1][2] == [{"role": "user", "content": "again"}]


@pytest.mark.asyncio
async def test_a_refused_live_append_rolls_the_save_back(tmp_path) -> None:
    """The message rows, their indexes and the live value are one transaction."""
    from slife.libs.store.db import LiveAppend

    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await store.save_messages(
        messages=[{"role": "user", "content": "hi"}], embedder=EMBEDDER
    )
    store.set_context({"kept": "as it was"})

    def refuse(payload, message_ids, messages):
        raise ValueError("the live context was written by another kind")

    with pytest.raises(ValueError, match="another kind"):
        await store.save_messages(
            messages=[{"role": "user", "content": "again"}],
            embedder=EMBEDDER,
            live=LiveAppend(extend=refuse),
        )
    assert store.context() == {"kept": "as it was"}
    assert store.count() == 1, "the refused save stored no message"


@pytest.mark.asyncio
async def test_a_save_without_a_live_hook_leaves_the_context_untouched(
    tmp_path,
) -> None:
    """A direct store write with no kind hook records no live context."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(
        messages=[{"role": "user", "content": "hi"}], embedder=EMBEDDER
    )
    assert store.context() is None


def test_a_legacy_context_row_reads_back_as_the_stored_json(tmp_path) -> None:
    """The store is policy-transparent: the column holds one JSON value."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO context (id, message_ids) VALUES (1, '[1, 2]')")
    assert store.context() == [1, 2]

    store.set_context({"kept": [2]})
    with sqlite3.connect(path) as connection:
        raw = connection.execute(
            "SELECT message_ids FROM context WHERE id = 1"
        ).fetchone()[0]
    assert json.loads(raw) == {"kept": [2]}


def test_a_damaged_context_value_is_refused_not_read_as_absent(tmp_path) -> None:
    """A value that is not JSON is damage, not an unrecorded context."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO context (id, message_ids) VALUES (1, 'not json')"
        )
    with pytest.raises(ValueError, match="context.message_ids"):
        store.context()


def test_a_null_context_value_is_refused_not_read_as_absent(tmp_path) -> None:
    """JSON `null` is damage too: `None` is the store's "nothing recorded" sentinel."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO context (id, message_ids) VALUES (1, 'null')")
    with pytest.raises(ValueError, match="context.message_ids"):
        store.context()
    with pytest.raises(ValueError, match="cannot be null"):
        store.set_context(None)


@pytest.mark.asyncio
async def test_a_save_over_a_null_context_rolls_back(tmp_path) -> None:
    """The append hook never sees a stored `null` as an absent context."""
    from slife.libs.store.db import LiveAppend

    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO context (id, message_ids) VALUES (1, 'null')")
    seen: list[object] = []

    def extend(payload, message_ids, messages):
        seen.append(payload)
        return {"kept": message_ids}

    with pytest.raises(ValueError, match="context.message_ids"):
        await store.save_messages(
            messages=[{"role": "user", "content": "hi"}],
            embedder=EMBEDDER,
            live=LiveAppend(extend=extend),
        )
    assert seen == [], "the hook never ran on the damaged row"
    assert store.count() == 0, "the refused save stored no message"


@pytest.mark.asyncio
async def test_a_missing_live_context_row_is_reported_not_dropped(tmp_path) -> None:
    """A name with no row is damage, not a shorter conversation."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "the question", at=now())

    records, missing = store.fetch_messages([1, 404])
    assert [record.message_id for record in records] == [1]
    assert missing == [404]

    with pytest.raises(MissingMessages) as raised:
        store.messages_by_ids([1, 404])
    assert raised.value.ids == [404]
    assert "404" in str(raised.value) and "repair" in str(raised.value)


@pytest.mark.asyncio
async def test_an_unreadable_live_context_row_is_not_read_as_empty(tmp_path) -> None:
    """The strict reader refuses a damaged body; the browse carries the flag."""
    path = tmp_path / "jack.messages.db"
    store = MessageStore(path)
    await _message(store, "the question", at=now())
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE message SET message = ? WHERE rowid = 1", ('"not a message"',)
        )

    (record,), _ = store.messages()
    assert record.body_unreadable is True
    with pytest.raises(UnreadableMessages) as raised:
        store.messages_by_ids([1])
    assert raised.value.ids == [1]
    assert "cannot be read" in str(raised.value)


@pytest.mark.asyncio
async def test_a_summary_that_cannot_be_encoded_does_not_lose_the_message(
    tmp_path,
) -> None:
    """The text columns are `storable` too, not only the message body."""
    store = MessageStore(tmp_path / "jack.messages.db")

    ids = await store.save_messages(
        embedder=EMBEDDER,
        messages=[{"role": "user", "content": "hi"}],
        summary="half a character: \ud83d",
        tags="tag\ud83d",
        channel="chan\ud83d",
        who_helped="ja\ud83dck",
        what_model="local/b\ud83dig",
    )

    assert ids == [1]
    record = store.message(1)
    assert record is not None
    assert record.summary == "half a character: \ufffd"
    assert record.tags == "tag\ufffd"
    assert record.channel == "chan\ufffd"
    assert record.who_helped == "ja\ufffdck"
    assert record.what_model == "local/b\ufffdig"
    assert store.update_summary(1, summary="again \ud83d") is True
    record = store.message(1)
    assert record is not None and record.summary == "again \ufffd"


def test_an_insert_that_recorded_nothing_is_not_a_rowid_of_zero() -> None:
    """`lastrowid or 0` is a wrong fact, not a default."""

    class Nothing:
        lastrowid = None

    with pytest.raises(RuntimeError) as raised:
        _rowid(Nothing(), what="a message")
    assert "a message" in str(raised.value)


def test_a_file_with_an_old_turn_table_is_refused(tmp_path) -> None:
    """A file with a `turn` table is refused exactly as its `run` sibling."""
    path = tmp_path / "jack.messages.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE turn (turn_id INTEGER PRIMARY KEY, messages TEXT)"
        )

    with pytest.raises(StaleSchema) as refusal:
        MessageStore(path)

    assert "`turn` table" in str(refusal.value)
    assert "delete it" in str(refusal.value)


def test_a_file_from_the_previous_schema_is_refused(tmp_path, caplog) -> None:
    """A file this build cannot read is refused, not rebuilt beside itself."""
    path = tmp_path / "jack.messages.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE run (id INTEGER PRIMARY KEY, prompt TEXT)")
        connection.execute("INSERT INTO run (prompt) VALUES ('from before')")

    with caplog.at_level(logging.ERROR, logger="slife.libs.store.db"):
        with pytest.raises(StaleSchema) as refusal:
            MessageStore(path)
        with pytest.raises(StaleSchema):
            MessageStore(path)

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, errors
    assert str(path) in str(refusal.value)
    assert "delete it" in str(refusal.value)
    # The refusal runs before the DDL, so the old file is exactly as it was.
    with sqlite3.connect(path) as connection:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert tables == {"run"}


def test_a_file_from_before_the_usage_breakdown_is_refused(tmp_path, caplog) -> None:
    """A column is the one addition `CREATE TABLE IF NOT EXISTS` cannot make."""
    path = tmp_path / "jack.messages.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE message ("
            " message TEXT NOT NULL DEFAULT '{}',"
            " created_at TEXT NOT NULL,"
            " token_count INTEGER NOT NULL DEFAULT 0,"
            " context_tokens INTEGER NOT NULL DEFAULT 0)"
        )

    with caplog.at_level(logging.ERROR, logger="slife.libs.store.db"):
        with pytest.raises(StaleSchema) as refusal:
            MessageStore(path)
        with pytest.raises(StaleSchema):
            MessageStore(path)

    message = str(refusal.value)
    assert str(path) in message
    assert "usage" in message and "summary" in message

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, errors


def test_a_refused_file_is_left_as_it_was_found(tmp_path) -> None:
    """The check runs before the DDL, so a file that is refused is not written."""
    path = tmp_path / "jack.messages.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE message (message TEXT NOT NULL DEFAULT '{}')")

    with pytest.raises(StaleSchema):
        MessageStore(path)

    with sqlite3.connect(path) as connection:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert tables == {"message"}


@pytest.mark.asyncio
async def test_surrogates_are_normalised_rather_than_losing_the_message(
    tmp_path,
) -> None:
    """Text SQLite cannot encode must not cost the whole record."""
    store = MessageStore(tmp_path / "jack.messages.db")
    emoji_as_escaped = json.loads('"\\ud83d\\ude00"')

    ids = await store.save_messages(
        embedder=EMBEDDER,
        messages=[
            {"role": "user", "content": "an emoji: " + emoji_as_escaped},
            {"role": "assistant", "content": "half a character: \ud800"},
        ],
    )

    assert ids == [1, 2]
    records, _ = store.messages()
    assert [record.message for record in records] == [
        {"role": "assistant", "content": "half a character: \ufffd"},
        {"role": "user", "content": "an emoji: \U0001f600"},
    ]


@pytest.mark.asyncio
async def test_agents_are_isolated_by_file(tmp_path, monkeypatch) -> None:
    """Written to that agent's database, and reachable from no other."""
    monkeypatch.setenv(DATA_ENV_VAR, str(tmp_path))
    jack, jill = store_for("jack"), store_for("jill")

    await jack.save_messages(
        embedder=EMBEDDER, messages=[{"role": "user", "content": "mine"}]
    )

    assert jack.path != jill.path
    assert jack.count() == 1
    assert jill.count() == 0


@pytest.mark.asyncio
async def test_a_subagents_store_is_its_own_directory(tmp_path, monkeypatch) -> None:
    """One directory in, under the agent that made it, and nobody else's."""
    monkeypatch.setenv(DATA_ENV_VAR, str(tmp_path))
    jack = store_for("jack")
    researcher = store_for("jack", "researcher")

    await researcher.save_messages(
        embedder=EMBEDDER, messages=[{"role": "user", "content": "mine"}]
    )

    assert researcher.path == agent_dir("jack", "researcher") / "messages.db"
    assert researcher.path != jack.path
    assert researcher.count() == 1
    assert jack.count() == 0


@pytest.mark.asyncio
async def test_an_oversized_tool_result_is_kept_whole(tmp_path) -> None:
    """The record keeps what happened; bounding is the context's job."""
    store = MessageStore(tmp_path / "jack.messages.db")
    big = "A" * 50000

    ids = await store.save_messages(
        embedder=EMBEDDER,
        messages=[{"role": "tool", "content": big, "tool_call_id": "c1"}],
    )

    found = store.message(ids[0])
    assert found is not None
    assert big in json.dumps(found.message), "the whole of it, not a digest"


@pytest.mark.parametrize(
    ("name", "head"),
    [
        ("jack", "jack"),
        ("jack/../jill", "jack_.._jill"),
        ("a/b", "a_b"),
        ("../../etc/passwd", "etc_passwd"),
        (" jack ", "jack"),
        (".jack", "jack"),
    ],
)
def test_an_agent_name_becomes_a_filename(name: str, head: str) -> None:
    """A name already fit to be a file is itself; a changed one keeps a digest."""
    made = safe_agent_name(name)

    if name == head:
        assert made == head, "a name that is already a filename is not changed"
    else:
        assert made.startswith(f"{head}-"), made
        assert len(made) <= MAX_AGENT_NAME


def test_a_sanitised_name_is_already_a_filename() -> None:
    """The answer is a fixed point, and a subagent's identity depends on it."""
    for name in ("my agent", "a/b", ".jack", " jack ", "a" * 100):
        made = safe_agent_name(name)
        assert safe_agent_name(made) == made


def test_two_names_that_clean_alike_do_not_share_a_store() -> None:
    """Injective, because it names a database."""
    for first, second in (
        ("my agent", "my_agent"),
        (".jack", "jack"),
        ("a/b", "a?b"),
        (" a", "a"),
    ):
        assert safe_agent_name(first) != safe_agent_name(second)


@pytest.mark.parametrize("name", ["..", "../", "...", "/", "", "  "])
def test_a_name_that_cannot_name_a_file_is_refused(name: str) -> None:
    """Saying no beats writing somewhere nobody intended."""
    with pytest.raises(ValueError):
        safe_agent_name(name)


def test_a_name_with_a_surrogate_is_sanitised_not_a_codec_error() -> None:
    """The digest is of text a provider can emit."""
    for raw in ("a\ud800b", "a😀b"):
        made = safe_agent_name(raw)
        assert made.startswith("a_b-"), made
        assert safe_agent_name(made) == made


# --- browsing: the window, the page, and the listing --------------------------


async def _message(store: MessageStore, text: str, *, at: str, tokens: int = 0):
    ids = await store.save_messages(
        embedder=EMBEDDER,
        messages=[{"role": "user", "content": text}],
        created_at=at,
        completed_at=at,
        token_count=tokens,
    )
    return ids[0]


@pytest.mark.asyncio
async def test_a_window_bounds_what_comes_back_and_what_total_counts(tmp_path) -> None:
    """`total` is the window's, not the table's."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "old", at="2026-01-01T10:00:00+08:00")
    await _message(store, "middle", at="2026-06-01T10:00:00+08:00")
    await _message(store, "new", at="2026-10-01T10:00:00+08:00")

    records, total = store.messages(since="2026-05-01", limit=5)
    assert [table(record) for record in records] == ["new", "middle"]
    assert total == 2

    records, total = store.messages(since="2026-05-01", until="2026-09-30", limit=5)
    assert [table(r) for r in records] == ["middle"] and total == 1

    records, total = store.messages(limit=5)
    assert [table(r) for r in records] == ["new", "middle", "old"] and total == 3


@pytest.mark.asyncio
async def test_a_date_only_until_excludes_the_next_midnight(tmp_path) -> None:
    """A date names a whole day, and the day after starts outside it."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "named day", at=at(datetime(2026, 1, 1, 23, 59, 59)))
    await _message(store, "next midnight", at=at(datetime(2026, 1, 2, 0, 0, 0)))

    records, total = store.messages(until="2026-01-01", limit=5)
    assert [table(record) for record in records] == ["named day"]
    assert total == 1


@pytest.mark.asyncio
async def test_a_window_compares_instants_not_offset_strings(tmp_path) -> None:
    """The column holds local time with an offset, and offsets are not ordered."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "before", at="2026-10-25T00:15:00+00:00")
    await _message(store, "after", at="2026-10-25T01:15:00+00:00")

    records, total = store.messages(since="2026-10-25T01:30:00+01:00", limit=5)
    assert [table(record) for record in records] == ["after"] and total == 1

    records, total = store.messages(until="2026-10-25T01:30:00+01:00", limit=5)
    assert [table(record) for record in records] == ["before"] and total == 1


def table(record) -> str:
    return record.message["content"]


@pytest.mark.asyncio
async def test_a_relative_bound_is_resolved_before_it_reaches_sql(tmp_path) -> None:
    """A word a model wrote narrows the window like a date does."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "long ago", at="2001-01-01T10:00:00+08:00")
    await _message(store, "today", at=now())

    records, total = store.messages(since="today", limit=5)
    assert [table(r) for r in records] == ["today"] and total == 1


@pytest.mark.asyncio
async def test_a_bound_in_no_grammar_is_refused_rather_than_matching_nothing(
    tmp_path,
) -> None:
    """An unknown bound must not read like an empty history."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "anything", at=now())

    with pytest.raises(InvalidTimeBound):
        store.messages(since="上个月", limit=5)


def test_a_bound_the_instant_conversion_cannot_place_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`time_window` promises `InvalidTimeBound` for a bound it cannot place."""
    from slife.libs.store import index

    def unrepresentable(_bound: str) -> str:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(index, "instant_bound", unrepresentable)
    with pytest.raises(InvalidTimeBound):
        index.time_window("2026-01-01", None)
    with pytest.raises(InvalidTimeBound):
        index.time_window(None, "2026-01-01")


@pytest.mark.asyncio
async def test_paging_walks_back_one_page_at_a_time(tmp_path) -> None:
    """Ten messages, pages walked by offset, each message exactly once."""
    store = MessageStore(tmp_path / "jack.messages.db")
    for number in range(10):
        await _message(store, f"message {number}", at="2026-10-07T10:00:00+08:00")

    seen: list[str] = []
    for offset in (0, 3, 6, 9):
        records, total = store.messages(limit=3, offset=offset)
        seen.extend(table(record) for record in records)
        assert total == 10

    assert seen == [f"message {number}" for number in reversed(range(10))]
    assert len(set(seen)) == 10


def test_an_offset_past_sqlite_is_an_empty_page_not_an_overflow(tmp_path) -> None:
    """An offset past the signed 64-bit range answers the empty page."""
    store = MessageStore(tmp_path / "jack.messages.db")
    assert store.messages(limit=5, offset=2**63) == ([], 0)


@pytest.mark.asyncio
async def test_a_listing_carries_the_message_line(tmp_path) -> None:
    """One line per message: id, role, kind, preview — cut, announced."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(
        embedder=EMBEDDER,
        messages=[
            *_pair(CHECK_NEW_INPUT, "what is 2+2?"),
            {"role": "assistant", "content": "It is 4."},
        ],
        created_at=now(),
        token_count=12,
    )

    records, _ = store.messages()
    by_id = {record.message_id: record for record in records}
    listing = by_id[2].to_listing()

    assert set(listing) == {
        "message_id",
        "created_at",
        "role",
        "kind",
        "channel",
        "preview",
        "unreadable",
    }
    assert listing["kind"] == "input"
    assert listing["preview"] == "what is 2+2?"
    assert listing["unreadable"] is False
    assert listing["created_at"] and listing["message_id"] == 2
    assert by_id[3].to_listing()["kind"] == "assistant"
    assert by_id[3].to_listing()["preview"] == "It is 4."


def test_message_kind_names_a_harness_pair_and_a_plain_row() -> None:
    """The kind column's derivation: input / answer / tool_call / thinking / result."""
    call = harness_call(CHECK_NEW_INPUT)
    assert message_kind({"role": "user", "content": "u"}) == "input"
    assert (
        message_kind(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [call.to_wire()],
            }
        )
        == "tool_call"
    )
    assert (
        message_kind({"role": "tool", "content": "x", "tool_call_id": call.id})
        == "input"
    )
    answer = harness_call(CHECK_NEW_ANSWER)
    assert (
        message_kind({"role": "tool", "content": "x", "tool_call_id": answer.id})
        == "answer"
    )
    assert (
        message_kind({"role": "tool", "content": "x", "tool_call_id": "c1"}) == "result"
    )
    assert (
        message_kind({"role": "assistant", "content": "", "thinking": "hmm"})
        == "thinking"
    )


@pytest.mark.asyncio
async def test_derived_fields_go_to_the_rows_columns_not_its_body(tmp_path) -> None:
    """`_at` and `_channel` become columns; the body is the native LLM message."""
    store = MessageStore(tmp_path / "jack.messages.db")
    ids = await store.save_messages(
        embedder=EMBEDDER,
        messages=[
            {
                "role": "user",
                "content": "one",
                "_at": "2026-12-29T10:00:00+08:00",
                "_channel": "wechat",
            },
            {
                "role": "assistant",
                "content": "2",
                "_at": "2026-12-29T10:00:05+08:00",
            },
        ],
    )
    records, _ = store.messages()
    by_id = {record.message_id: record for record in records}
    assert by_id[ids[0]].created_at == "2026-12-29T10:00:00+08:00"
    assert by_id[ids[0]].channel == "wechat"
    assert by_id[ids[1]].created_at == "2026-12-29T10:00:05+08:00"
    assert all(
        not key.startswith("_") and key != "channel"
        for record in records
        for key in record.message
    ), "no derived field is kept in the message body"
    meta = store.meta(ids)
    assert meta[ids[0]] == RowMeta(kind="input", created_at="2026-12-29T10:00:00+08:00")
    assert meta[ids[1]] == RowMeta(
        kind="assistant", created_at="2026-12-29T10:00:05+08:00"
    )
    assert store.meta([999]) == {}
    # Without an envelope time the row still takes the run's time: start for
    # the input row, end for the rest.
    plain = await store.save_messages(
        embedder=EMBEDDER,
        messages=[
            {"role": "user", "content": "3"},
            {"role": "assistant", "content": "4"},
        ],
        created_at="2026-12-29T10:02:00+08:00",
        completed_at="2026-12-29T10:03:00+08:00",
    )
    assert store.meta(plain)[plain[0]].created_at == "2026-12-29T10:02:00+08:00"
    assert store.meta(plain)[plain[1]].created_at == "2026-12-29T10:03:00+08:00"


@pytest.mark.asyncio
async def test_a_summary_rewrites_the_text_the_message_is_found_by(tmp_path) -> None:
    """The keyword index is a copy, so a summary has to rewrite it too."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(
        embedder=EMBEDDER,
        messages=[{"role": "user", "content": "what is the plan?"}],
        created_at=now(),
    )

    assert store.update_summary(1, summary="the quarterly forecast", tags="planning")
    record = store.message(1)
    assert record is not None
    assert (record.summary, record.tags) == ("the quarterly forecast", "planning")
    found = await store.recall(query="forecast", embedder=EMBEDDER)
    assert [message_id for message_id, _ in found][0] == 1

    assert store.update_summary(1, tags="budget")
    record = store.message(1)
    assert record is not None and (record.summary, record.tags) == (
        "the quarterly forecast",
        "budget",
    )
    # An empty value clears the field it names, and the index with it.
    assert store.update_summary(1, summary="")
    record = store.message(1)
    assert record is not None and (record.summary, record.tags) == ("", "budget")
    assert store.matched_words("forecast", [1]) == set()
    assert not store.update_summary(99, summary="nowhere")
    assert not store.update_summary(1)


@pytest.mark.asyncio
async def test_a_cut_message_says_it_was_cut(tmp_path) -> None:
    """`…`, because a silent cut is a short answer somebody acts on."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "x" * 5000, at=now())

    (record,), _ = store.messages(limit=1)
    listing = record.to_listing(chars=10)

    assert listing["preview"] == "x" * 10 + "…"


@pytest.mark.asyncio
async def test_an_image_is_not_what_gets_stored(tmp_path) -> None:
    """The bytes stop at the model; the record keeps a note saying they were there."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(
        embedder=EMBEDDER,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this? cat.png"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + "A" * 4000},
                    },
                ],
            },
            {"role": "assistant", "content": "A cat."},
        ],
        created_at=now(),
    )

    records, _ = store.messages()
    user = next(record for record in records if record.message.get("role") == "user")
    text = message_text(user.message["content"])

    assert "cat.png" in text, "the file is still named, so it can be sent again"
    assert "image/png" in text and "not stored" in text
    assert "~2 KB" in text, "how big it was, so a reader knows what it is missing"
    assert "A" * 100 not in text

    with sqlite3.connect(store.path) as connection:
        raw = connection.execute("SELECT message FROM message").fetchall()
    assert all("A" * 100 not in str(row[0]) for row in raw)


@pytest.mark.asyncio
async def test_the_image_is_still_there_for_the_run_that_used_it(tmp_path) -> None:
    """What the live conversation holds is not what the database holds."""
    store = MessageStore(tmp_path / "jack.messages.db")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this? cat.png"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
            ],
        }
    ]

    await store.save_messages(embedder=EMBEDDER, messages=messages, created_at=now())

    assert messages[0]["content"][1]["type"] == "image_url"


def test_the_stored_note_is_the_one_the_live_drop_leaves() -> None:
    """One sentence for one attachment, whichever side dropped the pixels."""
    part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}

    stored = strip_images([{"role": "user", "content": [part]}])

    assert stored[0]["content"][0]["text"] == attachments.image_note(part)


@pytest.mark.asyncio
async def test_a_message_is_read_back_by_its_id(tmp_path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    first = await _message(store, "first", at=now())
    await _message(store, "second", at=now())

    found = store.message(first)
    assert found is not None and found.message["content"] == "first"
    assert store.message(999) is None


@pytest.mark.asyncio
async def test_a_stored_message_id_past_sqlite_is_reported_missing_not_an_overflow(
    tmp_path,
) -> None:
    """`fetch_messages` binds an `IN` list; an id past SQLite's range is missing."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await store.save_messages(
        embedder=EMBEDDER, messages=[{"role": "user", "content": "hi"}]
    )
    huge = 2**70

    records, missing = store.fetch_messages([1, huge])

    assert [record.message_id for record in records] == [1]
    assert missing == [huge]
    with pytest.raises(MissingMessages) as refused:
        store.messages_by_ids([huge])
    assert refused.value.ids == [huge]


@pytest.mark.asyncio
async def test_a_message_id_no_row_can_have_is_absent_rather_than_an_overflow(
    tmp_path,
) -> None:
    """The store's contract is `None` for an id that does not resolve."""
    store = MessageStore(tmp_path / "jack.messages.db")
    await _message(store, "first", at=now())

    assert store.message(2**63) is None
    assert store.update_summary(2**63, summary="nowhere") is False


# --- the catalogue, and the argument it must be given -------------------------


def test_a_catalogue_nobody_told_the_config_keeps_its_rows(tmp_path) -> None:
    """The destructive default, which is what `known` is not allowed to be."""
    path = tmp_path / "tools.db"
    ToolStore(path, threshold=10, known={"arxiv"})
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO tool (name, category, source_id)"
            " VALUES ('arxiv__search', 'mcp', 'arxiv')"
        )

    ToolStore(path, threshold=10)

    with sqlite3.connect(path) as connection:
        names = [row[0] for row in connection.execute("SELECT name FROM tool")]
    assert names == ["arxiv__search"], "a store told nothing deleted its catalogue"


def test_a_catalogue_that_is_told_forgets_what_the_config_dropped(tmp_path) -> None:
    """A caller that read the config passes the set, and `reset` keeps its meaning."""
    path = tmp_path / "tools.db"
    ToolStore(path, threshold=10, known={"arxiv", "gone"})
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO tool (name, category, source_id) VALUES"
            " ('arxiv__search', 'mcp', 'arxiv'), ('gone__thing', 'mcp', 'gone')"
        )

    ToolStore(path, threshold=10, known={"arxiv"})

    with sqlite3.connect(path) as connection:
        names = [row[0] for row in connection.execute("SELECT name FROM tool")]
    assert names == ["arxiv__search"]


def test_a_store_closes_its_connection_when_the_call_ends(tmp_path, monkeypatch):
    """`with sqlite3.connect(...)` commits; it does not close."""
    closed: list[str] = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def executescript(self, script):
            return self

        def execute(self, *args, **kwargs):
            return self

        def __iter__(self):
            return iter(())

        def fetchone(self):
            return (0,)

        def close(self):
            closed.append("closed")

    monkeypatch.setattr("slife.libs.store.index.connect_to", lambda path: Connection())
    MessageStore(tmp_path / "messages.db")

    assert closed == ["closed"], "the connection outlived the call"


@pytest.mark.parametrize(
    "name", ["NUL", "nul", "CON", "aux", "COM1", "LPT9", "NUL.txt", "nul.tar.gz"]
)
def test_a_windows_device_name_is_not_an_agent_directory(name: str) -> None:
    """`agents/NUL` is not a directory, however Windows spells the device."""
    made = safe_agent_name(name)

    assert made != name
    assert made.split(".", 1)[0].casefold() not in WINDOWS_RESERVED_NAMES, made
    assert len(made) <= MAX_AGENT_NAME
    assert safe_agent_name(made) == made
    if "." in name:
        assert made.endswith(name[name.index(".") :]), "the extension is kept"


def test_a_device_name_does_not_collide_with_its_underscored_spelling() -> None:
    """`NUL` and a real agent called `_NUL` are two names; the digest keeps them apart."""
    assert safe_agent_name("NUL") != safe_agent_name("_NUL")
