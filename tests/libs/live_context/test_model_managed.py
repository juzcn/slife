"""The `model_managed` kind: the agent owns its view, the harness owns the bound.

The registry, the settings and the state codec; the pure row arithmetic (live
ids, atoms, keep closure, the hard-bound drop rule); the agent-side tool bodies
(`_context_view` listing and setting the view, `_context_fit` over the bound)
driven against a real message store; and the store-side render/restore/trim and
offline replay.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slife.libs.agent.events import ContextRebuilt, ViewCompacted
from slife.libs.agent.loop import AutoCall
from slife.libs.agent.messages import Message, ToolCall
from slife.libs.agent.tokens import estimate_messages_tokens
from slife.libs.host.context_config import load_context_config
from slife.libs.live_context.contract import AgentContext, ToolRefusal
from slife.libs.live_context.kinds.model_managed import (
    MODEL_MANAGED,
    ModelManagedPolicy,
    ModelManagedSettings,
)
from slife.libs.live_context.kinds.model_managed.runtime import (
    MMState,
    ModelManagedRuntime,
)
from slife.libs.live_context.kinds.model_managed.view import (
    atoms,
    close_ids,
    fit_drops,
    rows_of,
    visible_rows,
)
from slife.libs.live_context.registry import (
    build_messages_policy,
    kind_runtime,
    kind_spec,
)
from slife.libs.store.db import MessageStore
from tests.fakes import StubEmbedder

pytestmark = pytest.mark.unit


def _runtime(**settings: Any) -> tuple[ModelManagedPolicy, ModelManagedRuntime]:
    policy = ModelManagedPolicy(settings=ModelManagedSettings(**settings))
    return policy, ModelManagedRuntime(policy)


class _Live:
    """The agent loop's surface the kind reads, with the events recorded."""

    def __init__(self, *, tools_tokens: int = 0) -> None:
        self.tokens = tools_tokens
        self.events: list[Any] = []
        self.declares_all = True

    def declares(self, name: str) -> bool:
        return self.declares_all

    def tools_tokens(self) -> int:
        return self.tokens

    def view_changed(self, event: Any) -> None:
        self.events.append(event)


class _Transport:
    """The context-plugin RPC seam, answered by the kind's own store side."""

    def __init__(
        self, runtime: ModelManagedRuntime, services: Any, store: MessageStore
    ) -> None:
        self.runtime = runtime
        self.services = services
        self.store = store
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def context_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "rebuild":
            return await self.runtime.store_rebuild(
                self.services,
                arguments["messages"],
                arguments["state"],
                arguments["carried"],
                arguments["publish"],
            )
        if name == "restore":
            return await self.runtime.store_restore(
                self.services, self.store.context(), arguments["messages"]
            )
        raise KeyError(name)


def _services(
    policy: ModelManagedPolicy, store: MessageStore, *, tracing: bool = False
) -> Any:
    async def trace(event: dict[str, Any]) -> None:
        return None

    return SimpleNamespace(
        policy=policy,
        store=store,
        agent="jack",
        subagent="",
        model="m",
        prompt_window=10_000,
        context_tokens=0,
        ask=None,
        select=None,
        screen=None,
        embedder=None,
        rerank=None,
        trace=trace,
        tracing=tracing,
        logger=logging.getLogger("test"),
    )


async def _saved(store: MessageStore, *messages: Message) -> list[Message]:
    """Save *messages* as rows and stamp each with its saved id as `mid`."""
    ids = await store.save_messages(
        messages=[message.to_wire() for message in messages],
        embedder=StubEmbedder(),
    )
    for message, mid in zip(messages, ids, strict=True):
        message.mid = str(mid)
    return list(messages)


def _context(
    policy: ModelManagedPolicy,
    runtime: ModelManagedRuntime,
    transport: _Transport,
    messages: list[Message],
    state: MMState,
    *,
    prompt_window: int = 10_000,
    live: _Live | None = None,
) -> AgentContext:
    return AgentContext(
        identity=("jack", ""),
        policy=policy,
        state=state,
        messages=messages,
        model="m",
        prompt_window=prompt_window,
        compact_at=0.9,
        context_tokens=0,
        live=live,
        transport=transport,
        logger=logging.getLogger("test"),
    )


# ── the registry, the policy and its settings ────────────────────────────────


def test_the_registry_builds_the_model_managed_kind_and_its_tools() -> None:
    policy = build_messages_policy(
        "model_managed", "model_managed", ModelManagedSettings()
    )
    assert isinstance(policy, ModelManagedPolicy)
    assert policy.kind == "model_managed"
    select, trim = policy.tools()
    assert (select.role, select.name) == ("select", "_context_view")
    assert (trim.role, trim.name) == ("trim", "_context_fit")
    assert set(select.schema["properties"]) == {"keep"}
    assert trim.schema == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    assert policy.required_tools() == ("_context_view", "_context_fit")
    assert policy.model_visible_tools() == ("_context_view", "_context_fit")
    assert policy.settings.keyword_weight == 1.0
    spec = kind_spec("model_managed")
    assert [field.key for field in spec.fields] == ["fit_at", "keyword_weight"]
    assert isinstance(spec.settings(), ModelManagedSettings)


def test_the_shipped_context_file_selects_model_managed_beside_message_granularity() -> (
    None
):
    shipped = Path(__file__).resolve().parents[3] / "context.yaml"
    loaded = load_context_config(shipped)
    assert loaded.messages_policy().kind == "model_managed"
    policy = loaded.messages_named("model_managed")
    assert policy.kind == "model_managed"
    assert policy.settings.fit_at == 0.9
    assert policy.settings.keyword_weight == 1.0
    granularity = loaded.messages_named("message_granularity")
    assert granularity.kind == "message_granularity"


def test_the_live_id_scheme_matches_the_shared_one() -> None:
    policy = ModelManagedPolicy()
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="saved", mid="7"),
        Message(role="user", content="now"),
    ]
    assert policy.live_id(messages, 0, 3) == ""
    assert policy.live_id(messages, 2, 3) == "7"
    assert policy.live_id(messages, 3, 3) == "cur.0"


# ── the state codec ───────────────────────────────────────────────────────────


def test_the_state_payload_is_the_shared_kept_list() -> None:
    runtime = kind_runtime(MODEL_MANAGED)
    state = runtime.fresh_state()
    runtime.on_run_saved(state, [4, 5, 6])
    assert runtime.encode_state(state) == {"kept": [4, 5, 6]}
    assert runtime.decode_state(runtime.encode_state(state)) == MMState(kept=[4, 5, 6])
    assert runtime.decode_state(None) == MMState()
    assert runtime.initial_state([3, 1, 3]).kept == [3, 1]
    state.hidden.add("cur.1")
    runtime.set_opening(state, 4)
    runtime.new_run(state)
    assert state.hidden == set(), "a new run's view starts whole"
    assert state.kept == [4, 5, 6]


@pytest.mark.parametrize(
    "damaged",
    [
        {"kept": "[1]"},
        {"kept": ["1"]},
        {"kept": ["cur.0"]},
        {"kept": [True]},
        {"kept": [-1]},
        {"kept": [1], "extra": 1},
        {"kind": "model_managed"},
        [1, 2],
    ],
)
def test_a_damaged_state_is_refused_rather_than_coerced(damaged: Any) -> None:
    with pytest.raises(ValueError, match="kept|state"):
        kind_runtime(MODEL_MANAGED).decode_state(damaged)


# ── the pure row arithmetic ───────────────────────────────────────────────────


def test_rows_names_the_exchange_atoms_and_the_hard_bound_rule() -> None:
    call = ToolCall(id="c1", name="echo", arguments={})
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="old saved", mid="1"),
        Message(role="assistant", content="older reply", mid="2"),
        Message(role="assistant", content=None, tool_calls=[call], mid="3"),
        Message(role="tool", content="result " * 50, tool_call_id="c1", mid="4"),
        Message(role="user", content="now"),
        Message(role="assistant", content="working"),
    ]
    opening = 6
    rows = rows_of(messages, opening)
    assert [row.id for row in rows] == ["1", "2", "3", "4", "cur.0", "cur.1"]
    assert [row.saved for row in rows] == [True, True, True, True, False, False]
    groups = [[row.id for row in group] for group in atoms(rows)]
    assert ["3", "4"] in groups, "an assistant call and its results are one atom"
    assert close_ids(rows, {"4"}) >= {"3", "4"}, "naming a result keeps its call"

    total = sum(row.tokens for row in rows)
    assert fit_drops(rows, budget=total) == []
    assert fit_drops(rows, budget=total - 1) == ["1"], "earliest atom first"
    tiny = fit_drops(rows, budget=0)
    assert tiny == ["1", "2", "3", "4", "cur.0"], "the frontier atom is never dropped"


def test_hidden_rows_are_visible_rows_minus_their_live_ids() -> None:
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="now"),
        Message(role="assistant", content="working"),
    ]
    rows = rows_of(messages, opening=2)
    assert [row.id for row in visible_rows(rows, {"cur.1"})] == ["cur.0"]


# ── the agent side: `_context_view` and `_context_fit` ───────────────────────


@pytest.mark.asyncio
async def test_context_view_lists_the_view_and_sets_it_with_whole_exchanges(
    tmp_path: Path,
) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    call = ToolCall(id="c1", name="echo", arguments={})
    saved = await _saved(
        store,
        Message(role="user", content="saved question"),
        Message(role="assistant", content="saved reply"),
        Message(role="assistant", content=None, tool_calls=[call]),
        Message(role="tool", content="echoed", tool_call_id="c1"),
    )
    ids = [int(message.mid) for message in saved]
    policy, runtime = _runtime()
    services = _services(policy, store)
    transport = _Transport(runtime, services, store)
    live = _Live()
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        *saved,
        Message(role="user", content="now"),
    ]
    state = MMState(kept=list(ids), run_opening=2 + len(saved))
    ctx = _context(policy, runtime, transport, messages, state, live=live)

    listing = await runtime.apply_tool(ctx, "_context_view", {"keep": None})
    assert f'"id": "{ids[0]}"' in listing
    assert '"id": "cur.0"' in listing
    assert "hard bound" in listing
    assert "prompt window 10,000" in listing
    assert "_context_view(keep=[...])" in listing

    report = await runtime.apply_tool(
        ctx, "_context_view", {"keep": [str(ids[3]), "cur.0"]}
    )
    assert ctx.state.kept == [ids[2], ids[3]], "the exchange stays whole"
    assert ctx.state.hidden == set()
    assert [message.mid for message in ctx.messages] == [
        "",
        "",
        str(ids[2]),
        str(ids[3]),
        "",
    ]
    assert "tool-exchange partner" in report
    assert "View: kept 2 saved and 1 running message(s)" in report
    assert any(isinstance(event, ContextRebuilt) for event in live.events)


@pytest.mark.asyncio
async def test_context_view_hides_a_running_message_from_this_runs_view(
    tmp_path: Path,
) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    saved = await _saved(store, Message(role="user", content="saved question"))
    ids = [int(message.mid) for message in saved]
    policy, runtime = _runtime()
    services = _services(policy, store)
    transport = _Transport(runtime, services, store)
    live = _Live()
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        *saved,
        Message(role="user", content="first"),  # cur.0
        Message(role="assistant", content="noise"),  # cur.1
        Message(role="assistant", content="working"),  # cur.2
    ]
    state = MMState(kept=list(ids), run_opening=2 + len(saved))
    ctx = _context(policy, runtime, transport, messages, state, live=live)

    report = await runtime.apply_tool(
        ctx, "_context_view", {"keep": [str(ids[0]), "cur.0", "cur.2"]}
    )
    assert ctx.state.kept == ids
    assert ctx.state.hidden == {"cur.1"}
    assert [
        message.content for message in runtime.present(ctx.messages, ctx.state)
    ] == [
        "sys",
        "protocol",
        "saved question",
        "first",
        "working",
    ]
    assert "hid 1 running message(s)" in report
    assert any(isinstance(event, ViewCompacted) for event in live.events)


@pytest.mark.asyncio
async def test_context_view_refuses_a_malformed_or_empty_keep_list(
    tmp_path: Path,
) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    policy, runtime = _runtime()
    services = _services(policy, store)
    transport = _Transport(runtime, services, store)
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="now"),
    ]
    ctx = _context(policy, runtime, transport, messages, MMState(run_opening=2))
    with pytest.raises(ToolRefusal, match="JSON array"):
        await runtime.apply_tool(ctx, "_context_view", {"keep": "12"})
    with pytest.raises(ToolRefusal, match="named no message"):
        await runtime.apply_tool(ctx, "_context_view", {"keep": ["nope"]})
    assert transport.calls == []


@pytest.mark.asyncio
async def test_the_auto_fit_fires_over_the_bound_and_drops_earliest_atoms(
    tmp_path: Path,
) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    saved = await _saved(
        store,
        Message(role="user", content="word " * 800),
        Message(role="assistant", content="word " * 800),
    )
    ids = [int(message.mid) for message in saved]
    policy, runtime = _runtime(fit_at=0.9)
    services = _services(policy, store)
    transport = _Transport(runtime, services, store)
    live = _Live()
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        *saved,
        Message(role="user", content="now"),  # cur.0
        Message(role="assistant", content="working"),  # cur.1
    ]
    state = MMState(kept=list(ids), run_opening=2 + len(saved))
    ctx = _context(
        policy, runtime, transport, messages, state, prompt_window=2000, live=live
    )

    call = await runtime.trim_call(ctx)
    assert call == AutoCall("_context_fit", arguments={})
    report = await runtime.apply_tool(ctx, "_context_fit", {})
    assert report.startswith("Fit:")
    assert ctx.state.kept == [ids[1]], "the earliest saved row left the view"
    assert [message.content for message in ctx.messages][-2:] == ["now", "working"]
    assert store.context() == {"kept": [ids[1]]}, "the fit published the reduced keep"
    assert ctx.state.fit_quiet == len(ctx.messages) + 2


@pytest.mark.asyncio
async def test_the_auto_fit_keeps_the_frontier_exchange_whole(tmp_path: Path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    policy, runtime = _runtime(fit_at=0.9)
    services = _services(policy, store)
    transport = _Transport(runtime, services, store)
    live = _Live()
    call = ToolCall(id="c1", name="echo", arguments={})
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="now"),  # cur.0
        Message(role="assistant", content="old " * 1000),  # cur.1
        Message(role="assistant", content=None, tool_calls=[call]),  # cur.2
        Message(role="tool", content="big result " * 60, tool_call_id="c1"),  # cur.3
    ]
    state = MMState(run_opening=2)
    ctx = _context(
        policy, runtime, transport, messages, state, prompt_window=1000, live=live
    )
    call_needed = await runtime.trim_call(ctx)
    assert call_needed is not None
    await runtime.apply_tool(ctx, "_context_fit", {})
    present_ids = [
        runtime.live_id(ctx.messages, index, ctx.state)
        for index in range(len(ctx.messages))
    ]
    # The frontier exchange (cur.2 call + cur.3 result) stays whole; the
    # earliest rows are hidden.
    assert {"cur.0", "cur.1"} <= ctx.state.hidden
    assert "cur.2" not in ctx.state.hidden and "cur.3" not in ctx.state.hidden
    assert set(present_ids) >= {"cur.2", "cur.3"}
    assert live.events and isinstance(live.events[-1], ViewCompacted)
    assert await runtime.trim_call(ctx) is None, (
        "the fit's own pair does not trigger another fit in the same boundary"
    )


@pytest.mark.asyncio
async def test_nothing_droppable_means_no_auto_fit(tmp_path: Path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    policy, runtime = _runtime(fit_at=0.001)
    services = _services(policy, store)
    transport = _Transport(runtime, services, store)
    live = _Live()
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="assistant", content="the only visible row " * 50),
    ]
    ctx = _context(
        policy,
        runtime,
        transport,
        messages,
        MMState(run_opening=2),
        prompt_window=1000,
        live=live,
    )
    assert await runtime.trim_call(ctx) is None, (
        "the frontier atom alone is not dropped"
    )
    assert await runtime.boundary_call(ctx) is None


@pytest.mark.asyncio
async def test_fixed_overhead_over_the_bound_means_no_auto_fit(tmp_path: Path) -> None:
    """The head and tool schemas alone over the bound is reported, never churned."""
    store = MessageStore(tmp_path / "jack.messages.db")
    policy, runtime = _runtime(fit_at=0.9)
    services = _services(policy, store)
    transport = _Transport(runtime, services, store)
    live = _Live(tools_tokens=5000)
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="old " * 200),  # cur.0
        Message(role="assistant", content="working"),  # cur.1
    ]
    ctx = _context(
        policy,
        runtime,
        transport,
        messages,
        MMState(run_opening=2),
        prompt_window=1000,
        live=live,
    )
    assert await runtime.trim_call(ctx) is None
    report = await runtime.apply_tool(ctx, "_context_fit", {})
    assert report.startswith("Over the hard bound")
    assert ctx.state.hidden == set(), "the view was left alone"
    assert transport.calls == []


# ── the store side: rebuild, restore, trim, replay ───────────────────────────


@pytest.mark.asyncio
async def test_store_rebuild_renders_the_requested_keep_with_exchange_partners(
    tmp_path: Path,
) -> None:
    from slife.libs.live_context.contract import context_messages

    store = MessageStore(tmp_path / "jack.messages.db")
    call = ToolCall(id="c1", name="echo", arguments={})
    saved = await _saved(
        store,
        Message(role="user", content="saved question"),
        Message(role="assistant", content=None, tool_calls=[call]),
        Message(role="tool", content="echoed", tool_call_id="c1"),
    )
    ids = [int(message.mid) for message in saved]
    policy, runtime = _runtime()
    services = _services(policy, store)
    head = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
    ]
    wire = context_messages([*head, *saved])
    payload = await runtime.store_rebuild(
        services,
        wire,
        {"kept": [ids[1]]},
        carried=0,
        publish=True,
    )
    assert payload["state"] == {"kept": [ids[1], ids[2]]}, "the result partner joins"
    assert payload["partners"] == [ids[2]]
    assert [m["_mid"] for m in payload["messages"][2:]] == [str(ids[1]), str(ids[2])]
    assert store.context() == {"kept": [ids[1], ids[2]]}
    assert payload["tokens"] == estimate_messages_tokens(payload["messages"])


@pytest.mark.asyncio
async def test_store_restore_replays_the_kept_rows_with_their_ids(
    tmp_path: Path,
) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    saved = await _saved(
        store,
        Message(role="user", content="saved question"),
        Message(role="assistant", content="saved reply"),
    )
    ids = [int(message.mid) for message in saved]
    store.set_context({"kept": [ids[1]]})
    policy, runtime = _runtime()
    services = _services(policy, store)
    head = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "protocol"},
    ]
    payload = await runtime.store_restore(services, store.context(), head)
    assert [m.get("_mid") for m in payload["messages"][2:]] == [str(ids[1])]
    assert payload["state"] == {"kept": [ids[1]]}


@pytest.mark.asyncio
async def test_store_trim_drops_whole_earliest_atoms_over_the_bound(
    tmp_path: Path,
) -> None:
    from slife.libs.live_context.contract import context_messages

    store = MessageStore(tmp_path / "jack.messages.db")
    saved = await _saved(
        store,
        Message(role="user", content="old saved " * 100),
        Message(role="assistant", content="old reply " * 100),
    )
    ids = [int(message.mid) for message in saved]
    policy, runtime = _runtime(fit_at=0.001)
    services = _services(policy, store)
    wire = context_messages([*saved, Message(role="user", content="now")])
    payload = await runtime.store_trim(
        services, wire, {"kept": list(ids)}, hidden=[], carried=1
    )
    assert payload["dropped"] == [str(ids[0]), str(ids[1])]
    assert payload["hidden"] == [str(ids[0]), str(ids[1])]
    assert payload["seen"] == 3


@pytest.mark.asyncio
async def test_replay_event_recomputes_the_rendered_tokens(tmp_path: Path) -> None:
    store = MessageStore(tmp_path / "jack.messages.db")
    saved = await _saved(
        store,
        Message(role="user", content="saved question"),
        Message(role="assistant", content="saved reply"),
    )
    ids = [int(message.mid) for message in saved]
    _, runtime = _runtime()
    event = {
        "prompt_window": 1000,
        "head_tokens": 10,
        "carried_tokens": 5,
        "base_cost": 15,
        "final": list(ids),
        "tokens": 123,
    }
    replayed = runtime.replay_event(event, store, relevant=[ids[0]])
    assert replayed["target"] == ids
    assert replayed["rendered_tokens"] == (
        estimate_messages_tokens(
            [
                {"role": "user", "content": "saved question"},
                {"role": "assistant", "content": "saved reply"},
            ]
        )
        + 15
    )
    assert replayed["matches_recorded"] is True
