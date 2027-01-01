"""slife-context over the wire.

Two halves, and they are tested together because they are one plugin: the
**message log** tools — `remember`, `message_list`, `message_read`,
`message_search`, `message_summarize` — and the **two decisions about it**,
`restore` and `rebuild` (plus the transient `trim`), which is what makes this
the thing that manages a conversation's context.

The tools are thin and that thinness is exactly what a payload mismatch hides
behind.  FastMCP validates the arguments it is handed, so the names the agent
server sends and the names the tools accept have to be checked against each
other rather than assumed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import slife.plugins.context.server as context_server
from slife.clients.model import StreamStallError
from slife.libs.agent.messages import StreamChatResult, ToolCall, Usage
from slife.libs.host.config import default_config, load_cached
from slife.libs.host.paths import agent_dir, register_home, subagent_path
from slife.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
)
from slife.libs.live_context.registry import kind_runtime
from slife.libs.plugin.audience import conversation_meta
from slife.libs.store.db import EMBED_TEXT_VERSION, MessageStore
from slife.libs.store.index import MAX_PAGE
from slife.plugins.context.server import (
    _ask_model,
    _ask_screen,
    _ask_selector,
    build_server,
)
from tests.fakes import StubEmbedder, config_file

pytestmark = pytest.mark.unit

#: The logger every assertion about a reason below reads.
CONTEXT_LOGGER = "slife.plugins.context.server"

#: The store embeds every message it writes, so driving it needs an embedder.
#: A stub rather than an endpoint: what these tests are about is the plugin's
#: own behaviour, and a real call would make them about somebody else's service
#: being up.
EMBEDDER = StubEmbedder()


class RerankingEmbedder(StubEmbedder):
    """The stub embedder with a cross-encoder that scores by one marker.

    The document a reranked message carries is its text (`_rerank_text`), so a
    message whose text says "high" scores 1.0 and every other candidate 0.1.
    `fail` is the optional stage failing, which must be the same answer as a
    provider that serves no reranker: keep the fused order.
    """

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.asked: list[tuple[str, list[str]]] = []

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[tuple[int, float]]:
        self.asked.append((query, list(documents)))
        if self.fail:
            raise RuntimeError("the reranker is down")
        scored = [
            (index, 1.0 if "high" in document else 0.1)
            for index, document in enumerate(documents)
        ]
        return sorted(scored, key=lambda pair: -pair[1])


class GradedReranker(StubEmbedder):
    """A cross-encoder with the two score bands the shipped floor separates.

    The live log's real messages scored 0.69–0.81 and the keyword incidentals
    0.0007–0.006; `0.8` and `0.05` are those bands, so the default
    `rerank_min_score` (0.3) keeps one and drops the other.
    """

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[tuple[str, list[str]]] = []

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[tuple[int, float]]:
        self.asked.append((query, list(documents)))
        scored = [
            (index, 0.8 if "real" in document else 0.05)
            for index, document in enumerate(documents)
        ]
        return sorted(scored, key=lambda pair: -pair[1])


SYSTEM = {"role": "system", "content": "You are jack."}


def _exchange(question: str, answer: str) -> list[dict]:
    return [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ]


def _input_pair(text: str, call_id: str = "_harness_check_new_input_a1") -> list[dict]:
    """The harness pair a user message enters the context as."""
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "_check_new_input", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": text},
    ]


def _answer_pair(
    text: str, call_id: str = "_harness_check_new_answer_b1"
) -> list[dict]:
    """The harness pair a run's final answer enters the context as."""
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "_check_new_answer", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": text},
    ]


def _saved(mid: Any, role: str, content: Any, **extra: Any) -> dict[str, Any]:
    """One wire message the caller holds for a saved row (addressed by `_mid`)."""
    return {"_mid": str(mid), "role": role, "content": content, **extra}


def _hold(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    """The fixed head, the saved rows in hand, and the running run's opening row."""
    return [
        SYSTEM,
        *rows,
        {"role": "user", "content": "now"},
    ]


def _policy_settings(config, **changes):
    """*config* with its `message_granularity` definition's parameters replaced.

    The parameters belong to the policy definition in `context.yaml`, not to
    `slife.yaml`; a test that varies one replaces the definition's settings.
    """
    current = config.context_config.messages_named("message_granularity")
    policy = replace(current, settings=replace(current.settings, **changes))
    surface = config.context_config.surfaces["messages.live_context"]
    return replace(
        config,
        context_config=replace(
            config.context_config,
            surfaces={
                **config.context_config.surfaces,
                "messages.live_context": replace(
                    surface,
                    policies={**surface.policies, "message_granularity": policy},
                ),
            },
        ),
    )


def _surface_settings(config, **changes):
    """*config* with the `messages.live_context` surface's shared settings replaced."""
    surface = config.context_config.surfaces["messages.live_context"]
    return replace(
        config,
        context_config=replace(
            config.context_config,
            surfaces={
                **config.context_config.surfaces,
                "messages.live_context": replace(
                    surface, settings=replace(surface.settings, **changes)
                ),
            },
        ),
    )


def _rows_of(document: str) -> list[dict[str, Any]]:
    """The JSON row lines a decision document carries."""
    return [
        json.loads(line) for line in document.splitlines() if line.startswith('{"id"')
    ]


def _shown_ids(document: str) -> list[str]:
    """The ids of the rows a decision document shows."""
    return [row["id"] for row in _rows_of(document)]


class Replies:
    """A decision model that answers with whatever it was told to.

    The seam is the *decision*, not the transport, so what a test varies is what
    the model said.  With no replies left it keeps every row shown — the
    no-change decision, so the tests not about deciding keep their subject.
    """

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.asked: list[list[dict[str, Any]]] = []

    async def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[Any],
        *,
        usage: str = "",
    ) -> str:
        self.asked.append(messages)
        if self.replies:
            return self.replies.pop(0)
        return json.dumps({"keep": _shown_ids(messages[-1]["content"])})


class Screen:
    """A recall screen that answers from a script.

    With no replies left it keeps every row shown — the pre-screen outcome — so
    the recall-funnel tests keep testing the funnel.  It records the complete
    context it was handed: the first-keep rows and the recalled rows, in
    priority order, plus the running run's rows.
    """

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[list[dict[str, Any]]] = []

    async def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
    ) -> str:
        self.calls.append(messages)
        if self.replies:
            return self.replies.pop(0)
        return json.dumps({"keep": _shown_ids(messages[-1]["content"])})


async def _seed(client: Client, agent: str, *exchanges: tuple[str, str]) -> list[int]:
    """Write those exchanges under `agent`, and answer with every row's id."""
    written: list[int] = []
    for question, answer in exchanges:
        stored = await client.call_tool(
            "remember", {"agent": agent, "messages": _exchange(question, answer)}
        )
        written.extend(stored.data["message_ids"])
    return written


def _kept(store: MessageStore) -> list[int]:
    """The saved message ids the store's live context holds, in order."""
    stored = store.context()
    if stored is None:
        return []
    return kind_runtime(MESSAGE_GRANULARITY).decode_state(stored).kept


def _set_context(store: MessageStore, kept: list[int]) -> None:
    """Write a message keep-list as the store's live context."""
    store.set_context({"kept": list(kept)})


async def _rebuild(client: Client, **overrides: Any):
    """Call `rebuild` over the default in-hand view unless overridden.

    The default is one stored exchange (rows 1 and 2, `one` / `1`) held in
    hand with the running run's opening row (`now`, `carried=1`), and the keep
    list `[1, 2]`.
    """
    body: dict[str, Any] = {
        "agent": "jack",
        "messages": _hold(_saved(1, "user", "one"), _saved(2, "assistant", "1")),
        "state": {"kept": [1, 2]},
        "carried": 1,
    }
    body.update(overrides)
    return await client.call_tool("rebuild", body)


# --- the message log -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_message_goes_in_and_comes_back() -> None:
    """The write and the read are one contract, so they are tested as one."""
    messages = [
        {"role": "user", "content": "what is 2+2?"},
        {"role": "assistant", "content": "It is 42."},
    ]

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        stored = await client.call_tool(
            "remember",
            {
                "agent": "jack",
                "messages": messages,
                "token_count": 245,
                "context_tokens": 135,
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 45,
                    "cache_read": 150,
                    "cache_creation": 20,
                },
                "who_helped": "jack",
                "what_model": "deepseek/deepseek-flash",
            },
        )
        read = await client.call_tool(
            "message_read", {"message_id": 2}, meta=conversation_meta("jack")
        )

    assert stored.data["message_ids"] == [1, 2]
    assert Path(stored.data["database"]) == agent_dir("jack") / "messages.db"
    record = read.data
    assert record["message_id"] == 2
    assert record["message"] == messages[1]
    assert record["kind"] == "assistant"
    assert record["what_model"] == "deepseek/deepseek-flash"
    # The read is the message itself; the bill and the context size are the
    # status bar's, and the stored row keeps both.
    assert "token_count" not in record
    assert "context_tokens" not in record
    assert "who_helped" not in record
    assert "usage" not in record, "a bill is the operator's, not the model's"
    assert "unreadable" not in record, "a damaged body is refused, not flagged"
    assert record["created_at"]
    # The bill's split is still the stored row's, for the status bar — the
    # model's read is the message itself, not what it cost.
    stored_row = MessageStore(agent_dir("jack") / "messages.db").message(2)
    assert stored_row is not None
    assert (
        stored_row.who_helped,
        stored_row.token_count,
        stored_row.context_tokens,
    ) == ("jack", 245, 135)
    assert stored_row.usage == Usage(
        prompt_tokens=200, completion_tokens=45, cache_read=150, cache_creation=20
    )


@pytest.mark.asyncio
async def test_a_run_is_stored_one_row_per_message() -> None:
    """A run is many rows: one per context message, with the bill on the last."""
    messages = [
        *_input_pair("what is the weather?"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "echo", "arguments": '{"text": "sunny"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "sunny"},
        *_answer_pair("It is sunny."),
    ]

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        stored = await client.call_tool(
            "remember",
            {
                "agent": "jack",
                "messages": messages,
                "channel": "tui",
                "summary": "the weather run",
                "tags": "weather",
                "token_count": 245,
                "context_tokens": 135,
                "who_helped": "jack",
                "what_model": "deepseek/deepseek-flash",
                "created_at": "2026-01-01T00:00:00",
                "completed_at": "2026-01-01T00:01:00",
            },
        )

    assert stored.data["message_ids"] == [1, 2, 3, 4, 5, 6]
    store = MessageStore(agent_dir("jack") / "messages.db")
    rows = [store.message(mid) for mid in stored.data["message_ids"]]
    assert all(row is not None for row in rows)
    assert [row.kind for row in rows if row is not None] == [
        "tool_call",
        "input",
        "tool_call",
        "result",
        "tool_call",
        "answer",
    ]
    by_id = {row.message_id: row for row in rows if row is not None}
    # The input row carries the run's start time and where it came from.
    assert by_id[2].channel == "tui"
    assert by_id[2].created_at == "2026-01-01T00:00:00"
    assert all(by_id[mid].channel == "" for mid in (1, 3, 4, 5, 6))
    assert by_id[3].created_at == "2026-01-01T00:01:00"
    # The annotation lands on the answer row and nowhere else.
    assert (by_id[6].summary, by_id[6].tags) == ("the weather run", "weather")
    assert all(
        by_id[mid].summary == "" and by_id[mid].tags == "" for mid in (1, 2, 3, 4, 5)
    )
    # The bill rides the last row alone.
    assert (
        by_id[6].who_helped,
        by_id[6].what_model,
        by_id[6].token_count,
        by_id[6].context_tokens,
    ) == ("jack", "deepseek/deepseek-flash", 245, 135)
    assert all(
        by_id[mid].token_count == 0 and by_id[mid].context_tokens == 0
        for mid in (1, 2, 3, 4, 5)
    )


@pytest.mark.asyncio
async def test_a_saved_run_joins_the_live_context() -> None:
    """The append is the store's, inside the run's own transaction.

    Which is what makes the list trustworthy: messages that are stored but not
    in the list are messages the next restore silently drops, and the window in
    which that is true is exactly the window between two transactions.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        first = await client.call_tool(
            "remember", {"agent": "jack", "messages": _exchange("q0", "a0")}
        )
        await client.call_tool(
            "remember", {"agent": "jack", "messages": _exchange("q1", "a1")}
        )

    assert first.data["message_ids"] == [1, 2]
    store = MessageStore(agent_dir("jack") / "messages.db")
    assert _kept(store) == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_an_agent_name_that_cannot_be_a_file_is_refused() -> None:
    """The one refusal the agent server tells apart from a dead transport.

    `server.py` reads a `ToolError` as "this one request, from this one caller"
    and keeps talking to the store; anything else it reads as the transport being
    gone.  That distinction only holds if a bad name really does come back as a
    `ToolError` rather than as a dropped connection.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError):
            await client.call_tool("remember", {"agent": "..", "messages": []})


@pytest.mark.asyncio
async def test_the_model_tools_name_no_agent() -> None:
    """The schema is the boundary, not the system prompt.

    An `agent` argument would make "read my history" into "read anybody's", with
    nothing between the model and somebody else's messages but a sentence it was
    told to obey.  The identity reaches the server on the call instead
    (`slife.libs.plugin.audience`), so there is no argument to get wrong — and
    this is the check that none comes back.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    for name in ("message_list", "message_search", "message_summarize", "message_read"):
        assert "agent" not in tools[name].input_schema["properties"]
        assert "subagent" not in tools[name].input_schema["properties"]
    # And the ones the agent side calls still take it: `remember`, `restore`,
    # `rebuild`, `trim` and `forget` are called by code that knows whose
    # conversation it is running.
    for name in ("remember", "restore", "rebuild", "trim", "forget"):
        assert "agent" in tools[name].input_schema["properties"]


@pytest.mark.asyncio
async def test_none_of_the_harness_tools_is_the_models() -> None:
    """The audience mark, and which side of it each tool is on.

    A model may read its own history; the context plugin's own store endpoints
    are the harness's, not the model's, and the decision tools live on the agent
    server (`_context_select` / `_context_trim`), not here.  That is a claim
    about the marks rather than about the code, so it is asserted here — and the
    removed helper endpoints are asserted gone.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        listed = {tool.name: tool for tool in await client.list_tools()}

    for name in ("message_list", "message_search", "message_summarize", "message_read"):
        assert listed[name].meta.get("slife/audience") == "assistant"
    for name in ("remember", "restore", "rebuild", "trim", "forget"):
        assert "slife/audience" not in (listed[name].meta or {})
    for removed in (
        "__context_rebuild_helper",
        "__context_compact_helper",
        "__context_select_helper",
        "__context_trim_helper",
    ):
        assert removed not in listed


@pytest.mark.asyncio
async def test_a_model_reads_the_history_it_is_calling_from() -> None:
    """Two conversations, one server, and neither sees the other's messages."""

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        for agent, question in (
            ("jack", "jack's question"),
            ("jill", "jill's question"),
        ):
            await client.call_tool(
                "remember", {"agent": agent, "messages": _exchange(question, "…")}
            )
        # A third id, on the same server: `subagent` is part of the identity
        # rather than a label on it, and it names a file of its own.
        await client.call_tool(
            "remember",
            {
                "agent": "jill",
                "subagent": "worker",
                "messages": _exchange("the worker's question", "…"),
            },
        )

        jack = await client.call_tool(
            "message_list", {}, meta=conversation_meta("jack")
        )
        jill = await client.call_tool(
            "message_list", {}, meta=conversation_meta("jill")
        )
        # Message 1 exists in all three files, and is a different message in each.
        read = await client.call_tool(
            "message_read", {"message_id": 1}, meta=conversation_meta("jack")
        )
        scoped = await client.call_tool(
            "message_read", {"message_id": 1}, meta=conversation_meta("jill", "worker")
        )

    jack_previews = [entry["preview"] for entry in jack.data["entries"]]
    jill_previews = [entry["preview"] for entry in jill.data["entries"]]
    assert "jack's question" in jack_previews
    assert "jill's question" not in jack_previews
    assert "jill's question" in jill_previews
    assert read.data["message"]["content"] == "jack's question"
    assert scoped.data["message"]["content"] == "the worker's question"


@pytest.mark.asyncio
async def test_a_call_that_says_nobody_is_refused() -> None:
    """Better told than quietly served: the hub forwards an identity it was
    given, so a call arriving without one did not come through the hub.

    **And the sentence is the house one**, with this plugin's own tail — a call
    that named nobody, on a process that serves every agent, is the situation
    `slife.libs.plugin.audience.UNADDRESSED` is one sentence with two holes for.
    What is this server's is the *why*: the road that always carries an identity
    is the hub, so a reader who is told that knows where to look.
    """
    from slife.libs.plugin.audience import UNADDRESSED

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError) as caught:
            await client.call_tool("message_list", {})

    said = str(caught.value)
    assert UNADDRESSED.split("{")[0] in said, said
    assert "the toolhub" in said, said


@pytest.mark.asyncio
async def test_browsing_pages_and_reports_a_total() -> None:
    """What the model gets back for a page: one line per message and the count.

    Every exchange is two rows (`user`, then `assistant`), newest first.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"), ("q1", "a1"), ("q2", "a2"))
        page = await client.call_tool(
            "message_list", {"limit": 2, "offset": 1}, meta=conversation_meta("jack")
        )

    assert page.data["total"] == 6
    assert (page.data["limit"], page.data["offset"]) == (2, 1)
    entries = page.data["entries"]
    assert [e["preview"] for e in entries] == ["q2", "a1"]
    assert [e["role"] for e in entries] == ["user", "assistant"]
    assert [e["kind"] for e in entries] == ["input", "assistant"]
    assert set(entries[0]) == {
        "message_id",
        "created_at",
        "role",
        "kind",
        "channel",
        "preview",
        "unreadable",
    }


@pytest.mark.asyncio
async def test_the_page_reports_the_limit_that_built_it() -> None:
    """`limit` in the answer is the capped one, not the one asked for.

    The docstring tells a model to page with `offset + len(entries) < total`,
    and that arithmetic only holds against the size the page was actually built
    with: answering a request for 1000 with `limit: 1000` and two hundred rows
    makes the next request skip the eight hundred in between.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"))
        page = await client.call_tool(
            "message_list", {"limit": 1000}, meta=conversation_meta("jack")
        )

    assert page.data["total"] == 2
    assert page.data["limit"] == MAX_PAGE
    assert len(page.data["entries"]) == 2


@pytest.mark.asyncio
async def test_an_offset_past_every_row_is_the_empty_page() -> None:
    """A page start beyond SQLite's integer range is still "past the end".

    `page_window` clamps it to the largest bindable value — binding the
    original would raise `OverflowError` rather than answer — and the response
    carries the offset it applied, so the caller's `offset + len < total`
    arithmetic still says there is nothing more.  Every listing shares that
    helper, so this is the rule rather than this tool's.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"))
        page = await client.call_tool(
            "message_list", {"offset": 2**63}, meta=conversation_meta("jack")
        )

    assert page.data["entries"] == []
    assert page.data["total"] == 2
    assert page.data["offset"] == 2**63 - 1


@pytest.mark.asyncio
async def test_a_bound_the_grammar_does_not_know_is_a_refusal() -> None:
    """A `ToolError` the model reads and corrects, not an empty page.

    **The tool's own sentence**, not `Error calling tool 'message_list': …` — a
    refusal is a refusal, not an escaping `InvalidTimeBound` with a traceback.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        for tool, arguments in (
            ("message_list", {"since": "whenever"}),
            ("message_search", {"keywords": ["trump"], "since": "whenever"}),
        ):
            with pytest.raises(ToolError) as caught:
                await client.call_tool(tool, arguments, meta=conversation_meta("jack"))
            said = str(caught.value)
            assert said.startswith("invalid since bound"), said
            assert "Error calling tool" not in said


@pytest.mark.asyncio
async def test_reading_a_message_that_is_not_there_says_which_one() -> None:
    """A miss is the tool's `ToolError`, not a `ValueError` with the same words."""

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError) as caught:
            await client.call_tool(
                "message_read", {"message_id": 7}, meta=conversation_meta("jack")
            )

    assert str(caught.value) == "no message 7 in jack"


@pytest.mark.asyncio
async def test_a_message_id_no_row_can_have_is_a_refusal_not_an_internal_error() -> (
    None
):
    """SQLite binds a signed 64-bit integer, and a bigger one raises at the bind.

    A model can write more digits than that; the tools' contract is the
    sentence naming the id it could not find, which is what a model that
    invented one needs — not `OverflowError` out of the query.
    """
    huge = 2**63

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"))
        with pytest.raises(ToolError, match=f"no message {huge}"):
            await client.call_tool(
                "message_read", {"message_id": huge}, meta=conversation_meta("jack")
            )
        with pytest.raises(ToolError, match=f"no message {huge}"):
            await client.call_tool(
                "message_summarize",
                {"message_id": huge, "summary": "nowhere"},
                meta=conversation_meta("jack"),
            )


# --- message_search -------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_answers_with_the_browse_line_and_a_score() -> None:
    """One hit is `message_list`'s line plus the meaning score, and nothing else.

    The line is the contract: a model that has read `message_list` already knows
    what it is looking at, and `message_read` takes the `message_id` either tool
    gave.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(
            client,
            "jack",
            ("the trump rally", "a0"),
            ("unrelated chatter", "a1"),
        )
        found = await client.call_tool(
            "message_search", {"keywords": ["trump"]}, meta=conversation_meta("jack")
        )

    results = found.data["results"]
    assert results[0]["preview"] == "the trump rally"
    assert results[0]["kind"] == "input"
    assert results[0]["similarity"] > 0
    assert set(results[0]) == {
        "message_id",
        "created_at",
        "role",
        "kind",
        "channel",
        "preview",
        "unreadable",
        "similarity",
    }
    # The envelope is the one all three searches give.
    assert set(found.data) == {"results", "best", "confidence", "browsed", "limit"}
    assert found.data["best"] == results[0]["similarity"]
    assert found.data["confidence"] == "sure"
    assert found.data["browsed"] is False
    assert found.data["limit"] == 10


@pytest.mark.asyncio
async def test_an_exact_word_match_is_evidence_even_when_meaning_also_scored_it() -> (
    None
):
    """**`worded` must be read from the keyword leg, not off a missing
    similarity.**  A message found by both legs carries its meaning score, so a
    page whose every hit really does contain the caller's words has no `None`
    similarity — reading confidence off similarity would report
    `confidence: none` for an exact match whose cosine happened to sit under
    the weak floor.  The keyword leg itself is asked over the page's own ids,
    which is the only answer that is about the words.

    The message is built to have both: it carries `trump` (so the keyword leg
    finds it) and repeats another vocabulary word, which pulls its cosine under
    the floor while leaving the word match exact.
    """
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("trump 计算 计算 计算 计算", "a0"))
        found = await client.call_tool(
            "message_search", {"keywords": ["trump"]}, meta=conversation_meta("jack")
        )

    hit = found.data["results"][0]
    assert hit["preview"] == "trump 计算 计算 计算 计算"
    assert hit["similarity"] is not None, (
        "the premise: meaning scored this hit, so its similarity is not the "
        "word-evidence signal"
    )
    assert found.data["best"] < 0.48, (
        "the premise: the cosine is under the weak floor, so only the word "
        "evidence can make this page weak rather than none"
    )
    assert found.data["confidence"] == "weak"


@pytest.mark.asyncio
async def test_a_page_the_words_do_not_reach_is_not_worded() -> None:
    """**The words are evidence only when the keyword leg finds them.**

    `worded` is asked of the leg over the page's own ids.  An `async def` left
    on the blocking side of the thread hop would answer with an un-awaited
    coroutine — truthy whatever it found — so every search that passed words
    would report evidence, and a meaning-only page under the weak floor would
    read `weak` where the honest tier is `none`.  The message below shares no
    word with the query and is orthogonal to it, so the meaning leg still brings
    it with a cosine of zero.
    """
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("计算 计算", "a0"))
        found = await client.call_tool(
            "message_search", {"keywords": ["trump"]}, meta=conversation_meta("jack")
        )

    assert {hit["similarity"] for hit in found.data["results"]} == {0.0}, (
        "the premise: every hit was measured, and measured below both floors"
    )
    assert found.data["best"] == 0.0
    assert found.data["confidence"] == "none"


@pytest.mark.asyncio
async def test_search_reads_only_the_callers_conversation() -> None:
    """The same boundary `message_list` has: no argument names whose memory."""

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("jack's trump note", "a"))
        await _seed(client, "jill", ("jill's trump note", "a"))
        found = await client.call_tool(
            "message_search", {"keywords": ["trump"]}, meta=conversation_meta("jack")
        )

    previews = [entry["preview"] for entry in found.data["results"]]
    assert previews[0] == "jack's trump note"
    assert "jill's trump note" not in previews


@pytest.mark.asyncio
async def test_search_reads_the_callers_keyword_weight() -> None:
    """The search fuses on the surface's shared `keyword_weight`, as recall does.

    A weight of zero removes the keyword leg: the keyword hit is the message
    that carries `alpha beta 工具`, and the meaning leg ranks the assistant row
    that says only `2` first.  With the caller's zero the keyword hit falls to
    the end of the page; with the default weight it leads the fusion.
    """
    mine, callers = default_config(), default_config()
    callers = _surface_settings(callers, keyword_weight=0.0)
    server = build_server(mine, embedder=EMBEDDER, source=lambda: callers)

    async with Client(server) as client:
        await _seed(client, "jack", ("gamma", "1"), ("alpha beta 工具", "2"))
        answer = await client.call_tool(
            "message_search",
            {"keywords": ["alpha", "beta"], "limit": 10},
            meta=conversation_meta("jack"),
        )

    ids = [entry["message_id"] for entry in answer.data["results"]]
    assert ids[0] == 1, "without the keyword leg the meaning order leads"
    assert ids[-1] == 3, "the keyword hit is no longer lifted by its words"
    # The premise: with the default weight the keyword hit leads the fusion.
    store = MessageStore(agent_dir("jack") / "messages.db")
    ranked = await store.recall(query="alpha beta", embedder=EMBEDDER, limit=10)
    assert ranked[0][0] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword", ["", "***", "   "])
async def test_a_search_with_nothing_to_look_for_points_at_the_browse(
    keyword: str,
) -> None:
    """An empty search is not a browse; `message_list` is."""

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError, match="message_list"):
            await client.call_tool(
                "message_search",
                {"keywords": [keyword]},
                meta=conversation_meta("jack"),
            )


@pytest.mark.asyncio
async def test_search_takes_sentences_as_well_as_words() -> None:
    """**The same two spellings the rebuild's recall has.**

    A sentence is what the meaning leg wants; the words are what the keyword
    leg wants.  A model that has only a sentence should not have to reduce it to
    a keyword phrase that the AND will then refuse.
    """
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("工具 工具", "1"), ("trump", "2"))
        answer = await client.call_tool(
            "message_search", {"sentences": ["工具"]}, meta=conversation_meta("jack")
        )

    assert answer.data["results"][0]["message_id"] == 1


@pytest.mark.asyncio
async def test_a_search_can_leave_the_context_out() -> None:
    """**The live list is a choice, not the tool's rule.**

    The default is the whole log: a message the conversation is already running
    on is still one the model may want to read or name.  `exclude_context` drops
    just those — the rebuild's rule, asked for deliberately.
    """
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        ids = await _seed(client, "jack", ("trump one", "1"), ("trump two", "2"))
        _set_context(MessageStore(agent_dir("jack") / "messages.db"), [ids[0]])
        whole = await client.call_tool(
            "message_search", {"sentences": ["trump"]}, meta=conversation_meta("jack")
        )
        outside = await client.call_tool(
            "message_search",
            {"sentences": ["trump"], "exclude_context": True},
            meta=conversation_meta("jack"),
        )

    assert {entry["message_id"] for entry in whole.data["results"]} == set(ids)
    assert {entry["message_id"] for entry in outside.data["results"]} == set(ids[1:])
    assert ids[0] not in [entry["message_id"] for entry in outside.data["results"]], (
        "the kept message is left out"
    )


@pytest.mark.asyncio
async def test_a_search_excluding_an_out_of_range_context_id_answers() -> None:
    """An out-of-range id in a stored keep-list excludes nothing and must not
    reach a SQL bind.

    A `message_granularity` keep-list names row ids directly; an id past
    SQLite's signed 64-bit range names no row, so the search's
    `exclude_context` must not pour it into a `NOT IN` placeholder and raise
    `OverflowError`.
    """
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        ids = await _seed(client, "jack", ("trump one", "1"))
        _set_context(MessageStore(agent_dir("jack") / "messages.db"), [2**63])
        found = await client.call_tool(
            "message_search",
            {"keywords": ["trump"], "exclude_context": True},
            meta=conversation_meta("jack"),
        )

    assert {entry["message_id"] for entry in found.data["results"]} == set(ids)


@pytest.mark.asyncio
async def test_search_honours_the_same_time_window_as_the_browse() -> None:
    """`since`/`until` reach the ranking, not only the listing."""

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await client.call_tool(
            "remember",
            {
                "agent": "jack",
                "messages": _exchange("old trump note", "a"),
                "created_at": "2020-01-01T00:00:00",
            },
        )
        await _seed(client, "jack", ("new trump note", "a"))
        found = await client.call_tool(
            "message_search",
            {"keywords": ["trump"], "since": "2025-01-01"},
            meta=conversation_meta("jack"),
        )

    previews = [entry["preview"] for entry in found.data["results"]]
    assert previews[0] == "new trump note"
    assert "old trump note" not in previews


@pytest.mark.asyncio
async def test_search_finds_the_topic_a_person_names_in_chinese() -> None:
    """“昨天讨论的首经贸发展问题，我们再继续” has to reach that message.

    The keyword leg splits CJK into characters (`textindex.normalize`) and the
    meaning leg embeds the same text, so a Chinese topic is one query rather
    than a translation step. `since` is the bound the sentence itself names.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(
            client,
            "jack",
            ("昨天讨论的首经贸发展问题", "我们决定先看数据。"),
            ("无关的闲聊", "好的。"),
        )
        found = await client.call_tool(
            "message_search",
            {"keywords": ["首经贸发展"], "since": "yesterday"},
            meta=conversation_meta("jack"),
        )

    assert found.data["results"][0]["preview"] == "昨天讨论的首经贸发展问题"


@pytest.mark.asyncio
async def test_a_damaged_hit_is_flagged_and_the_page_still_answers() -> None:
    """A search page is a read, not a conversation: one damaged hit is reported.

    `message_search` fetched its hits through the context's strict reader, so a
    single row whose body would not parse failed the whole page while
    `message_list` showed that row as `unreadable: true`.  The hit travels as
    its listing line — empty preview and the flag — and the rest of the page
    still answers.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        ids = await _seed(client, "jack", ("trump question", "trump answer"))
        path = agent_dir("jack") / "messages.db"
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE message SET message = ? WHERE rowid = ?",
                ('"not messages"', ids[0]),
            )
        found = await client.call_tool(
            "message_search", {"keywords": ["trump"]}, meta=conversation_meta("jack")
        )

    entries = {entry["message_id"]: entry for entry in found.data["results"]}
    assert set(entries) == set(ids)
    assert entries[ids[0]]["unreadable"] is True
    assert entries[ids[0]]["preview"] == ""
    assert entries[ids[1]]["unreadable"] is False
    assert entries[ids[1]]["preview"] == "trump answer"


# --- message_summarize ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_summary_makes_an_old_message_findable_by_its_words() -> None:
    """`message_summarize` rewrites the keyword index, not just the row."""

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"))
        wrote = await client.call_tool(
            "message_summarize",
            {"message_id": 1, "summary": "the quarterly forecast", "tags": "planning"},
            meta=conversation_meta("jack"),
        )
        read = await client.call_tool(
            "message_read", {"message_id": 1}, meta=conversation_meta("jack")
        )
        found = await client.call_tool(
            "message_search",
            {"keywords": ["quarterly"]},
            meta=conversation_meta("jack"),
        )

    assert wrote.data == {"status": "updated", "message_id": 1}
    assert (read.data["summary"], read.data["tags"]) == (
        "the quarterly forecast",
        "planning",
    )
    assert found.data["results"][0]["message_id"] == 1


@pytest.mark.asyncio
async def test_an_annotation_keeps_the_half_it_did_not_name() -> None:
    """`None` is "not named"; `""` is "clear this field".

    The tool coerced an omitted argument to `""`, and the store reads `""` as
    an explicit clear — so a tags-only call erased the summary (and vice
    versa), and the word the summary was findable by went out of the keyword
    index with it.
    """
    meta = conversation_meta("jack")
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"))
        await client.call_tool(
            "message_summarize",
            {"message_id": 1, "summary": "the quarterly forecast", "tags": "planning"},
            meta=meta,
        )
        await client.call_tool(
            "message_summarize", {"message_id": 1, "tags": "budget"}, meta=meta
        )
        tags_only = await client.call_tool("message_read", {"message_id": 1}, meta=meta)
        await client.call_tool(
            "message_summarize",
            {"message_id": 1, "summary": "the annual plan"},
            meta=meta,
        )
        summary_only = await client.call_tool(
            "message_read", {"message_id": 1}, meta=meta
        )

    assert (tags_only.data["summary"], tags_only.data["tags"]) == (
        "the quarterly forecast",
        "budget",
    )
    assert (summary_only.data["summary"], summary_only.data["tags"]) == (
        "the annual plan",
        "budget",
    )


@pytest.mark.asyncio
async def test_an_empty_field_clears_without_naming_the_other() -> None:
    """`""` clears the field it names and keeps the one it does not.

    The guard refused any call whose values were falsy, so an explicit clear
    (`{"summary": ""}`) was refused unless the other field was non-empty too.
    """

    meta = conversation_meta("jack")
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"))
        await client.call_tool(
            "message_summarize",
            {"message_id": 1, "summary": "the quarterly forecast", "tags": "planning"},
            meta=meta,
        )
        cleared = await client.call_tool(
            "message_summarize", {"message_id": 1, "summary": ""}, meta=meta
        )
        read = await client.call_tool("message_read", {"message_id": 1}, meta=meta)
        await client.call_tool(
            "message_summarize", {"message_id": 1, "tags": ""}, meta=meta
        )
        both = await client.call_tool("message_read", {"message_id": 1}, meta=meta)

    assert cleared.data == {"status": "updated", "message_id": 1}
    assert (read.data["summary"], read.data["tags"]) == ("", "planning")
    assert (both.data["summary"], both.data["tags"]) == ("", "")


@pytest.mark.asyncio
async def test_the_current_runs_annotation_is_captured_not_written() -> None:
    """No id means the run being executed; it has no row yet to write."""

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        wrote = await client.call_tool(
            "message_summarize",
            {"summary": "the current run", "tags": "now"},
            meta=conversation_meta("jack"),
        )
        # Nothing was stored, so the id cannot resolve.
        with pytest.raises(ToolError, match="no message 1"):
            await client.call_tool(
                "message_read", {"message_id": 1}, meta=conversation_meta("jack")
            )

    assert wrote.data["status"] == "captured"
    assert wrote.data["message_id"] is None


@pytest.mark.asyncio
async def test_a_captured_annotation_lands_on_the_runs_answer_row() -> None:
    """The run is saved with the annotation the agent captured in flight.

    An explicit `message_id` updates an earlier row; the captured annotation is
    handed to `remember` with the run and lands on its answer row.
    """
    messages = [*_input_pair("what is the weather?"), *_answer_pair("It is sunny.")]

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        stored = await client.call_tool(
            "remember",
            {
                "agent": "jack",
                "messages": messages,
                "summary": "the weather answer",
                "tags": "weather,sun",
            },
        )
        rows = [
            (
                await client.call_tool(
                    "message_read",
                    {"message_id": mid},
                    meta=conversation_meta("jack"),
                )
            ).data
            for mid in stored.data["message_ids"]
        ]

    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "answer",
    ]
    assert (rows[-1]["summary"], rows[-1]["tags"]) == (
        "the weather answer",
        "weather,sun",
    )
    assert all(row["summary"] == "" and row["tags"] == "" for row in rows[:-1])


@pytest.mark.asyncio
async def test_a_summary_with_nothing_to_write_is_refused() -> None:
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("q0", "a0"))
        with pytest.raises(ToolError, match="summary and/or tags"):
            await client.call_tool(
                "message_summarize", {"message_id": 1}, meta=conversation_meta("jack")
            )


@pytest.mark.asyncio
async def test_summarizing_a_message_that_is_not_there_says_which_one() -> None:
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError, match="no message 7"):
            await client.call_tool(
                "message_summarize",
                {"message_id": 7, "summary": "nowhere"},
                meta=conversation_meta("jack"),
            )


# --- restore: the exit-time context, replayed ---------------------------------


@pytest.mark.asyncio
async def test_a_new_conversation_restores_its_own_head() -> None:
    """Nothing recorded yet: the caller gets back exactly what it sent.

    The honest answer for a key that is genuinely new, and the one that keeps
    `restore` from needing a branch at every call site in the agent server.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        answer = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )

    assert answer.data == {
        "messages": [SYSTEM],
        "state": {"kept": []},
        "rows": [],
        "missing": [],
        "unreadable": [],
    }


@pytest.mark.asyncio
async def test_a_read_of_a_conversation_that_was_never_written_creates_nothing() -> (
    None
):
    """**A removed subagent is a name with no record, and a read must not revive it.**

    `agent_dir` makes a conversation's directory, and `MessageStore` makes its file,
    so a read against a stale name must not create either: a directory with no
    `subagent.yaml` behind would then make `subagent_create` and `subagent_remove`
    both refuse until somebody cleans the filesystem by hand.  A conversation
    that has genuinely never run is the same absent file, and the empty answer is
    the honest one for both.
    """
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        restored = await client.call_tool(
            "restore",
            {"agent": "jack", "subagent": "ghost", "messages": [SYSTEM]},
        )
        listed = await client.call_tool(
            "message_list", {}, meta=conversation_meta("jack", "ghost")
        )
        found = await client.call_tool(
            "message_search",
            {"keywords": ["ghost"]},
            meta=conversation_meta("jack", "ghost"),
        )
        with pytest.raises(ToolError, match="no message 1"):
            await client.call_tool(
                "message_read",
                {"message_id": 1},
                meta=conversation_meta("jack", "ghost"),
            )

    assert restored.data == {
        "messages": [SYSTEM],
        "state": {"kept": []},
        "rows": [],
        "missing": [],
        "unreadable": [],
    }
    assert listed.data["entries"] == []
    assert found.data["results"] == []
    assert not subagent_path("jack", "ghost").exists(), "the read made its directory"


# --- forget: clearing the live context, keeping the log -----------------------


@pytest.mark.asyncio
async def test_forget_clears_the_context_and_keeps_every_message() -> None:
    """A reset must not restore the conversation it just forgot.

    Dropping the in-memory loop is not enough: the next message under that key
    restores — so the stored live state is replaced with the selected kind's
    fresh state, and the log is left alone.
    """
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("one", "1"))
        forgotten = await client.call_tool("forget", {"agent": "jack"})
        restored = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )
        still_readable = await client.call_tool(
            "message_read", {"message_id": 1}, meta=conversation_meta("jack")
        )
        listed = await client.call_tool(
            "message_list", {}, meta=conversation_meta("jack")
        )

    assert forgotten.data == {"forgotten": True}
    assert restored.data == {
        "messages": [SYSTEM],
        "state": {"kept": []},
        "rows": [],
        "missing": [],
        "unreadable": [],
    }
    assert still_readable.data["message"]["content"] == "one"
    assert listed.data["total"] == 2, "the log keeps every message"
    assert _kept(MessageStore(agent_dir("jack") / "messages.db")) == []


@pytest.mark.asyncio
async def test_forgetting_a_conversation_that_never_ran_creates_nothing() -> None:
    """A reset of a name that never ran has nothing to clear, and makes nothing."""
    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        answer = await client.call_tool(
            "forget", {"agent": "jack", "subagent": "ghost"}
        )

    assert answer.data == {"forgotten": False}
    assert not subagent_path("jack", "ghost").exists()


@pytest.mark.asyncio
async def test_a_restore_replays_the_keep_list_in_its_order() -> None:
    """The context at exit, in the list's order, one stored row per message.

    Each restored message carries its saved row id as `_mid` — the id a
    keep-list will be written with — and no footnote rides the text.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        ids = await _seed(client, "jack", ("first", "one"), ("second", "two"))
        answer = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )

    data = answer.data
    messages = data["messages"]
    assert data["state"] == {"kept": ids}
    assert [row["message_id"] for row in data["rows"]] == ids
    assert messages[0] == SYSTEM
    assert [m.get("_mid") for m in messages] == [None, *[str(mid) for mid in ids]]
    assert [m["content"] for m in messages[1:]] == ["first", "one", "second", "two"]


@pytest.mark.asyncio
async def test_a_restore_keeps_the_lists_order_and_not_the_rowids() -> None:
    """A selection need not be contiguous, so the list *is* the ordering.

    Written by hand rather than by a rebuild, because this is about what a read
    does with a list it did not produce: replaying it as it stands is the whole
    contract, and a read that re-sorted would silently undo every recall.
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        ids = await _seed(client, "jack", ("first", "1"), ("second", "2"))
        _set_context(
            MessageStore(agent_dir("jack") / "messages.db"), list(reversed(ids))
        )
        answer = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )

    messages = answer.data["messages"]
    assert answer.data["state"] == {"kept": list(reversed(ids))}
    assert [m.get("_mid") for m in messages[1:]] == [str(mid) for mid in reversed(ids)]
    assert [m["content"] for m in messages[1:]] == ["2", "second", "1", "first"]


@pytest.mark.asyncio
async def test_a_restore_reports_a_message_that_is_no_longer_stored() -> None:
    """**The missing row is reported, not dropped.**

    A list naming a row that is gone is a file that was rebuilt or pruned
    underneath.  The window's transcript reader can draw the rows it has and
    name the damage; the live-context caller refuses the restore, so a shorter
    conversation never becomes a decision (`RunRuntime.restore`).
    """

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("kept", "yes"))
        _set_context(MessageStore(agent_dir("jack") / "messages.db"), [1, 404])
        answer = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )

    assert [row["message_id"] for row in answer.data["rows"]] == [1]
    assert answer.data["missing"] == [404]
    assert answer.data["unreadable"] == []
    assert [m.get("_mid") for m in answer.data["messages"]] == [None, "1"]
    assert answer.data["state"] == {"kept": [1, 404]}


@pytest.mark.asyncio
async def test_a_damaged_body_is_reported_and_never_read_as_empty() -> None:
    """**A row whose body will not parse is damage, not an empty message.**

    `restore` reports it so the window can draw the damage and the live context
    can refuse it; `message_read` refuses the row by name; a rebuild that selected
    it fails before writing a context assembled from the empty value.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["1"], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("the question", "the answer"))
        path = agent_dir("jack") / "messages.db"
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE message SET message = ? WHERE rowid = 1", ('"not messages"',)
            )
        restored = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )
        listed = await client.call_tool(
            "message_list", {}, meta=conversation_meta("jack")
        )
        with pytest.raises(ToolError, match="cannot be read"):
            await client.call_tool(
                "message_read", {"message_id": 1}, meta=conversation_meta("jack")
            )
        with pytest.raises(ToolError, match="cannot be read"):
            await _rebuild(
                client,
                state={"kept": [1, 2]},
                messages=_hold(
                    _saved(1, "user", "the question"),
                    _saved(2, "assistant", "the answer"),
                ),
            )

    assert restored.data["unreadable"] == [1]
    assert restored.data["missing"] == []
    assert [row["message_id"] for row in restored.data["rows"]] == [2]
    assert [m.get("_mid") for m in restored.data["messages"]] == [
        None,
        "2",
    ], "the damaged row is not a context"
    entries = listed.data["entries"]
    assert entries[0]["message_id"] == 2
    assert entries[0]["unreadable"] is False
    assert entries[1]["message_id"] == 1
    assert entries[1]["unreadable"] is True and entries[1]["preview"] == ""
    assert _kept(MessageStore(path)) == [1, 2], "a failed rebuild writes nothing"


# --- rebuild: keep -> recall -> screen -> closure -> budget --------------------


@pytest.mark.asyncio
async def test_the_rebuild_uses_the_callers_homes_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shared context daemon serves every home, and models are per home.

    The decision model's model reference comes from the caller's conversation,
    so the daemon must resolve it against the caller's home config: resolving it
    against the config it started with would raise a `ConfigError` in a second
    home, swallowed as "keep the context", so recall would never run there.
    """
    seen: list[Any] = []

    async def capture(config, *args, **kwargs) -> str:
        seen.append(config)
        return '{"keep": ["1"], "recall": {}}'

    monkeypatch.setattr(context_server, "_ask_model", capture)
    mine, callers = default_config(), default_config()
    server = build_server(mine, embedder=EMBEDDER, source=lambda: callers)

    async with Client(server) as client:
        await _seed(client, "jack", ("one", "1"))
        await _rebuild(client)

    assert seen, "the rebuild asked the model"
    assert seen[0] is callers, "and asked with the caller's config"
    assert seen[0] is not mine


@pytest.mark.asyncio
async def test_the_recall_policy_comes_from_the_callers_home() -> None:
    """The floors are the caller's `context.yaml`, not the daemon's.

    The same shared process serves every home, and the numbers are sized
    against the window and the model the caller's own config names — so they
    have to be read from the caller's file too.  A daemon started on one home's
    `rerank_min_score` must not apply it to another home's recall.

    The reranker scores both `trump` messages 0.1; the caller's floor of 0.0
    keeps both and the daemon's 0.9 would keep none.
    """
    mine, callers = default_config(), default_config()
    mine = _policy_settings(mine, rerank_min_score=0.9)
    callers = _policy_settings(callers, rerank_min_score=0.0)
    server = build_server(
        mine,
        embedder=RerankingEmbedder(),
        source=lambda: callers,
        ask=Replies('{"keep": [], "recall": {"sentences": ["trump"]}}'),
        screen=Screen(),
    )

    async with Client(server) as client:
        ids = await _seed(client, "jack", ("trump one", "1"), ("trump two", "2"))
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [SYSTEM],
                "state": {"kept": []},
            },
        )

    assert answer.data["recalled_messages"] == 2, "the caller's floor kept both"
    assert answer.data["state"] == {"kept": [ids[0], ids[2]]}


@pytest.mark.asyncio
async def test_a_rebuild_refuses_a_state_that_is_not_the_message_keep_list() -> None:
    """A stored or handed-in state that is not `{"kept": [...]}` is refused."""
    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        with pytest.raises(ToolError, match="one object holding kept"):
            await _rebuild(
                client, state={"kind": "dual_granularity", "state": {"kept": [1]}}
            )


@pytest.mark.asyncio
async def test_a_rebuild_with_no_state_starts_from_no_kept_messages() -> None:
    """`state: null` is a caller with no live context yet: nothing is kept."""

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["1", "2"], "recall": {}}'),
        )
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"))
        answer = await _rebuild(
            client,
            state=None,
            messages=_hold(
                _saved(ids[0], "user", "one"), _saved(ids[1], "assistant", "1")
            ),
        )

    assert answer.data["state"] == {"kept": [1, 2]}
    assert answer.data["changed"] is True, "no state kept nothing before"


@pytest.mark.asyncio
async def test_a_decision_to_keep_everything_rebuilds_nothing() -> None:
    """The common case: a keep-list equal to what is held changes nothing.

    The answer is the caller's own list (rendered from the rows) plus the
    carried tail, the state is unchanged and the report says so.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["1", "2"], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        hold = _hold(_saved(1, "user", "one"), _saved(2, "assistant", "1"))
        answer = await _rebuild(client, state={"kept": [1, 2]}, messages=hold)

    data = answer.data
    assert data["changed"] is False
    assert data["state"] == {"kept": [1, 2]}
    stripped = [
        {key: value for key, value in message.items() if key != "_at"}
        for message in data["messages"]
    ]
    assert stripped == hold
    assert all(message.get("_at") for message in data["messages"][1:3]), (
        "each rendered saved row carries its write time on the envelope"
    )
    assert (data["kept"], data["in_hand"]) == (2, 2)
    assert data["decision"] == "", "the model answered"
    assert _kept(MessageStore(agent_dir("jack") / "messages.db")) == [1, 2]


@pytest.mark.asyncio
async def test_a_clear_empties_the_context_and_is_published() -> None:
    """An empty keep-list keeps none of the saved messages, and it persists.

    The fixed head and the running run's rows survive it — they are not saved
    messages — and the store is written, because a clear that only happened in
    memory is a restart away from not having happened.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"), ("two", "2"))
        answer = await _rebuild(client)

    data = answer.data
    assert data["messages"] == [SYSTEM, {"role": "user", "content": "now"}]
    assert data["state"] == {"kept": []}
    assert data["changed"] is True
    assert data["kept"] == 0, "the clear dropped the saved rows in hand"
    assert data["in_hand"] == 2, "and the report says what it was kept out of"
    assert data["outside"] == 2, "the other exchange is the recall's domain"
    assert _kept(MessageStore(agent_dir("jack") / "messages.db")) == []


@pytest.mark.asyncio
async def test_a_keep_list_intersects_with_what_is_in_hand() -> None:
    """A model that names a message it can no longer see has made a mistake.

    There is no message to refuse it with, so the id is dropped rather than
    obeyed — keeping a message the conversation does not have would mean
    fetching one from outside the selection, which is a recall wearing a
    keep-list's clothes.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["4", "99"], "recall": {}}'),
        )
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"), ("two", "2"))
        answer = await _rebuild(
            client,
            state={"kept": ids},
            messages=_hold(
                _saved(ids[0], "user", "one"),
                _saved(ids[1], "assistant", "1"),
                _saved(ids[2], "user", "two"),
                _saved(ids[3], "assistant", "2"),
            ),
        )

    data = answer.data
    assert data["state"] == {"kept": [ids[3]]}
    assert [m.get("_mid") for m in data["messages"]] == [None, str(ids[3]), None]
    assert data["messages"][1]["content"] == "2"


@pytest.mark.asyncio
async def test_a_keep_list_that_names_no_shown_message_keeps_the_in_hand_rows() -> None:
    """**A miscopied id is not a clear.**

    The keep-list fails open: a list with no id in the document leaves the
    in-hand rows as they were, and the report names the decision as unreadable.
    The explicit clear is `[]`, which keeps none of the rows shown.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["99"], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        answer = await _rebuild(client, state={"kept": [1, 2]})

    assert answer.data["state"] == {"kept": [1, 2]}
    assert answer.data["changed"] is False
    assert "named no message" in answer.data["decision"]


async def _down(*arguments: Any, **keywords: Any) -> str:
    """A decision model whose model server never answers."""
    raise RuntimeError("the model server is down")


@pytest.mark.parametrize(
    ("ask", "reason"),
    [
        (_down, "RuntimeError: the model server is down"),
        (
            Replies("a reply this build cannot read"),
            "the reply is not one JSON object",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_decision_that_did_not_answer_keeps_the_in_hand_rows_and_names_it(
    ask: Any, reason: str
) -> None:
    """**A decision that did not answer fails open, and the report says why.**

    The failure is named in the report's `decision` note — the provider's own
    failure text, or the parser's refusal — and the in-hand rows stay, so a
    failed decision never empties or shortens the context.
    """

    async with Client(
        build_server(default_config(), embedder=EMBEDDER, ask=ask)
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        answer = await _rebuild(client, state={"kept": [1, 2]})

    assert reason in answer.data["decision"]
    assert answer.data["state"] == {"kept": [1, 2]}
    assert answer.data["changed"] is False


@pytest.mark.asyncio
async def test_a_recall_adds_to_what_was_kept() -> None:
    """The union: keep this and add that, in time order.

    The recalled message enters only when the screen keeps it; the saved rows
    kept in hand and the recalled row are ordered by message id.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["3"], "recall": {"query": "trump"}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("trump one", "计算"), ("工具 two", "测试"))
        answer = await _rebuild(
            client,
            state={"kept": [ids[2], ids[3]]},
            messages=_hold(
                _saved(ids[2], "user", "工具 two"), _saved(ids[3], "assistant", "测试")
            ),
        )

    data = answer.data
    assert data["state"] == {"kept": [ids[0], ids[2]]}
    assert data["recalled_messages"] == 1
    assert data["recalled"] == 1
    assert data["changed"] is True


@pytest.mark.asyncio
async def test_a_recall_does_not_bring_back_a_message_already_kept() -> None:
    """**Every message in hand is excluded from the recall.**

    The kept row ranks first for the query and is deliberately sized to take
    the headroom the recall has left, while the row the decision is actually
    asking for is smaller.  Without the exclusion the recall would buy the kept
    row again and the other one would never fit.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["1"], "recall": {"query": "trump"}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("trump 工具", "计算"), ("计算", "测试"))
        answer = await _rebuild(
            client,
            state={"kept": [ids[0], ids[1]]},
            messages=_hold(
                _saved(ids[0], "user", "trump 工具"),
                _saved(ids[1], "assistant", "计算"),
            ),
        )

    assert answer.data["state"] == {"kept": [ids[0]]}
    assert answer.data["recalled_messages"] == 0
    assert answer.data["decision"] == "", "the decision answered"
    # The premise: the kept row ranks first for the query.
    store = MessageStore(agent_dir("jack") / "messages.db")
    ranked = await store.recall(query="trump", embedder=EMBEDDER, limit=10)
    assert ranked[0][0] == ids[0]


@pytest.mark.asyncio
async def test_a_recall_does_not_bring_back_a_message_the_decision_dropped() -> None:
    """**Every message in hand is excluded, not only the kept ones.**

    The decision model read the whole document, so a message it left out of the
    keep-list was left out deliberately: a recall that answered a query with it
    would overturn the decision it was made in.  Messages outside the
    conversation are still recalled — that is what the recall is for.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {"query": "trump"}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("trump 工具", "计算"), ("计算", "测试"))
        answer = await _rebuild(
            client,
            state={"kept": [ids[0], ids[1]]},
            messages=_hold(
                _saved(ids[0], "user", "trump 工具"),
                _saved(ids[1], "assistant", "计算"),
            ),
        )

    assert answer.data["state"] == {"kept": []}, "the dropped message stays dropped"
    assert answer.data["recalled_messages"] == 0
    store = MessageStore(agent_dir("jack") / "messages.db")
    ranked = await store.recall(query="trump", embedder=EMBEDDER, limit=10)
    assert ranked[0][0] == ids[0], "the premise: it would have been the first hit"


@pytest.mark.asyncio
async def test_a_recall_that_finds_nothing_costs_no_screen_call() -> None:
    """**A search that ran and found nothing is not a search nobody made.**

    The counts cannot tell the two apart — both are `recalled_messages: 0` —
    so the decision's note stays empty (it answered), the screen is not called
    and the report's `outside` shows the search had messages to draw from.
    """
    screened = Screen()

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["1"], "recall": {"sentences": ["计算"]}}'),
            screen=screened,
        )
    ) as client:
        await _seed(client, "jack", ("工具", "1"), ("trump", "2"))
        answer = await _rebuild(
            client,
            state={"kept": [1]},
            messages=_hold(_saved(1, "user", "工具")),
        )

    data = answer.data
    assert data["changed"] is False
    assert data["decision"] == "", "the decision answered"
    assert data["recalled_messages"] == 0
    assert data["state"] == {"kept": [1]}
    assert data["outside"] == 3, "the search had three messages to draw from"
    assert data["screen"] == ""
    assert screened.calls == [], "nothing recalled costs no second keep call"


@pytest.mark.asyncio
async def test_a_sentence_recall_reads_the_decisions_sentences() -> None:
    """The decision's sentences are the meaning leg's questions.

    There is no separate input to add: the decision model read the document,
    and a sentence it wrote is the subject it chose to ask the log for.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {"sentences": ["trump"]}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("工具", "计算"), ("trump", "测试"))
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert answer.data["state"] == {"kept": [ids[2]]}
    assert answer.data["recalled_messages"] == 1


@pytest.mark.asyncio
async def test_a_keyword_recall_keeps_the_query_as_its_one_meaning_question() -> None:
    """A keyword recall asks one meaning question: the query.

    A query is already the meaning fallback; the keyword phrase is the
    deliberate question, and the decision's sentences would be a second one.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {"query": "trump"}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("工具", "1"), ("trump", "2"))
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert answer.data["state"] == {"kept": [ids[2]]}
    assert answer.data["recalled_messages"] == 1


@pytest.mark.asyncio
async def test_a_period_recall_is_not_narrowed_by_the_input() -> None:
    """A period asks for a time, not a subject; the input does not filter it."""

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {"since": "yesterday"}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("工具", "计算"), ("trump", "测试"))
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert answer.data["state"] == {"kept": ids}
    assert answer.data["recalled_messages"] == 4


@pytest.mark.asyncio
async def test_a_recall_runs_on_a_sentence_when_the_query_has_no_term() -> None:
    """**The words can fail without taking the question with them.**

    Dropping the whole recall because the *query* had no term was right while one
    string served both legs: with a period beside it, the recall would otherwise
    have run as a period recall.  A sentence is a question of its own, so only
    the unusable words are dropped and the meaning half is answered.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(
                '{"keep": ["3"], "recall": {"query": "***", "sentences": ["trump"]}}'
            ),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(
            client, "jack", ("trump first", "计算"), ("工具 second", "测试")
        )
        answer = await _rebuild(
            client,
            state={"kept": [ids[2], ids[3]]},
            messages=_hold(
                _saved(ids[2], "user", "工具 second"),
                _saved(ids[3], "assistant", "测试"),
            ),
        )

    assert answer.data["state"] == {"kept": [ids[0], ids[2]]}
    assert answer.data["recalled_messages"] == 1


@pytest.mark.asyncio
async def test_a_recall_query_with_no_term_is_dropped_rather_than_widened(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A query with no indexable term is dropped rather than widened to a period.

    With an `anchor` (or a `since`/`until`) beside it, a query that became no
    query would run the recall as a *period* recall — a different selection
    from the one the model asked for.  The recall is dropped instead (status
    `empty_query`), the keep-list runs on its own and no screen call is made.
    """
    caplog.set_level(logging.INFO, logger=CONTEXT_LOGGER)
    screened = Screen()

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(
                '{"keep": ["2"], "recall": {"query": "***", "anchor": "oldest"}}'
            ),
            screen=screened,
        )
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"), ("two", "2"))
        answer = await _rebuild(
            client,
            state={"kept": [ids[1]]},
            messages=_hold(_saved(ids[1], "assistant", "1")),
        )

    assert answer.data["state"] == {"kept": [ids[1]]}
    assert answer.data["changed"] is False
    assert answer.data["recalled_messages"] == 0
    assert screened.calls == [], "a recall that found nothing costs no second keep"
    said = [record.getMessage() for record in caplog.records]
    assert "recall_query_has_no_term" in said


@pytest.mark.asyncio
async def test_a_recall_bound_the_grammar_does_not_know_keeps_the_context_and_names_it() -> (
    None
):
    """A reply of the right shape whose `since` is in no grammar is unreadable.

    `whenever` is refused at the decision parse, before the store sees it: the
    decision fails open (the in-hand rows stay) and the report's note names the
    grammar so a model reading it can correct itself.  Nothing is written.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(
                '{"keep": [], "recall": {"query": "one", "since": "whenever"}}'
            ),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        answer = await _rebuild(client, state={"kept": [1, 2]})

    assert "recall.since" in answer.data["decision"]
    assert "not a time I can place" in answer.data["decision"]
    assert answer.data["state"] == {"kept": [1, 2]}
    assert answer.data["changed"] is False


@pytest.mark.asyncio
async def test_a_candidate_below_the_rerank_floor_is_not_recalled() -> None:
    """The cross-encoder is the last precision stage: what it rejects stays out.

    The recall brings both `trump` messages to the shortlist; the reranker
    scores one above the floor and one below.
    """
    config = _policy_settings(default_config(), rerank_min_score=0.5)
    reranker = RerankingEmbedder()

    async with Client(
        build_server(
            config,
            embedder=reranker,
            ask=Replies('{"keep": [], "recall": {"sentences": ["trump"]}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("trump high", "1"), ("trump low", "2"))
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert answer.data["recalled_messages"] == 1
    assert answer.data["state"] == {"kept": [ids[0]]}
    assert answer.data["rerank"] == "", "the ranker ran"
    assert reranker.asked, "the cross-encoder was asked"
    assert "trump" in reranker.asked[0][0], "the question, not the conversation"


@pytest.mark.asyncio
async def test_a_failing_reranker_keeps_the_fused_order() -> None:
    """An optional precision stage that is down is not a failed recall."""
    config = _policy_settings(default_config(), rerank_min_score=0.5)
    reranker = RerankingEmbedder(fail=True)

    async with Client(
        build_server(
            config,
            embedder=reranker,
            ask=Replies('{"keep": [], "recall": {"sentences": ["trump"]}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("trump high", "1"), ("trump low", "2"))
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert answer.data["recalled_messages"] == 2, "the fused order stands"
    assert answer.data["state"] == {"kept": [ids[0], ids[2]]}
    assert answer.data["rerank"] == "failed", "and the answer says why"


@pytest.mark.asyncio
async def test_the_shipped_rerank_floor_drops_a_keyword_incidental() -> None:
    """The default floor is the stage's own filter, not just a build-time knob.

    Both messages contain the query word, so both reach the pool.  The ranker
    separates the real message (0.8) from the incidental one (0.05), and the
    shipped floor of 0.3 is what turns that separation into a smaller context.
    A floor of 0.0 — which this test would pass under — would keep both and
    make the stage a reorderer with no membership effect.
    """
    reranker = GradedReranker()

    async with Client(
        build_server(
            default_config(),
            embedder=reranker,
            ask=Replies('{"keep": [], "recall": {"sentences": ["trump"]}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("trump real", "1"), ("trump noise", "2"))
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert default_config().messages_policy.settings.rerank_min_score == 0.3
    assert answer.data["recalled_messages"] == 1
    assert answer.data["state"] == {"kept": [ids[0]]}
    assert answer.data["rerank"] == "", "the ranker ran"


@pytest.mark.asyncio
async def test_a_recall_has_no_count_cap() -> None:
    """Membership is the floors' and the budget's; no count cuts the selection.

    Every one of the 41 messages that mentions `trump` is a genuine match and
    the recall page limit (80) is wide enough for all of them, so all 41 are
    recalled and kept.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {"sentences": ["trump"]}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(
            client, "jack", *[(f"trump {index}", str(index)) for index in range(41)]
        )
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert len(ids) == 82
    assert answer.data["recalled_messages"] == 41, "the 41st message is not cut"
    assert answer.data["state"]["kept"] == ids[0::2], "the 41 user rows, in time order"


@pytest.mark.asyncio
async def test_the_similarity_floor_drops_a_diluted_candidate() -> None:
    """The floor filters; a message above it is recalled wherever it ranks.

    Message 3 carries `trump` (so the keyword leg finds it) but its vector is
    diluted by the other vocabulary words in its text, so its cosine sits under
    the floor.  Message 1 is the clean hit and the floor leaves it as the only
    candidate.
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {"query": "trump"}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(
            client, "jack", ("trump", "1"), ("trump 工具 工具 计算 计算 测试", "2")
        )
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert answer.data["state"] == {"kept": [ids[0]]}
    assert answer.data["recalled_messages"] == 1
    # The premise: the diluted message ranks second and is genuinely below the
    # floor; the clean one is above it.
    store = MessageStore(agent_dir("jack") / "messages.db")
    ranked = await store.recall(query="trump", embedder=EMBEDDER, limit=10)
    assert [mid for mid, _ in ranked] == [ids[0], ids[2], ids[1], ids[3]]
    assert ranked[0][1] is not None and ranked[0][1] >= 0.52
    assert ranked[1][1] is not None and ranked[1][1] < 0.52


@pytest.mark.asyncio
async def test_a_provider_without_a_cross_encoder_reports_it_in_the_answer() -> None:
    """No `rerank_model` is a capability the caller is told about, not silence.

    A report that did not say so would look exactly like one whose ranker ran —
    the two are different answers to "why is this order this order".
    """
    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {"sentences": ["trump"]}}'),
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("trump one", "1"))
        answer = await client.call_tool(
            "rebuild",
            {"agent": "jack", "messages": [SYSTEM], "state": {"kept": []}},
        )

    assert answer.data["recalled_messages"] == 1
    assert answer.data["state"] == {"kept": [ids[0]]}
    assert answer.data["rerank"] == "unavailable"


@pytest.mark.asyncio
async def test_a_context_list_that_cannot_be_written_fails_the_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list is authoritative, so a publish that did not land must not pass.

    Returning an in-memory rebuild with only a warning while the *persisted*
    list — the state a restart replays — does not move would leave the next
    start a message short, silently.  The caller adopts this answer as its
    context, so returning it while the write failed leaves the two disagreeing;
    the write is unguarded and the failure reaches the caller.
    """

    def refuse(self, value, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(MessageStore, "set_context", refuse)

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        with pytest.raises(ToolError, match="database is locked"):
            await _rebuild(client)


@pytest.mark.asyncio
async def test_a_private_rebuild_decides_without_moving_the_conversation() -> None:
    """**An agent task's rebuild is a clone.**

    The task records nothing, so its decision must not move the conversation it
    stands in for: `publish=False` returns the selection and writes nothing.
    The conversation moving while the decision runs does not change that — the
    task keeps its own answer and the store keeps the conversation's list.
    """
    parked = asyncio.Event()
    release = asyncio.Event()

    async def deciding(
        agent: str, subagent: str, model: str, messages: list, *, usage: str = ""
    ) -> str:
        parked.set()
        await release.wait()
        return '{"keep": [], "recall": {}}'

    async with Client(
        build_server(default_config(), embedder=EMBEDDER, ask=deciding)
    ) as client:
        ids = await _seed(client, "jack", ("zero", "0"), ("one", "1"))
        answer = asyncio.create_task(
            client.call_tool(
                "rebuild",
                {
                    "agent": "jack",
                    "messages": _hold(
                        _saved(ids[0], "user", "zero"),
                        _saved(ids[1], "assistant", "0"),
                        _saved(ids[2], "user", "one"),
                        _saved(ids[3], "assistant", "1"),
                    ),
                    "state": {"kept": ids},
                    "carried": 1,
                    "publish": False,
                },
            )
        )
        await asyncio.wait_for(parked.wait(), timeout=30)
        # The conversation moves while the decision runs; a clone does not care.
        saved = await client.call_tool(
            "remember",
            {"agent": "jack", "messages": _exchange("two", "2")},
        )
        release.set()
        rebuilt = await answer

    assert rebuilt.data["state"] == {"kept": []}, "the task adopts its own decision"
    assert rebuilt.data["changed"] is True
    assert _kept(MessageStore(agent_dir("jack") / "messages.db")) == [
        *ids,
        *saved.data["message_ids"],
    ], "the conversation's list is the agent's, not the task's"


@pytest.mark.asyncio
async def test_a_model_the_config_cannot_resolve_is_loud_rather_than_sized_by_count() -> (
    None
):
    """A model the config does not have is a failure, not a zero.

    The prompt window is resolved from the caller's config when `prompt_window`
    is 0; folding a broken reference into a zero would silently drop the token
    budget (SDD Appendix C: a weaker path is not a substitute for a missing
    capability).
    """

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["1"], "recall": {"query": "one"}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        with pytest.raises(ToolError, match="no-such-provider"):
            await _rebuild(client, model="no-such-provider/model", prompt_window=0)


@pytest.mark.asyncio
async def test_the_carried_tail_survives_a_rebuild() -> None:
    """Messages no saved row accounts for are put back verbatim.

    A cancelled run leaves the user's own message in the list with no row
    behind it, and a rebuild that replaced the list wholesale would delete it —
    silently, and only for the user whose run was interrupted.
    """
    tail = {"role": "user", "content": "a message nobody answered"}

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": [], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [SYSTEM, _saved(1, "user", "one"), tail],
                "state": {"kept": [1, 2]},
                "carried": 1,
            },
        )

    assert answer.data["messages"] == [SYSTEM, tail]


# --- the second keep (the screen) ----------------------------------------------

_LONG_ANSWER = "trump detail " * 100
_FIRST_KEEP = '{"keep": ["1"], "recall": {"sentences": ["trump"]}}'


def _screen_hold() -> list[dict[str, Any]]:
    """Row 1 kept in hand plus the running run's opening row (carried=1)."""
    return [
        SYSTEM,
        _saved(1, "user", "one"),
        {"role": "user", "content": "the current question"},
    ]


@pytest.mark.asyncio
async def test_the_second_keep_sees_the_complete_context_kept_then_recalled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """**Recall remembers possibly relevant messages; the second keep keeps the
    truly relevant ones.**

    It is a keep-only screen call over the complete context — the rows kept in
    hand and the recalled rows together — in priority order: the first-keep
    rows first, then the recalled rows by hit rank, the running run's row
    among them and the recalled message's whole text, not a preview.  Its keep
    is authoritative.
    """
    caplog.set_level(logging.INFO, logger=CONTEXT_LOGGER)
    screened = Screen('{"keep": ["1"]}')

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(_FIRST_KEEP),
            screen=screened,
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"), ("trump one", _LONG_ANSWER))
        answer = await _rebuild(
            client, state={"kept": [1]}, messages=_screen_hold(), carried=1
        )

    data = answer.data
    assert data["state"] == {"kept": [1]}
    assert data["recalled_messages"] == 2
    assert data["recalled"] == 0
    assert (data["screen_kept"], data["screen_offered"]) == (1, 3)
    assert data["screen"] == "", "the screen answered"
    assert data["decision"] == ""
    document = screened.calls[0][-1]["content"]
    assert _shown_ids(document) == ["1", "cur.0", "3", "4"], (
        "the first-keep rows lead, then the recalled ones in hit-rank order"
    )
    assert "trump one" in document
    assert _LONG_ANSWER in document, (
        "a recalled message travels whole, not as a preview"
    )
    assert "the current question" in document, "the running row is carried with them"
    assert [m.get("_mid") for m in data["messages"]] == [None, "1", None]
    said = [record.getMessage() for record in caplog.records]
    assert any(
        line.startswith("message_screen_decided")
        and 'offered=3 kept=1 keep=["1"] status=ok' in line
        for line in said
    ), said


@pytest.mark.asyncio
async def test_the_second_keep_is_authoritative() -> None:
    """No merge: the second keep's answer is the context the run runs on.

    It may drop a row the first keep kept and leave recalled rows out; the
    result's `kept`/`recalled` counts describe the final selection.
    """
    screened = Screen('{"keep": ["4"]}')

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(_FIRST_KEEP),
            screen=screened,
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"), ("trump one", _LONG_ANSWER))
        answer = await _rebuild(
            client, state={"kept": [1]}, messages=_screen_hold(), carried=1
        )

    data = answer.data
    assert data["state"] == {"kept": [4]}, "first-kept 1 is dropped by the screen"
    assert data["kept"] == 0, "no in-hand row survived"
    assert data["recalled"] == 1, "the recalled row the screen named survived"
    assert data["recalled_messages"] == 2
    assert data["screen"] == ""
    assert data["changed"] is True
    assert _shown_ids(screened.calls[0][-1]["content"]) == ["1", "cur.0", "3", "4"]


@pytest.mark.asyncio
async def test_the_second_keep_empty_list_empties_the_context() -> None:
    """An empty `keep` over the complete context keeps none of the saved rows."""
    screened = Screen('{"keep": []}')

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(_FIRST_KEEP),
            screen=screened,
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"), ("trump one", _LONG_ANSWER))
        answer = await _rebuild(
            client, state={"kept": [1]}, messages=_screen_hold(), carried=1
        )
        assert _kept(MessageStore(agent_dir("jack") / "messages.db")) == []

    data = answer.data
    assert data["state"] == {"kept": []}
    assert data["changed"] is True
    assert data["kept"] == 0
    assert data["recalled"] == 0
    assert data["recalled_messages"] == 2
    assert data["messages"] == [
        SYSTEM,
        {"role": "user", "content": "the current question"},
    ]


@pytest.mark.asyncio
async def test_the_second_keep_naming_every_shown_row_keeps_them_all() -> None:
    """Naming every shown row keeps the first-kept and the recalled rows."""
    screened = Screen()

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(_FIRST_KEEP),
            screen=screened,
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"), ("trump one", _LONG_ANSWER))
        answer = await _rebuild(
            client, state={"kept": [1]}, messages=_screen_hold(), carried=1
        )

    data = answer.data
    assert data["state"] == {"kept": [1, 3, 4]}
    assert data["recalled"] == 2
    assert data["recalled_messages"] == 2
    assert (data["screen_kept"], data["screen_offered"]) == (3, 3)
    assert data["changed"] is True


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("down", "failed"),
        ("unreadable", "unreadable"),
        ("unknown", "unreadable"),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_or_unreadable_second_keep_falls_back_to_the_recall(
    kind: str, expected: str
) -> None:
    """A failed or unreadable second keep keeps the complete pool.

    The fallback is the rows kept in hand plus the recalled candidates as
    retrieval returned them; the answer names it (`screen`).
    """

    async def down(agent, subagent, model, messages) -> str:
        raise RuntimeError("screen down")

    if kind == "down":
        screen: Any = down
    elif kind == "unreadable":
        screen = Screen("not json")
    else:
        screen = Screen('{"keep": ["99"]}')

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(_FIRST_KEEP),
            screen=screen,
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"), ("trump one", _LONG_ANSWER))
        answer = await _rebuild(
            client, state={"kept": [1]}, messages=_screen_hold(), carried=1
        )

    data = answer.data
    assert data["state"] == {"kept": [1, 3, 4]}
    assert data["recalled"] == 2
    assert data["recalled_messages"] == 2
    assert data["screen"] == expected


@pytest.mark.asyncio
async def test_the_report_counts_survive_the_screen_dropping_the_recall() -> None:
    """First keep, recalled pool and final keep are three different numbers.

    The first keep kept row 1, the recall brought rows 3 and 4 in, and the
    screen kept only row 1: the answer carries `kept 1/1`, `recalled_messages 2`
    (before the screen) and a final selection of row 1.
    """
    screened = Screen('{"keep": ["1"]}')

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies(_FIRST_KEEP),
            screen=screened,
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"), ("trump one", _LONG_ANSWER))
        answer = await _rebuild(
            client, state={"kept": [1]}, messages=_screen_hold(), carried=1
        )

    data = answer.data
    assert data["state"] == {"kept": [1]}
    assert (data["kept"], data["in_hand"]) == (1, 1)
    assert data["recalled_messages"] == 2
    assert (data["recalled"], data["screen_kept"], data["screen_offered"]) == (
        0,
        1,
        3,
    )
    assert data["changed"] is False
    assert data["screen"] == ""


# --- the decision calls and their transport -----------------------------------


@pytest.mark.asyncio
async def test_the_decision_is_a_structured_call(monkeypatch) -> None:
    """The kind's instruction, then the material, answered by JSON text.

    The material is what the pipeline built (the in-memory document); the
    instruction is the system message the kind's template renders; no tool is
    advertised and thinking follows the surface's `decision_thinking` mode
    (the default `enabled`).  The material is not otherwise touched.
    """
    seen: list[dict[str, Any]] = []

    async def capture(
        config: Any,
        clients: Any,
        opening: Any,
        agent: str,
        subagent: str,
        model: str,
        asked: list[dict[str, Any]],
        *,
        thinking: str,
        kind: str,
    ) -> StreamChatResult:
        seen.append(
            {
                "asked": asked,
                "thinking": thinking,
                "kind": kind,
            }
        )
        return StreamChatResult(
            text='{"keep": ["1"], "recall": {}}',
            stop_reason="stop",
        )

    monkeypatch.setattr(context_server, "_stream_chat", capture)
    material = [{"role": "user", "content": "the document"}]

    answer = await _ask_model(
        default_config(),
        {},
        asyncio.Lock(),
        "jack",
        "",
        "m",
        material,
        usage="12,345 (1.2%)",
    )
    assert answer == '{"keep": ["1"], "recall": {}}'
    call = seen[0]
    assert call["kind"] == "decision"
    assert call["asked"][0]["role"] == "system"
    instruction = " ".join(call["asked"][0]["content"].split())
    assert "Message-granularity selection" in instruction
    assert "Output one JSON object, no prose" in instruction
    assert call["asked"][1:] == material, (
        "the material is the input, unchanged by the call"
    )
    assert call["thinking"] == "enabled"


@pytest.mark.asyncio
async def test_a_decision_call_is_reported_with_its_usage(monkeypatch) -> None:
    """The observer receives the call's identity and the model server's usage.

    The run's own bill leaves decision calls out, so an observer is how the
    eval lane accounts for them: the role, whose call it was, the model and the
    measured usage — with the answer still returned unchanged.
    """

    async def capture(
        config: Any,
        clients: Any,
        opening: Any,
        agent: str,
        subagent: str,
        model: str,
        asked: list[dict[str, Any]],
        *,
        thinking: str,
        kind: str,
    ) -> StreamChatResult:
        return StreamChatResult(
            text='{"keep": ["1"], "recall": {}}',
            stop_reason="stop",
            usage=Usage(prompt_tokens=120, completion_tokens=8, cache_read=60),
        )

    monkeypatch.setattr(context_server, "_stream_chat", capture)
    seen: list[dict[str, Any]] = []

    def note(record: Any) -> None:
        seen.append(dict(record))

    answer = await _ask_model(
        default_config(),
        {},
        asyncio.Lock(),
        "jack",
        "",
        "deepseek-flash",
        [{"role": "user", "content": "the document"}],
        observer=note,
    )
    assert answer == '{"keep": ["1"], "recall": {}}'
    assert len(seen) == 1
    record = seen[0]
    assert record["kind"] == "select"
    assert record["agent"] == "jack" and record["subagent"] == ""
    assert record["model"] == "deepseek-flash"
    assert record["usage"] == {
        "prompt_tokens": 120,
        "completion_tokens": 8,
        "cache_read": 60,
        "cache_creation": 0,
    }
    assert record["error"] == ""
    assert record["elapsed_ms"] >= 0


@pytest.mark.asyncio
async def test_a_failed_decision_call_is_reported_before_it_raises(monkeypatch) -> None:
    """A call that failed is still an attempt, and says what failed."""

    async def broken(
        config: Any,
        clients: Any,
        opening: Any,
        agent: str,
        subagent: str,
        model: str,
        asked: list[dict[str, Any]],
        *,
        thinking: str,
        kind: str,
    ) -> StreamChatResult:
        raise RuntimeError("provider down")

    monkeypatch.setattr(context_server, "_stream_chat", broken)
    seen: list[dict[str, Any]] = []

    def note(record: Any) -> None:
        seen.append(dict(record))

    with pytest.raises(RuntimeError, match="provider down"):
        await _ask_model(
            default_config(),
            {},
            asyncio.Lock(),
            "jack",
            "",
            "deepseek-flash",
            [],
            observer=note,
        )
    assert len(seen) == 1
    assert seen[0]["kind"] == "select"
    assert seen[0]["usage"] is None
    assert "provider down" in seen[0]["error"]


@pytest.mark.asyncio
async def test_a_failing_observer_does_not_fail_the_decision(monkeypatch) -> None:
    """Instrumentation never takes the decision down with it."""

    async def capture(
        config: Any,
        clients: Any,
        opening: Any,
        agent: str,
        subagent: str,
        model: str,
        asked: list[dict[str, Any]],
        *,
        thinking: str,
        kind: str,
    ) -> StreamChatResult:
        return StreamChatResult(text='{"keep": ["1"]}', stop_reason="stop")

    monkeypatch.setattr(context_server, "_stream_chat", capture)

    def broken(record: Any) -> None:
        raise OSError("disk full")

    answer = await _ask_model(
        default_config(),
        {},
        asyncio.Lock(),
        "jack",
        "",
        "deepseek-flash",
        [],
        observer=broken,
    )
    assert answer == '{"keep": ["1"]}'


@pytest.mark.asyncio
async def test_the_decision_thinking_mode_is_the_surface_setting(monkeypatch) -> None:
    """`messages.live_context.decision_thinking` reaches every decision call."""
    seen: list[str] = []

    async def capture(
        config: Any,
        clients: Any,
        opening: Any,
        agent: str,
        subagent: str,
        model: str,
        asked: list[dict[str, Any]],
        *,
        thinking: str,
        kind: str,
    ) -> StreamChatResult:
        seen.append(thinking)
        return StreamChatResult(
            text='{"keep": ["1"], "recall": {}}',
            stop_reason="stop",
        )

    monkeypatch.setattr(context_server, "_stream_chat", capture)
    config = default_config()
    surface = config.context_config.surfaces["messages.live_context"]
    config = replace(
        config,
        context_config=replace(
            config.context_config,
            surfaces={
                **config.context_config.surfaces,
                "messages.live_context": replace(
                    surface,
                    settings=replace(surface.settings, decision_thinking="disabled"),
                ),
            },
        ),
    )
    await _ask_model(
        config,
        {},
        asyncio.Lock(),
        "jack",
        "",
        "m",
        [{"role": "user", "content": "the document"}],
        usage="",
    )
    assert seen == ["disabled"]


@pytest.mark.asyncio
async def test_the_screen_is_a_structured_decision_call(monkeypatch) -> None:
    """The screen asks for one JSON object: final keep, own kind."""
    seen: list[dict[str, Any]] = []

    async def capture(
        config: Any,
        clients: Any,
        opening: Any,
        agent: str,
        subagent: str,
        model: str,
        asked: list[dict[str, Any]],
        *,
        thinking: str,
        kind: str,
    ) -> StreamChatResult:
        seen.append(
            {
                "asked": asked,
                "thinking": thinking,
                "kind": kind,
            }
        )
        return StreamChatResult(
            text='{"keep": ["7"]}',
            stop_reason="stop",
        )

    monkeypatch.setattr(context_server, "_stream_chat", capture)
    material = [{"role": "user", "content": "the document"}]

    answer = await _ask_screen(
        default_config(), {}, asyncio.Lock(), "jack", "", "m", material
    )

    assert answer == '{"keep": ["7"]}'
    call = seen[0]
    assert call["kind"] == "screen"
    assert call["asked"][0]["role"] == "system"
    assert call["asked"][1:] == material, "the material is the message list"
    instruction = " ".join(call["asked"][0]["content"].split())
    assert "Message-granularity recall screen" in instruction
    assert "there is no further recall" in instruction
    assert "Output one JSON object, no prose" in instruction
    assert call["thinking"] == "enabled"


@pytest.mark.asyncio
async def test_the_selection_is_a_structured_call(monkeypatch) -> None:
    """The live trim selector is the same JSON-text decision, its own kind."""
    seen: list[dict[str, Any]] = []

    async def capture(
        config: Any,
        clients: Any,
        opening: Any,
        agent: str,
        subagent: str,
        model: str,
        asked: list[dict[str, Any]],
        *,
        thinking: str,
        kind: str,
    ) -> StreamChatResult:
        seen.append(
            {
                "asked": asked,
                "thinking": thinking,
                "kind": kind,
            }
        )
        return StreamChatResult(text='{"keep": ["cur.1"]}', stop_reason="stop")

    monkeypatch.setattr(context_server, "_stream_chat", capture)
    material = [{"role": "user", "content": "the document"}]

    answer = await _ask_selector(
        default_config(), {}, asyncio.Lock(), "jack", "", "m", material, ["cur.1"]
    )
    assert answer == '{"keep": ["cur.1"]}'
    call = seen[0]
    assert call["kind"] == "compactor"
    assert call["asked"][0]["role"] == "system"
    instruction = " ".join(call["asked"][0]["content"].split())
    assert "Message-granularity trim" in instruction
    assert "Output one JSON object, no prose" in instruction
    assert call["asked"][1:] == material
    assert call["thinking"] == "enabled"


@pytest.mark.asyncio
async def test_a_reply_without_text_is_not_a_decision(monkeypatch) -> None:
    """A reply that holds no structured answer is a failed decision call."""

    async def capture(*_args: Any, **_kwargs: Any) -> StreamChatResult:
        return StreamChatResult(
            tool_calls=(ToolCall(id="c1", name="_context_trim", arguments={}),),
            stop_reason="tool_calls",
        )

    monkeypatch.setattr(context_server, "_stream_chat", capture)

    with pytest.raises(RuntimeError, match="no structured answer"):
        await _ask_model(
            default_config(), {}, asyncio.Lock(), "jack", "", "m", [SYSTEM]
        )


class _FakeChatClient:
    """A `Client.call_tool` stand-in for the stall watchdog's one call."""

    def __init__(
        self, *, delay: float, progress_every: float = 0.0, data: Any = None
    ) -> None:
        self.delay = delay
        self.progress_every = progress_every
        self.data = data
        self.calls: list[dict[str, Any]] = []

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_handler: Any = None,
        **kwargs: Any,
    ) -> Any:
        self.calls.append(
            {"name": name, "arguments": arguments, "progress": progress_handler}
        )
        handler = progress_handler
        if self.progress_every and handler is not None:
            sent = 0
            while sent * self.progress_every < self.delay:
                await asyncio.sleep(self.progress_every)
                sent += 1
                await handler(float(sent), None, "chunk")
            return SimpleNamespace(data=self.data)
        await asyncio.sleep(self.delay)
        return SimpleNamespace(data=self.data)


@pytest.mark.asyncio
async def test_a_stalled_decision_stream_fails_at_the_stall_watchdog(
    monkeypatch,
) -> None:
    """No chunk for `work.stall` fails with the loop's own stall error.

    The context plugin's decision calls must fail on a quiet provider at the
    same `work.stall` boundary the run's own model calls do, rather than
    holding the whole rebuild until the agent's 300 s RPC clock gives up with a
    bare transport timeout; the caller's fail-open path reports it.
    """
    monkeypatch.setattr(context_server._T.timeouts.work, "stall", 0.05)
    fake = _FakeChatClient(delay=5.0)
    with pytest.raises(StreamStallError, match="no data"):
        await asyncio.wait_for(
            context_server._watched_stream_call(cast(Any, fake), {"messages": []}),
            timeout=2.0,
        )
    assert fake.calls[0]["name"] == "stream_chat"
    assert fake.calls[0]["progress"] is not None, "the watchdog reads progress chunks"


@pytest.mark.asyncio
async def test_a_live_stream_outlasting_the_stall_window_succeeds(
    monkeypatch,
) -> None:
    """A slow-but-live answer is not cut: each chunk restarts the clock."""
    monkeypatch.setattr(context_server._T.timeouts.work, "stall", 0.08)
    fake = _FakeChatClient(
        delay=0.25,
        progress_every=0.02,
        data=StreamChatResult(text="ok", stop_reason="stop").to_wire(),
    )
    result = await asyncio.wait_for(
        context_server._watched_stream_call(cast(Any, fake), {}), timeout=2.0
    )
    assert result.data["stop_reason"] == "stop"


@pytest.mark.asyncio
async def test_a_decision_call_is_held_to_the_policys_decision_output() -> None:
    """A decision call sends the policy's `decision_output` as its `max_tokens`.

    **The setting is the call's output allowance, not only a page-budget
    reserve.**  Left to the model's own `max_tokens` (hundreds of thousands of
    tokens for a reasoning model) a repeating decision streams until the
    caller's request deadline — a 356k-token screen answer ran 768 s against a
    300 s rebuild clock — instead of stopping with an unreadable answer that
    the fail-open path reports in seconds.
    """
    config = default_config()
    name, provider, settings = config.resolve("")
    url = config.server(provider.api).url
    fake = _FakeChatClient(
        delay=0.0,
        data=StreamChatResult(text="{}", stop_reason="stop").to_wire(),
    )
    result = await context_server._stream_chat(
        config,
        cast(Any, {url: fake}),
        asyncio.Lock(),
        "jack",
        "",
        "",
        [{"role": "user", "content": "the document"}],
        thinking="disabled",
        kind="decision",
    )
    assert result.text == "{}"
    arguments = fake.calls[0]["arguments"]
    assert arguments["provider"] == name
    assert arguments["model"] == settings.model
    assert arguments["max_tokens"] == config.messages_policy.settings.decision_output
    assert arguments["max_tokens"] == context_server._decision_output_cap(config)

    # A thinking decision is given twice the allowance: thinking is budgeted at
    # half of the call's cap, so the answer keeps its whole `decision_output`.
    thinking_fake = _FakeChatClient(
        delay=0.0,
        data=StreamChatResult(text="{}", stop_reason="stop").to_wire(),
    )
    await context_server._stream_chat(
        config,
        cast(Any, {url: thinking_fake}),
        asyncio.Lock(),
        "jack",
        "",
        "",
        [{"role": "user", "content": "the document"}],
        thinking="enabled",
        kind="decision",
    )
    assert (
        thinking_fake.calls[0]["arguments"]["max_tokens"]
        == config.messages_policy.settings.decision_output * 2
    )


class NoStructuredContent:
    """A model server from another build: it answers with no wire format.

    FastMCP leaves `CallToolResult.data` as `None` whenever the far end sent no
    structured content, which is exactly what this returns — `self`, whose
    `data` is `None`.
    """

    data: Any = None

    async def call_tool(self, *_args: Any, **_kwargs: Any) -> Any:
        return self


@pytest.mark.asyncio
async def test_a_model_answer_carrying_nothing_is_refused_not_read_as_empty() -> None:
    """**An unreadable answer is not an empty one**, on this hop too.

    `StreamChatResult.from_wire(None)` builds a result with no text, so a model
    server from another build reached the decision path as "the model answered
    with nothing" and every rebuild for the rest of the conversation kept its
    context — pointing whoever read the log at the model's output rather than at
    the transport.  `slife.clients.model` raises for this on the loop's own hop,
    and this is the same check with the same sentence.
    """
    config = default_config()
    _, provider, _ = config.resolve("")
    # Seeded, so no client is ever opened: what is under test is the shape of
    # the answer, and a real dial would make the test about somebody's daemon.
    clients: dict[str, Any] = {config.server(provider.api).url: NoStructuredContent()}

    with pytest.raises(ConnectionError, match="another build"):
        await _ask_model(config, clients, asyncio.Lock(), "jack", "", "", [])


# --- start-up: nothing is opened until a call asks for it --------------------


@pytest.mark.asyncio
async def test_a_start_touches_no_store() -> None:
    """Starting the daemon does no work on any home's history.

    A start that re-embeds — or even opens — every store of every known home is
    work nobody asked for.  The store a call is for is brought up to date when
    that call arrives (`sync_once`), with that home's model.
    """
    store = MessageStore(agent_dir("jack") / "messages.db")
    for said in ("工具", "trump"):
        await store.save_messages(
            messages=[{"role": "user", "content": said}], embedder=EMBEDDER
        )

    again = StubEmbedder()
    async with Client(build_server(default_config(), embedder=again)):
        pass

    assert again.calls == [], "a start embedded a history nobody asked for"


@pytest.mark.asyncio
async def test_first_use_reindexes_every_message_when_the_model_changed() -> None:
    """The cost of changing the embedding model, paid by the first call.

    Every message has to be embedded again — vectors from two models cannot be
    ranked against each other — and the thing that decides it is the identity
    recorded in the file, not anything remembered across restarts.  The call
    that needs the index pays, and it is the one that names the model.
    """
    first = StubEmbedder()
    store = MessageStore(agent_dir("jack") / "messages.db")
    for said in ("工具", "trump", "792"):
        await store.save_messages(
            messages=[{"role": "user", "content": said}], embedder=first
        )

    second = StubEmbedder(identity="stub:two")
    async with Client(build_server(default_config(), embedder=second)) as client:
        await client.call_tool(
            "message_search", {"keywords": ["trump"]}, meta=conversation_meta("jack")
        )

    assert sum(len(call) for call in second.calls) >= 3
    assert store._messages_without_vectors() == []
    assert store.index_status(second)["ready"]
    with sqlite3.connect(store.path) as connection:
        recorded = connection.execute(
            "SELECT value FROM index_meta WHERE key = 'vector_identity'"
        ).fetchone()[0]
    assert recorded.startswith(f"{EMBED_TEXT_VERSION}|1|stub:two|"), recorded


@pytest.mark.asyncio
async def test_an_old_schema_is_refused_where_it_is_used() -> None:
    """A file from another build fails the call that uses it, and only that.

    Starting the daemon touches no store, so the file is first seen by a call
    for *its* conversation; the refusal names the file and the column.  The
    conversation beside it is served normally.
    """
    stale = agent_dir("jack") / "messages.db"
    with sqlite3.connect(stale) as connection:
        connection.execute("CREATE TABLE message (message TEXT NOT NULL DEFAULT '{}')")

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        # A conversation whose file is current is served normally.
        await client.call_tool(
            "remember",
            {"agent": "someone", "messages": [{"role": "user", "content": "hi"}]},
        )
        with pytest.raises(ToolError) as refused:
            await client.call_tool("restore", {"agent": "jack", "messages": []})

    message = str(refused.value)
    assert str(stale) in message
    assert "predates this build" in message
    assert "summary" in message


@pytest.mark.asyncio
async def test_a_foreign_run_table_is_refused() -> None:
    """A file that holds another schema's `run` table is refused, not read."""
    stale = agent_dir("jack") / "messages.db"
    with sqlite3.connect(stale) as connection:
        connection.execute("CREATE TABLE run (id INTEGER PRIMARY KEY, prompt TEXT)")

    async with Client(build_server(default_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError) as refused:
            await client.call_tool("restore", {"agent": "jack", "messages": []})

    message = str(refused.value)
    assert str(stale) in message
    assert "delete it" in message


@pytest.mark.asyncio
async def test_a_start_does_not_read_another_homes_config(tmp_path) -> None:
    """Starting a daemon opens its own configuration, and no home but its own.

    A recorded home from another build may have a `slife.yaml` this build
    refuses; that is its business until a call is made for it.  The call is
    where the refusal belongs, and it names the file.

    Without the rule, a dev checkout whose own config is valid would not start
    because a recorded production home's config had drifted a release behind —
    and the sentence would not even say which file.
    """
    old = tmp_path / "old-home"
    config_file(old, "default: not-a-section\n")
    messages = old / "agents" / "jack" / "messages.db"
    messages.parent.mkdir(parents=True)
    messages.write_bytes(b"")
    register_home(old)

    async with Client(
        build_server(default_config(), embedder=EMBEDDER, source=load_cached)
    ) as client:
        # The current home is served; the start never looked at the old one.
        await client.call_tool(
            "remember",
            {"agent": "someone", "messages": [{"role": "user", "content": "hi"}]},
        )
        with pytest.raises(ToolError) as refused:
            await client.call_tool(
                "restore",
                {"agent": "jack", "messages": []},
                meta=conversation_meta("jack", home=str(old)),
            )

    assert str(old / "slife.yaml") in str(refused.value)


# --- the logs -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_decision_is_logged_with_its_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """**The failure line carries the provider's own words, not only its class.**

    `reason=RuntimeError` is the same line for a dead endpoint, a 400 and a
    timeout, and the operator is owed the difference; the answer's `decision`
    carries the same sentence.
    """
    caplog.set_level(logging.INFO, logger=CONTEXT_LOGGER)

    async with Client(
        build_server(default_config(), embedder=EMBEDDER, ask=_down)
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        answer = await _rebuild(client, state={"kept": [1, 2]})

    assert "message_select_failed reason=RuntimeError: the model server is down" in [
        record.getMessage() for record in caplog.records
    ]
    assert "RuntimeError: the model server is down" in answer.data["decision"]
    assert answer.data["state"] == {"kept": [1, 2]}


@pytest.mark.asyncio
async def test_a_rebuild_that_changes_nothing_logs_what_it_decided(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """**A failure and a no-op are different outcomes, and the log says which.**

    A decision that keeps what is in hand is a success that writes nothing, and
    its own lines say so: the decided keep-list, the screen's zero pages, and
    the rebuilt outcome with every count.
    """
    caplog.set_level(logging.INFO, logger=CONTEXT_LOGGER)

    async with Client(
        build_server(
            default_config(),
            embedder=EMBEDDER,
            ask=Replies('{"keep": ["1", "2"], "recall": {}}'),
        )
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        answer = await _rebuild(client, state={"kept": [1, 2]})

    said = [record.getMessage() for record in caplog.records]
    assert "message_select_decided pages=1 in_hand=3 kept=3 " in "".join(said), said
    assert 'keep=["1", "2", "cur.0"] recall=-' in "\n".join(said), said
    assert "recall_rebuilt messages=2 kept_saved=2/2 running=1 " in "\n".join(said)
    assert answer.data["changed"] is False


@pytest.mark.asyncio
async def test_the_decisions_fields_are_logged(caplog) -> None:
    """**The outcome cannot say what was decided.**

    `recall_rebuilt messages=0 …` is the same line for a model that cleared the
    messages and one that never had any, and a recall's condition — the
    sentences, the words, the period — is consumed and dropped.  A live
    rebuild raised exactly that question and no artifact could answer it, so
    the decision is logged before its outcome, in the reply's own vocabulary.
    """
    caplog.set_level(logging.INFO, logger=CONTEXT_LOGGER)
    reply = '{"keep": [], "recall": {"sentences": ["the code review prompt"]}}'

    async with Client(
        build_server(default_config(), embedder=EMBEDDER, ask=Replies(reply))
    ) as client:
        await _seed(client, "jack", ("one", "1"))
        answer = await _rebuild(client, state={"kept": [1, 2]})

    said = [record.getMessage() for record in caplog.records]
    decided = next(line for line in said if line.startswith("message_select_decided "))
    assert "pages=1 in_hand=3 kept=1 " in decided, decided
    assert 'keep=["cur.0"] recall={"query": null, ' in decided, decided
    recall = json.loads(decided.partition("recall=")[2])
    assert recall["sentences"] == ["the code review prompt"]
    assert any(line.startswith("message_recall_funnel ") for line in said)
    assert any(line.startswith("message_screen_decided ") for line in said)
    assert answer.data["state"] == {"kept": []}
