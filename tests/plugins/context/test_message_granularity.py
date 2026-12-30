"""The message_granularity kind through the context plugin and a real run.

The store-side pipeline (`rebuild`, `restore`, `trim`) is driven over the
in-memory transport with the decision seams scripted; the agent run at the end
runs the real servers — context plugin, agent server, toolhub — over a home
whose selected policy is `message_granularity`, including the dead-end
regression: one stored run larger than the prompt window is reduced by
message-level keep and the run succeeds.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from slife.libs.agent.events import ViewCompacted, decode
from slife.libs.agent.messages import StreamChatResult, ToolCall
from slife.libs.agent.tokens import (
    estimate_messages_tokens,
    estimate_text_tokens,
)
from slife.libs.host.config import (
    DEFAULT_AGENT,
    ToolServerSettings,
    default_config,
)
from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
from slife.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
)
from slife.libs.live_context.kinds.message_granularity.document import (
    CURRENT_PREFIX,
)
from slife.libs.plugin.audience import conversation_meta
from slife.libs.store.db import MessageStore
from slife.plugins.agent.server import build_server as build_agent
from slife.plugins.context.server import build_server as build_context
from slife.plugins.toolhub.server import build_server as build_hub
from tests.fakes import (
    FakeBackend,
    ScriptedTurn,
    StubEmbedder,
    a_home,
    plugin_transports,
    upstream_server,
    wait_until_settled,
    with_compact_at,
    with_tool_load,
)

pytestmark = pytest.mark.unit

EMBEDDER = StubEmbedder()
SYSTEM = {"role": "system", "content": "You are jack."}


def _mid(mid: str, role: str, content: Any, **extra: Any) -> dict[str, Any]:
    return {"_mid": mid, "role": role, "content": content, **extra}


def _rows_of(document: str) -> list[dict[str, Any]]:
    """The JSON row lines a decision document carries."""
    return [
        json.loads(line) for line in document.splitlines() if line.startswith('{"id"')
    ]


def _config(*, window: int = 4000, **changes: Any):
    """The default config with message_granularity selected at *window* tokens."""
    compact_at = changes.pop("compact_at", None)
    base = default_config()
    provider = base.providers["deepseek"]
    shipped = provider.models["deepseek-flash"]
    config = replace(
        base,
        providers={
            "deepseek": replace(
                provider,
                models={
                    "deepseek-flash": replace(
                        shipped, context_window=window, max_tokens=None
                    )
                },
            )
        },
    )
    settings = replace(MESSAGE_GRANULARITY.settings, **changes)
    policy = replace(MESSAGE_GRANULARITY, settings=settings)
    surface = config.context_config.surfaces["messages.live_context"]
    config = replace(
        config,
        context_config=replace(
            config.context_config,
            surfaces={
                **config.context_config.surfaces,
                "messages.live_context": replace(
                    surface,
                    selected=policy.name,
                    policies={**surface.policies, policy.name: policy},
                ),
            },
        ),
    )
    load = config.tool_load_policy
    autoload = tuple(dict.fromkeys([*load.settings.autoload, *policy.required_tools()]))
    config = with_tool_load(config, autoload=autoload)
    if compact_at is not None:
        config = with_compact_at(config, compact_at)
    return config


class Replies:
    """An `ask`/`screen` seam answering a scripted keep-list per page."""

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


class Selector(Replies):
    """The trim seam: same script, `selectable` in the signature."""

    async def __call__(  # type: ignore[override]
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[Any],
        selectable: list[str],
        *,
        usage: str = "",
    ) -> str:
        return await super().__call__(agent, subagent, model, messages, usage=usage)


class Screen(Replies):
    """The recall screen seam."""


class RankedEmbedder(StubEmbedder):
    """A reranker whose score follows a marker word in the recalled message."""

    rerank_model = "stub-rerank"

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[tuple[int, float]] | None:
        scored = [
            (
                index,
                1.0 if "top" in document else 0.7 if "second" in document else 0.1,
            )
            for index, document in enumerate(documents)
        ]
        return sorted(scored, key=lambda item: item[1], reverse=True)


class ScreenKeeper:
    """A recall screen that drops nothing and records each page."""

    def __init__(self) -> None:
        self.asked: list[list[dict[str, Any]]] = []

    async def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[Any],
    ) -> str:
        self.asked.append(messages)
        return json.dumps({"keep": _shown_ids(messages[-1]["content"])})


def _shown_ids(document: str) -> list[str]:
    return [row["id"] for row in _rows_of(document)]


async def _seed(client: Client, agent: str, *exchanges: tuple[str, str]) -> list[int]:
    """Store those exchanges, one row per message, and answer with their ids."""
    written: list[int] = []
    for question, answer in exchanges:
        stored = await client.call_tool(
            "remember",
            {
                "agent": agent,
                "messages": [
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": answer},
                ],
            },
        )
        written.extend(stored.data["message_ids"])
    return written


# ── restore, save and the kind stamp ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_saved_exchange_joins_the_message_keep_list_and_restores() -> None:
    """Saving appends the rows' ids to the state; restore renders those rows."""
    async with Client(build_context(_config(), embedder=EMBEDDER)) as client:
        ids = await _seed(client, "jack", ("first", "one"), ("second", "two"))
        store = MessageStore(agent_dir("jack") / "messages.db")
        stored = store.context()
        assert stored == {"kept": ids}
        answer = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )
    data = answer.data
    assert data["state"] == stored
    assert [m["_mid"] for m in data["messages"][1:]] == [str(mid) for mid in ids]
    assert [row["message_id"] for row in data["rows"]] == ids
    assert data["messages"][1]["content"] == "first"
    assert data["messages"][1]["_at"] == data["rows"][0]["created_at"], (
        "restoring carries the row's created_at on the envelope as `_at`"
    )


@pytest.mark.asyncio
async def test_forget_clears_the_message_keep_list_and_keeps_every_message() -> None:
    """The reset's write half under this kind: fresh state, the log untouched."""
    async with Client(build_context(_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("one", "1"))
        forgotten = await client.call_tool("forget", {"agent": "jack"})
        restored = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM]}
        )
        listed = await client.call_tool(
            "message_list", {}, meta=conversation_meta("jack")
        )

    assert forgotten.data == {"forgotten": True}
    stored = MessageStore(agent_dir("jack") / "messages.db").context()
    assert stored == {"kept": []}
    assert restored.data["messages"] == [SYSTEM]
    assert restored.data["rows"] == []
    assert listed.data["total"] == 2, "the log keeps every message"


@pytest.mark.asyncio
async def test_a_restore_refuses_a_state_that_is_not_the_message_keep_list() -> None:
    """The removed dual-kind state is not read as anything; restore fails loud."""
    async with Client(build_context(_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("one", "1"))
    store = MessageStore(agent_dir("jack") / "messages.db")
    store.set_context({"kind": "dual_granularity", "state": {"message_ids": [1]}})

    async with Client(build_context(_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError, match="one object holding kept"):
            await client.call_tool("restore", {"agent": "jack", "messages": [SYSTEM]})


@pytest.mark.asyncio
async def test_a_remember_refuses_a_state_that_is_not_the_message_keep_list() -> None:
    """Saving against a state this kind cannot decode fails rather than guesses."""
    async with Client(build_context(_config(), embedder=EMBEDDER)) as client:
        await _seed(client, "jack", ("one", "1"))
    store = MessageStore(agent_dir("jack") / "messages.db")
    store.set_context({"kind": "dual_granularity", "state": {"message_ids": [1]}})
    async with Client(build_context(_config(), embedder=EMBEDDER)) as client:
        with pytest.raises(ToolError, match="one object holding kept"):
            await client.call_tool(
                "remember",
                {
                    "agent": "jack",
                    "messages": [
                        {"role": "user", "content": "two"},
                        {"role": "assistant", "content": "2"},
                    ],
                },
            )


# ── the rebuild pipeline ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rebuild_keeps_the_message_keep_list_and_drops_the_rest() -> None:
    ask = Replies('{"keep": ["3", "4"], "recall": {}}')
    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"), ("two", "2"))
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(
                        str(ids[0]),
                        "user",
                        "one",
                        _at="2026-12-29T10:00:00+08:00",
                    ),
                    _mid(
                        str(ids[1]),
                        "assistant",
                        "1",
                        _at="2026-12-29T10:00:00+08:00",
                    ),
                    _mid(
                        str(ids[2]),
                        "user",
                        "two",
                        _at="2026-12-29T10:00:00+08:00",
                    ),
                    _mid(
                        str(ids[3]),
                        "assistant",
                        "2",
                        _at="2026-12-29T10:00:00+08:00",
                    ),
                    {
                        "role": "user",
                        "content": "now",
                        "_at": "2026-12-30T20:06:21+08:00",
                    },
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 4000,
            },
        )
    data = answer.data
    assert data["state"]["kept"] == [ids[2], ids[3]]
    assert data["changed"] is True
    roles = [(m["role"], m.get("_mid")) for m in data["messages"]]
    assert roles == [
        ("system", None),
        ("user", str(ids[2])),
        ("assistant", str(ids[3])),
        ("user", None),
    ]
    assert data["messages"][-1]["content"] == "now", "the carried running tail survives"
    # Published: the restart replays the same keep-list.
    stored = MessageStore(agent_dir("jack") / "messages.db").context()
    assert stored == {"kept": [ids[2], ids[3]]}
    # The decision read the document, not the conversation array.
    document = ask.asked[0][-1]["content"]
    assert document.startswith("FIXED HEAD")
    assert "MESSAGES (one JSON object per line; use ids exactly as written)" in document
    assert f'"id": "{ids[0]}"' in document and '"id": "cur.0"' in document
    shown = {row["id"]: row for row in _rows_of(document)}
    assert shown[str(ids[0])]["at"] == "2026-12-29T10:00+08:00", (
        "a saved row renders the `_at` its envelope carries"
    )
    assert shown["cur.0"]["at"] == "2026-12-30T20:06+08:00", (
        "a running-run row carries the time its message was written"
    )
    assert "NOW: " in document, "the header says what time the decision is made"
    assert data["tokens"]


@pytest.mark.asyncio
async def test_the_document_renders_kind_from_the_message_not_the_stored_column() -> (
    None
):
    """The document is a rendering: its `kind` is classified from the message.

    The store's `kind` column is its own record — rendering does not read it.
    """
    ask = Replies('{"keep": [], "recall": {}}')
    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"))
        with sqlite3.connect(agent_dir("jack") / "messages.db") as connection:
            connection.execute(
                "UPDATE message SET kind = 'user' WHERE rowid = ?", (ids[0],)
            )
        await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "one"),
                    _mid(str(ids[1]), "assistant", "1"),
                    {
                        "role": "user",
                        "content": "now",
                        "_at": "2026-12-30T20:06:21+08:00",
                    },
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 4000,
            },
        )
    rows = {row["id"]: row for row in _rows_of(ask.asked[0][-1]["content"])}
    assert rows[str(ids[0])]["kind"] == "input", (
        "classified from the message, whatever the stored column says"
    )
    assert rows[str(ids[1])]["kind"] == "assistant"
    assert rows["cur.0"]["kind"] == "input"


@pytest.mark.asyncio
async def test_an_unknown_keep_id_is_ignored_and_fixed_rows_stay() -> None:
    ask = Replies('{"keep": ["4", "99"], "recall": {}}')
    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"), ("two", "2"))
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "one"),
                    _mid(str(ids[1]), "assistant", "1"),
                    _mid(str(ids[2]), "user", "two"),
                    _mid(str(ids[3]), "assistant", "2"),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 4000,
            },
        )
    assert answer.data["state"]["kept"] == [ids[3]], (
        "the one known id stays; the unknown id is ignored"
    )


@pytest.mark.asyncio
async def test_an_unreadable_keep_list_keeps_the_in_hand_rows() -> None:
    """A decision naming nothing shown leaves the context as it was."""
    ask = Replies('{"keep": ["nope"], "recall": {}}')
    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"))
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "one"),
                    _mid(str(ids[1]), "assistant", "1"),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 4000,
            },
        )
    data = answer.data
    assert data["state"]["kept"] == ids
    assert data["changed"] is False
    assert "named no message" in data["decision"]


@pytest.mark.asyncio
async def test_recall_adds_messages_and_the_screen_keeps_messages() -> None:
    """First keep -> recall -> screen over kept + recalled rows -> state."""
    first = Replies('{"keep": ["1", "2"], "recall": {"query": "trump"}}')
    screened = ScreenKeeper()
    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=first, screen=screened)
    ) as client:
        ids = await _seed(
            client, "jack", ("about trump", "1"), ("other", "2"), ("trump again", "3")
        )
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "about trump"),
                    _mid(str(ids[1]), "assistant", "1"),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": [ids[0], ids[1]]},
                "carried": 1,
                "prompt_window": 4000,
            },
        )
    data = answer.data
    assert data["state"]["kept"] == [ids[0], ids[1], ids[4]]
    assert data["recalled_messages"] == 1
    assert data["screen"] == ""
    assert any(m.get("_mid") == str(ids[4]) for m in data["messages"])


@pytest.mark.asyncio
async def test_a_damaged_recall_partner_refuses_the_rebuild() -> None:
    """**Half an exchange is not a context.**

    A recall finds the tool result and not its call; the partner joins the
    recalled rows so closure keeps the exchange whole.  A partner whose body
    cannot be read must not be dropped — that would hand the model a tool
    result with no call — so the damaged row reaches the strict read and the
    rebuild refuses, keeping the context in hand.
    """
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "echo", "arguments": "{}"},
    }
    ask = Replies('{"keep": [], "recall": {"query": "工具"}}')
    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        stored = await client.call_tool(
            "remember",
            {
                "agent": "jack",
                "messages": [
                    {"role": "assistant", "content": None, "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": "c1", "content": "工具 result"},
                ],
            },
        )
        call_id = stored.data["message_ids"][0]
        with sqlite3.connect(agent_dir("jack") / "messages.db") as connection:
            connection.execute(
                "UPDATE message SET message = ? WHERE rowid = ?",
                (
                    json.dumps({"role": "assistant", "tool_calls": [{"id": "c1"}]}),
                    call_id,
                ),
            )
        with pytest.raises(ToolError, match="cannot be read"):
            await client.call_tool(
                "rebuild",
                {
                    "agent": "jack",
                    "messages": [SYSTEM, {"role": "user", "content": "now"}],
                    "state": {"kept": []},
                    "carried": 1,
                    "prompt_window": 4000,
                },
            )


@pytest.mark.asyncio
async def test_screen_kept_counts_saved_messages_not_running_rows() -> None:
    """A screen that leaves cur.* out of its keep-list still keeps the saved ones."""

    async def ask(
        agent: str, subagent: str, model: str, messages: list[Any], *, usage: str = ""
    ) -> str:
        return json.dumps(
            {
                "keep": _shown_ids(messages[-1]["content"]),
                "recall": {"query": "trump"},
            }
        )

    async def screen_hist(
        agent: str, subagent: str, model: str, messages: list[Any]
    ) -> str:
        return json.dumps(
            {
                "keep": [
                    mid
                    for mid in _shown_ids(messages[-1]["content"])
                    if not mid.startswith(CURRENT_PREFIX)
                ]
            }
        )

    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=ask, screen=screen_hist)
    ) as client:
        ids = await _seed(
            client, "jack", ("about trump", "1"), ("other", "2"), ("trump again", "3")
        )
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "about trump"),
                    _mid(str(ids[1]), "assistant", "1"),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": [ids[0], ids[1]]},
                "carried": 1,
                "prompt_window": 4000,
            },
        )
    data = answer.data
    assert data["recalled_messages"] >= 1
    assert data["screen_kept"] == data["screen_offered"] > 0, (
        "the running row is carried, not counted in the screen"
    )
    assert set(data["state"]["kept"]) == {ids[0], ids[1], ids[4]}


@pytest.mark.asyncio
async def test_over_budget_messages_are_trimmed_earliest_first() -> None:
    """The message budget drops kept messages from the front, earliest first."""
    keep_everything = Replies()
    config = _config(window=2000, ceiling=0.04)
    async with Client(
        build_context(config, embedder=EMBEDDER, ask=keep_everything, screen=Screen())
    ) as client:
        ids = await _seed(
            client,
            "jack",
            ("first " * 20, "answer " * 20),
            ("second " * 20, "again " * 20),
        )
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "first " * 20),
                    _mid(str(ids[1]), "assistant", "answer " * 20),
                    _mid(str(ids[2]), "user", "second " * 20),
                    _mid(str(ids[3]), "assistant", "again " * 20),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 2000,
            },
        )
    data = answer.data
    kept = data["state"]["kept"]
    assert data["trimmed"] >= 1
    assert kept == [mid for mid in ids if mid in kept], "time order kept"
    assert kept[-1] == ids[-1], "the latest message survives"
    assert data["trimmed"] == len(ids) - len(kept)
    assert data["changed"] is True


@pytest.mark.asyncio
async def test_pages_union_their_keeps_across_the_in_hand_messages() -> None:
    """A tiny prompt window pages the rows; one call per page; the keeps union."""
    asked: list[list[Any]] = []

    async def ask(
        agent: str, subagent: str, model: str, messages: list[Any], *, usage: str = ""
    ) -> str:
        asked.append(messages)
        shown = _shown_ids(messages[-1]["content"])
        keep = [mid for mid in shown if mid not in ("2", "4")]
        return json.dumps({"keep": keep, "recall": {}})

    config = _config(
        window=800,
        decision_output=200,
    )
    async with Client(
        build_context(config, embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(
            client, "jack", ("one " * 100, "1 " * 100), ("two " * 100, "2 " * 100)
        )
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "one " * 100),
                    _mid(str(ids[1]), "assistant", "1 " * 100),
                    _mid(str(ids[2]), "user", "two " * 100),
                    _mid(str(ids[3]), "assistant", "2 " * 100),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 800,
            },
        )
    assert len(asked) >= 2, "the rows were paged"
    assert answer.data["state"]["kept"] == [ids[0], ids[2]], (
        "each page's keep applied; rows a page named to keep stay"
    )


@pytest.mark.asyncio
async def test_the_first_keep_pages_every_row_even_when_kept_rows_exceed_budget() -> (
    None
):
    """Both keeps page all rows under the decision input limit; the trim is the bound."""
    ask = Replies()
    config = _config(
        window=800,
        ceiling=0.1,
        decision_output=200,
    )
    async with Client(
        build_context(config, embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(
            client, "jack", ("one " * 100, "1 " * 100), ("two " * 100, "2 " * 100)
        )
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "one " * 100),
                    _mid(str(ids[1]), "assistant", "1 " * 100),
                    _mid(str(ids[2]), "user", "two " * 100),
                    _mid(str(ids[3]), "assistant", "2 " * 100),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 800,
            },
        )
    assert len(ask.asked) >= 2, (
        "the first page's kept rows spent the message budget, but paging "
        "continues under the decision input budget"
    )
    assert answer.data["state"]["kept"] == [4]
    assert answer.data["trimmed"] == 3


@pytest.mark.asyncio
async def test_the_screen_pages_keep_first_then_hit_rank_and_pages_all() -> None:
    """Screen pages: first-keep rows first, then recalled messages by hit rank."""

    async def ask(
        agent: str, subagent: str, model: str, messages: list[Any], *, usage: str = ""
    ) -> str:
        return json.dumps(
            {
                "keep": _shown_ids(messages[-1]["content"]),
                "recall": {"query": "trump"},
            }
        )

    screen = ScreenKeeper()
    config = _config(
        window=800,
        ceiling=0.3,
        decision_output=200,
    )
    async with Client(
        build_context(
            config,
            embedder=RankedEmbedder(),
            ask=ask,
            screen=screen,
        )
    ) as client:
        ids = await _seed(
            client,
            "jack",
            ("one " * 100, "1 " * 100),
            ("second trump " * 50, "second " * 100),
            ("top trump " * 50, "top " * 100),
        )
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "one " * 100),
                    _mid(str(ids[1]), "assistant", "1 " * 100),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": [ids[0], ids[1]]},
                "carried": 1,
                "prompt_window": 800,
            },
        )
    data = answer.data
    assert data["recalled_messages"] >= 2, (
        "recall carried the candidates; no budget cut before the screen"
    )
    assert len(screen.asked) >= 2, (
        "all merged rows are paged under the decision input budget"
    )
    shown = list(
        dict.fromkeys(
            mid for page in screen.asked for mid in _shown_ids(page[-1]["content"])
        )
    )
    assert shown[:3] == [str(ids[0]), str(ids[1]), "cur.0"], (
        "the first-keep rows lead, the running row included"
    )
    top = str(ids[4])
    second = str(ids[2])
    assert top in shown and second in shown, "both recalled hits reached the screen"
    assert shown.index(top) < shown.index(second), (
        "the hit-ranked message (ids[4], scoring top) comes before the lower hit"
    )
    kept = data["state"]["kept"]
    assert ids[4] in kept, "the budget trim kept the newer top-ranked message"
    assert data["trimmed"] >= 1


@pytest.mark.asyncio
async def test_the_decision_document_fits_the_decision_budget() -> None:
    """Each decision call's system + user document fits the prompt window."""

    seen: list[int] = []

    async def ask(
        agent: str, subagent: str, model: str, messages: list[Any], *, usage: str = ""
    ) -> str:
        doc = messages[-1]["content"]
        seen.append(estimate_text_tokens(doc))
        return '{"keep": [], "recall": {}}'

    async with Client(
        build_context(_config(window=600), embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(
            client,
            "jack",
            ("q " + "word " * 200, "a " + "word " * 200),
        )
        await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "q " + "word " * 200),
                    _mid(str(ids[1]), "assistant", "a " + "word " * 200),
                    {"role": "user", "content": "now"},
                ],
                "state": {"kept": list(ids)},
                "carried": 1,
                "prompt_window": 600,
            },
        )
    assert seen, "the document was decided over"
    assert max(seen) < 600


# ── the transient trim ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_trim_rpc_returns_the_new_hidden_ids_and_keeps_fixed_rows() -> None:
    # The selector keeps the running rows except cur.2 (the result); cur.1 (the
    # call) stays named, so the exchange stays whole.
    documents: list[str] = []

    async def selector(
        agent: str,
        subagent: str,
        model: str,
        messages: list[Any],
        selectable: list[str],
        *,
        usage: str = "",
    ) -> str:
        documents.append(messages[-1]["content"])
        rows = _rows_of(messages[-1]["content"])
        keep = [
            row["id"]
            for row in rows
            if row["id"].startswith(CURRENT_PREFIX) and row["id"] != "cur.2"
        ]
        return json.dumps({"keep": keep})

    async with Client(
        build_context(_config(), embedder=EMBEDDER, select=selector)
    ) as client:
        ids = await _seed(client, "jack", ("saved q", "saved a"))
        answer = await client.call_tool(
            "trim",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(
                        str(ids[0]),
                        "user",
                        "saved q",
                        _at="2026-12-29T10:00:00+08:00",
                    ),
                    _mid(
                        str(ids[1]),
                        "assistant",
                        "saved a",
                        _at="2026-12-29T10:00:00+08:00",
                    ),
                    {
                        "role": "user",
                        "content": "now",
                        "_at": "2026-12-30T20:06:21+08:00",
                    },
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "echo", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "c1", "content": "echoed"},
                    {"role": "assistant", "content": "done"},
                ],
                "state": {"kept": list(ids)},
                "hidden": [],
                "carried": 4,
                "prompt_window": 4000,
            },
        )
    data = answer.data
    assert data["dropped"] == [str(ids[0]), str(ids[1])], (
        "the half-named exchange stayed whole; the saved rows hid"
    )
    assert data["hidden"] == [str(ids[0]), str(ids[1])]
    assert data["seen"] == 6, "the 6 visible rows: 2 saved + 4 running"
    assert data["tokens"]
    shown = {row["id"]: row for row in _rows_of(documents[0])}
    assert shown[str(ids[0])]["at"] == "2026-12-29T10:00+08:00", (
        "a trim document renders the envelope's `_at` too"
    )
    assert shown["cur.0"]["at"] == "2026-12-30T20:06+08:00"
    assert "NOW: " in documents[0]


@pytest.mark.asyncio
async def test_the_trim_has_no_message_budget() -> None:
    """A tiny ceiling trims nothing: the view shrinks only by the decision's keep."""

    async def selector(
        agent: str,
        subagent: str,
        model: str,
        messages: list[Any],
        selectable: list[str],
        *,
        usage: str = "",
    ) -> str:
        return json.dumps({"keep": _shown_ids(messages[-1]["content"])})

    async with Client(
        build_context(_config(ceiling=0.001), embedder=EMBEDDER, select=selector)
    ) as client:
        ids = await _seed(
            client,
            "jack",
            ("saved question " * 10, "saved answer " * 10),
        )
        answer = await client.call_tool(
            "trim",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "saved question " * 10),
                    _mid(str(ids[1]), "assistant", "saved answer " * 10),
                    {"role": "user", "content": "now"},
                    {"role": "assistant", "content": "done"},
                ],
                "state": {"kept": list(ids)},
                "hidden": [],
                "carried": 2,
                "prompt_window": 4000,
            },
        )
    assert answer.data["dropped"] == []
    assert answer.data["hidden"] == []
    assert answer.data["seen"] == 4


@pytest.mark.asyncio
async def test_a_trim_decision_failure_keeps_the_view() -> None:
    async def down(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("the selector is down")

    async with Client(
        build_context(_config(), embedder=EMBEDDER, select=down)
    ) as client:
        await _seed(client, "jack", ("saved q", "saved a"))
        answer = await client.call_tool(
            "trim",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    {"role": "user", "content": "now"},
                    {"role": "assistant", "content": "done"},
                ],
                "state": {"kept": []},
                "hidden": [],
                "carried": 2,
                "prompt_window": 4000,
            },
        )
    assert answer.data["dropped"] == []
    assert "selector is down" in answer.data["decision"]


# ── the run, end to end ──────────────────────────────────────────────────────


def _agent_config(*, window: int = 4000, **changes: Any):
    config = _config(window=window, **changes)
    config = replace(
        config,
        mcp={"fake": ToolServerSettings(name="fake", command="in-memory")},
    )
    return with_tool_load(config, "fake__echo")


async def _run(
    cfg: Any,
    backend: FakeBackend,
    *,
    ask: Any,
    select: Any = None,
    screen: Any = None,
    on_progress: Any = None,
    prompt: str = "look something up",
    follow_up: str | None = None,
) -> Any:
    holder: dict[str, Any] = {}
    hub_client = Client(
        build_hub(
            cfg,
            transports=plugin_transports(
                cfg,
                {
                    "fake": lambda settings: upstream_server(),
                    "agent": lambda settings: holder["server"],
                },
            ),
            embedder=StubEmbedder(),
        )
    )
    context_client = Client(
        build_context(
            cfg, embedder=StubEmbedder(), ask=ask, select=select, screen=screen
        )
    )
    server = build_agent(
        cfg,
        backend=backend,
        context_client=context_client,
        hub_client=hub_client,
    )
    holder["server"] = server
    async with hub_client, context_client:
        await wait_until_settled(hub_client)
        async with Client(server) as client:
            answer = await client.call_tool(
                "send_message",
                {"agent": DEFAULT_AGENT, "prompt": prompt},
                progress_handler=on_progress,
            )
            if follow_up is not None:
                answer = await client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": follow_up},
                )
            return answer


@pytest.mark.asyncio
async def test_a_run_runs_on_message_granularity_and_its_view_has_no_ids(
    tmp_path, monkeypatch
) -> None:
    """The automatic select runs; the agent's messages carry no ids or notes."""
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = _agent_config()
    ask = Replies()
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="done", stop_reason="stop"))
    )
    answer = await _run(cfg, backend, ask=ask, screen=Screen())
    assert answer.data["text"] == "done"
    assert ask.asked, "the automatic _context_select asked the decision model"
    final = backend.calls[-1][0]
    for message in final:
        content = message.content
        text = content if isinstance(content, str) else json.dumps(content)
        assert "[MESSAGE:" not in text
    tool_names = {spec.name for spec in backend.calls[-1][1]}
    assert "_context_select" in tool_names
    assert "_context_trim" in tool_names
    assert "_context_rebuild" not in tool_names


@pytest.mark.asyncio
async def test_the_dead_end_regression_a_run_larger_than_the_window_is_reduced(
    tmp_path, monkeypatch
) -> None:
    """**One stored run larger than the prompt window is reduced and the next run runs.**

    The raw trajectory of the first run exceeds the window whole; a message-level
    keep drops its big tool exchange while keeping its input message, so the
    next run fits and its model call succeeds.  The saved rows keep every message
    the run ever had.
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    window = 800
    cfg = _agent_config(window=window)
    huge = "word " * 1200  # far past the window in tokens

    async def select_decides(
        agent: str, subagent: str, model: str, messages: list[Any], *, usage: str = ""
    ) -> str:
        document = messages[-1]["content"]
        rows = _rows_of(document)
        # Keep the input message and the running rows: the huge exchange and
        # the closing answer of the stored run go.
        keep = [
            row["id"]
            for row in rows
            if "look something up" in str(row.get("text") or "")
            or row["id"].startswith(CURRENT_PREFIX)
        ]
        return json.dumps({"keep": keep, "recall": {}})

    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                tool_calls=(
                    ToolCall(id="c1", name="fake__echo", arguments={"text": huge}),
                ),
                stop_reason="tool_calls",
            )
        ),
        ScriptedTurn(result=StreamChatResult(text="first done", stop_reason="stop")),
        ScriptedTurn(result=StreamChatResult(text="done", stop_reason="stop")),
    )
    answer = await _run(
        cfg, backend, ask=select_decides, screen=Screen(), follow_up="again"
    )
    assert answer.data["text"] == "done"

    # The first run's raw rows are larger than the window.
    connection = sqlite3.connect(agent_dir(DEFAULT_AGENT) / "messages.db")
    stored = [
        json.loads(row[0])
        for row in connection.execute("SELECT message FROM message ORDER BY rowid")
    ]
    connection.close()
    assert stored, "the runs were recorded"
    assert any(huge[:30] in str(message.get("content")) for message in stored), (
        "the big result is in the record"
    )
    assert (
        estimate_messages_tokens(
            [m for m in stored if huge[:30] in str(m.get("content"))]
        )
        > window
    ), "the premise: one stored result over the window"

    # The second run's first model request fits the prompt window: the
    # message-level keep dropped the big exchange and kept the input.
    assert len(backend.calls) == 3
    first_call = backend.calls[2][0]
    assert estimate_messages_tokens([m.to_record() for m in first_call]) <= window
    assert not any(
        m.role == "tool" and huge[:30] in str(m.content) for m in first_call
    ), "the big result was dropped from the view"
    assert any(
        isinstance(m.content, str) and "look something up" in m.content
        for m in first_call
    ), "the run's input message is kept"
    assert any(
        isinstance(m.content, str) and "again" in m.content for m in first_call
    ), "the new run's input is in the view"
    closing = stored[-1]
    assert closing["role"] == "tool" and closing["content"] == "done"


@pytest.mark.asyncio
async def test_a_rebuild_against_a_damaged_state_is_refused() -> None:
    """A state this kind cannot decode fails the rebuild as a tool error."""
    ask = Replies('{"keep": [], "recall": {}}')
    async with Client(
        build_context(_config(), embedder=EMBEDDER, ask=ask, screen=Screen())
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"))
        with pytest.raises(ToolError, match="one object holding kept"):
            await client.call_tool(
                "rebuild",
                {
                    "agent": "jack",
                    "messages": [
                        SYSTEM,
                        _mid(str(ids[0]), "user", "one"),
                        _mid(str(ids[1]), "assistant", "1"),
                        {"role": "user", "content": "now"},
                    ],
                    "state": {"message_ids": [ids[0]]},
                    "carried": 1,
                    "prompt_window": 4000,
                },
            )


@pytest.mark.asyncio
async def test_a_trim_page_failure_keeps_the_whole_view() -> None:
    """Two pages, a drop on the first and a failure on the second: no trim applies."""
    calls = 0

    async def selector(
        agent: str,
        subagent: str,
        model: str,
        messages: list[Any],
        selectable: list[str],
        *,
        usage: str = "",
    ) -> str:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("the selector is down")
        rows = _rows_of(messages[-1]["content"])
        return json.dumps(
            {"keep": [row["id"] for row in rows if row["role"] != "user"]}
        )

    n = 30
    config = _config(window=900, decision_output=100)
    async with Client(
        build_context(config, embedder=EMBEDDER, select=selector)
    ) as client:
        ids = await _seed(
            client,
            "jack",
            ("first q " * n, "first a " * n),
            ("second q " * n, "second a " * n),
        )
        answer = await client.call_tool(
            "trim",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "first q " * n),
                    _mid(str(ids[1]), "assistant", "first a " * n),
                    _mid(str(ids[2]), "user", "second q " * n),
                    _mid(str(ids[3]), "assistant", "second a " * n),
                    {"role": "user", "content": "now"},
                    {"role": "assistant", "content": "done"},
                ],
                "state": {"kept": list(ids)},
                "hidden": [],
                "carried": 2,
                "prompt_window": 900,
            },
        )
    assert calls >= 2, "the trim was paged"
    assert answer.data["dropped"] == [], "one failed page keeps the whole view"
    assert answer.data["hidden"] == []
    assert "selector is down" in answer.data["decision"]


@pytest.mark.asyncio
async def test_a_whitespace_query_leaves_a_time_anchor_in_force() -> None:
    ask = Replies('{"keep": [], "recall": {"query": "   ", "anchor": "newest"}}')
    async with Client(
        build_context(
            _config(recall_page_limit=1),
            embedder=EMBEDDER,
            ask=ask,
            screen=ScreenKeeper(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("first", "1"), ("second", "2"))
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [SYSTEM, {"role": "user", "content": "now"}],
                "state": {"kept": []},
                "carried": 1,
                "prompt_window": 4000,
            },
        )
    data = answer.data
    assert data["recalled_messages"] == 1
    assert data["state"]["kept"] == [ids[3]]


@pytest.mark.asyncio
async def test_the_frontier_kept_under_budget_is_never_trimmed_away() -> None:
    ask = Replies('{"keep": [], "recall": {}}')
    async with Client(
        build_context(
            _config(window=2000, ceiling=0.001),
            embedder=EMBEDDER,
            ask=ask,
            screen=Screen(),
        )
    ) as client:
        ids = await _seed(client, "jack", ("one", "1"))
        answer = await client.call_tool(
            "rebuild",
            {
                "agent": "jack",
                "messages": [
                    SYSTEM,
                    _mid(str(ids[0]), "user", "one"),
                    _mid(str(ids[1]), "assistant", "1"),
                ],
                "state": {"kept": list(ids)},
                "carried": 0,
                "prompt_window": 2000,
            },
        )
    data = answer.data
    assert data["state"]["kept"] == [ids[1]], "the fixed frontier stays"
    assert data["trimmed"] == 0


@pytest.mark.asyncio
async def test_the_parameterless_trim_tool_triggers_the_decision_in_its_body(
    tmp_path, monkeypatch
) -> None:
    """The model calls `_context_trim` with `{}`; the decision is asked inside."""
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = _agent_config(compact_at=0.0)
    events: list[Any] = []

    async def on_progress(progress: Any, total: Any, message: Any) -> None:
        event = decode(message or "")
        if event is not None:
            events.append(event)

    async def select_decides(
        agent: str,
        subagent: str,
        model: str,
        messages: list[Any],
        selectable: list[str],
        *,
        usage: str = "",
    ) -> str:
        rows = _rows_of(messages[-1]["content"])
        # Leave out the earlier echo exchange (its call and result); the newer
        # one and the running frontier stay.
        keep = [row["id"] for row in rows if "old" not in row["text"]]
        return json.dumps({"keep": keep})

    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                tool_calls=(
                    ToolCall(id="c1", name="fake__echo", arguments={"text": "old"}),
                ),
                stop_reason="tool_calls",
            )
        ),
        ScriptedTurn(
            result=StreamChatResult(
                tool_calls=(
                    ToolCall(id="c2", name="fake__echo", arguments={"text": "keep"}),
                ),
                stop_reason="tool_calls",
            )
        ),
        ScriptedTurn(
            result=StreamChatResult(
                tool_calls=(ToolCall(id="c3", name="_context_trim", arguments={}),),
                stop_reason="tool_calls",
            )
        ),
        ScriptedTurn(result=StreamChatResult(text="done", stop_reason="stop")),
    )
    answer = await _run(
        cfg, backend, ask=Replies("{}"), select=select_decides, on_progress=on_progress
    )
    assert answer.data["text"] == "done"
    compacted = [event for event in events if isinstance(event, ViewCompacted)]
    assert compacted, "the trim announced the hidden set"
    assert any(mid.startswith(CURRENT_PREFIX) for mid in compacted[-1].hidden)
    # The model's last call no longer carries the dropped result.
    final = backend.calls[-1][0]
    assert not any(m.role == "tool" and "old" in str(m.content) for m in final), (
        "the dropped result left the view"
    )
    assert any(m.role == "tool" and "keep" in str(m.content) for m in final)
