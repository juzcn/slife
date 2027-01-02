"""The agent MCP server, which owns its loops.

Almost everything here runs over FastMCP's **in-memory transport**, which binds
no port and needs no LLM — `build_server(..., backend=...)` takes a scripted
backend, so the whole server including its streaming contract is exercised
without I/O.  That is why these are marked `unit` rather than `integration`:
they do not touch the network, and marking them otherwise would make `-m unit`
stop meaning "fast".

One test does bind a real socket, because the in-memory transport cannot prove
that progress notifications survive HTTP.  That one is `integration`.

The property under test throughout is that a loop **is** the conversation: a
message sent to it is answered in the context of everything said to it before,
and two loops on one server never see each other.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import socket
import sqlite3
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from fakes import (
    FakeBackend,
    ScriptedTurn,
    StubEmbedder,
    a_home,
    keep_the_context,
    plugin_transports,
    poll_until,
    text_turn,
    wait_until_settled,
    with_input,
    with_tool_load,
)
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent
from ruamel.yaml import YAML

import slife.helpers.timeouts as _T
from slife.libs.agent import attachments, plan
from slife.libs.agent.context import (
    RUN_PROMPT_PREFIX,
    run_failed_error,
    run_failed_note,
    run_interrupted_note,
    run_interrupted_reason,
)
from slife.libs.agent.events import (
    MessageCutIn,
    RunEvent,
    RunFinished,
    TextDelta,
    ToolApprovalRequested,
    ToolCallFinished,
    ToolsCounted,
    UsageReported,
    decode,
)
from slife.libs.agent.loop import DENIED
from slife.libs.agent.messages import StreamChatResult, ToolCall, Usage
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    INTERRUPTED,
)
from slife.libs.agent.watch import (
    Closed,
    RunStarted,
    Snapshot,
)
from slife.libs.agent.watch import (
    decode as decode_watch,
)
from slife.libs.harness.markers import strip as strip_marker
from slife.libs.host.config import (
    DEFAULT_AGENT,
    LOCAL_AGENT,
    A2ASettings,
    ModelSettings,
    OrganizationSettings,
    ProfileSettings,
    default_config,
)
from slife.libs.host.paths import agents_dir, subagent_dirs, subagent_file
from slife.libs.input.kinds.basic import BASIC
from slife.libs.live_context.kinds.message_granularity.tools import (
    CONTEXT_SELECT,
    CONTEXT_TRIM,
    EMPTY_SCHEMA,
)
from slife.libs.model.base import Chunk, Stream
from slife.libs.plugin.audience import (
    FOR_THE_MODEL,
    ROUND,
    conversation_key,
    conversation_meta,
)
from slife.libs.plugin.vocabulary import NOTHING_WAITING, PROVIDER_REFUSED
from slife.libs.store.db import MessageStore
from slife.plugins.agent.core import Conversations
from slife.plugins.agent.server import (
    ATTACH_IMAGE,
    SUBAGENT_CREATE,
    SUBAGENT_REMOVE,
    Pending,
    _remove_tree,
)
from slife.plugins.agent.server import (
    build_server as _build_server,
)

pytestmark = pytest.mark.unit


def tool_then_answer() -> FakeBackend:
    """One scripted run that calls a tool, then one that answers."""
    return FakeBackend(
        asks_for_a_tool(),
        ScriptedTurn(
            result=StreamChatResult(text="It is 42.", stop_reason="stop"),
            chunks=[Chunk(text="It is 42.")],
        ),
    )


def answering(text: str) -> FakeBackend:
    return FakeBackend(ScriptedTurn(result=StreamChatResult(text=text)))


def asks_for_a_tool(
    *,
    delay: float = 0.0,  # timeouts: the value this test is built around, not a budget
    usage: Usage | None = None,
) -> ScriptedTurn:  # timeouts: the value this test is built around, not a budget
    """The iteration that calls a tool — and so gives the run a second boundary.

    A run that answers in one iteration has no boundary after its first, which is
    why the cut-in needs this shape to be exercised at all.  The delay is what
    keeps the arrival *inside* the first iteration instead of racing the second: a
    test that submits while the stream is still coming is testing the boundary
    the feature is about.
    """
    return ScriptedTurn(
        result=StreamChatResult(
            text="checking",
            tool_calls=(ToolCall(id="c1", name="skill_list", arguments={}),),
            stop_reason="tool_calls",
            usage=usage or Usage(),
        ),
        chunks=[Chunk(text="checking")],
        delay=delay,
    )


@pytest_asyncio.fixture(loop_scope="function")
async def context():
    """A context store that actually answers, over the in-memory transport.

    Sending **cannot happen without it**: a store that is not there is a broken
    system rather than a degraded one, so `send_message` fails before anything is
    spent on a model call.  See
    `slife.libs.plugin.protocol.open_server`.

    The real server rather than a stub, so what these tests exercise is the
    plugin the agent server actually talks to — the one test that is *about*
    the failure passes its own config instead.
    """
    from slife.plugins.context.server import build_server as build_context

    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as client:
        yield client


@pytest_asyncio.fixture(loop_scope="function")
async def cabinet():
    """An in-memory cabinet, for the runs whose images are recorded.

    A run with an image in it keeps that image here (`record`), so a test
    that runs one needs the peer to answer.  Real and in-memory rather than a
    stub, for the hub fixture's reason: what the agent server makes is a call,
    and a stand-in answering a different shape would prove nothing about it.
    """
    from slife.plugins.cabinet.server import build_server as build_cabinet

    async with Client(
        build_cabinet(default_config(), embedder=StubEmbedder())
    ) as client:
        yield client


class _Binding:
    """One hub built around one server under test.

    **One hub per server, because the hub's `agent` upstream is a single
    server.**  A test that builds two servers in turn (a restarted process, a
    second agent) gets a hub for each: a shared hub would keep routing the
    harness tools to the first server.  The hub server and its client are
    built by a task of their own — the in-memory client's enter and exit belong
    to one task — once the server is attached.
    """

    def __init__(self, hub: _Hub) -> None:
        self._hub = hub
        self._server: FastMCP | None = None
        self._attached = asyncio.Event()
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._client: Client | None = None

    def attach(self, server: FastMCP) -> None:
        self._server = server
        self._attached.set()

    def start(self) -> None:
        self._task = asyncio.create_task(self._serve())

    async def _serve(self) -> None:
        from slife.plugins.toolhub.server import build_server as build_hub

        await self._attached.wait()
        config = self._hub.config if self._hub.config is not None else default_config()
        transports = plugin_transports(config)
        transports["agent"] = lambda _settings: self._server
        self._client = Client(
            build_hub(config, transports=transports, embedder=StubEmbedder())
        )
        await self._client.__aenter__()
        # The run's own list ask settles for only `ready.list_settle`; on a
        # slow runner every in-memory plugin can still be connecting then.
        # Wait for the hub here so the test starts from a settled catalogue.
        await wait_until_settled(self._client)
        self._ready.set()
        try:
            await self._stop.wait()
        finally:
            await self._client.__aexit__(None, None, None)

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, **kwargs: Any
    ) -> Any:
        await self._ready.wait()
        assert self._client is not None
        return await self._client.call_tool(name, arguments, **kwargs)

    async def close(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        if not self._ready.is_set():
            self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


class _Hub:
    """The `hub` fixture: the toolhub, built around the server a test builds.

    **The hub has to reach the agent server under test.**  The model's tool
    list comes from the hub, the harness tools (`_check_new_input`,
    `_check_new_answer`, `_context_select`, `_context_trim`) included, and the
    hub lists them by asking the *agent* plugin for its tools — so the agent
    upstream is the very server a test builds.  That server does not exist yet
    when the fixture starts, so this object stands in for the client: the
    module's `build_server` binds each server it builds to a hub of its own
    (`_Binding`), and hands that binding to the server in the fixture's place.
    A test's own `hub.call_tool(...)` reaches the most recently bound one.

    The real hub server over the in-memory transport, for the reason it always
    was: the tool names and schemas these tests see crossed a real MCP hop.
    """

    def __init__(self) -> None:
        self._bindings: list[_Binding] = []
        #: The config the hub runs on; a test selecting another input strategy
        #: sets it before it builds the agent server against this hub.
        self.config: Any = None

    def bind(self) -> _Binding:
        binding = _Binding(self)
        self._bindings.append(binding)
        binding.start()
        return binding

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, **kwargs: Any
    ) -> Any:
        assert self._bindings, "no agent server was built against this hub"
        return await self._bindings[-1].call_tool(name, arguments, **kwargs)

    async def close(self) -> None:
        for binding in self._bindings:
            await binding.close()


def build_server(*args: Any, **kwargs: Any) -> FastMCP:
    """The agent server, with a hub of its own bound to it.

    The fixture's `_Hub` is a stand-in until a test builds its agent server;
    this is the one place the two meet.  The hub sits on the `hub_client`
    keyword, or behind a wrapper of one (`FlakyHub`'s `.hub`), so the search
    follows it — and the server is handed a binding, not the shared stand-in,
    so that a test building two servers gives each its own hub.
    """
    hub_client = kwargs.get("hub_client")
    origin = hub_client
    while origin is not None and not isinstance(origin, _Hub):
        origin = getattr(origin, "hub", None)
    binding: _Binding | None = None
    if isinstance(origin, _Hub):
        binding = origin.bind()
        if isinstance(hub_client, _Hub):
            kwargs["hub_client"] = binding
        else:
            wrapped = copy.copy(hub_client)
            wrapped.hub = binding
            kwargs["hub_client"] = wrapped
    server = _build_server(*args, **kwargs)
    if binding is not None:
        binding.attach(server)
    return server


@pytest_asyncio.fixture(loop_scope="function")
async def hub():
    """A toolhub that actually answers, over the in-memory transport.

    A run cannot start without one, for the same reason it cannot start without
    the store — the model's tool list comes from here, our plugins included, so
    a missing hub is a broken system rather than a conversation with no tools.

    Its agent upstream is the server the test builds (`_Hub` says how), because
    the harness tools the loop's pairs name are listed by that server and their
    calls route back into it.  The other plugins are in-memory stand-ins, which
    keeps `skill_list` real without a port.
    """
    connected = _Hub()
    try:
        yield connected
    finally:
        await connected.close()


async def send(
    server: FastMCP,
    prompt: str,
    *,
    agent: str = DEFAULT_AGENT,
    subagent: str = "",
    channel: str = "tui",
    **arguments,
):
    """Say one thing to a conversation, naming it the way every server does.

    A fresh client each time, deliberately: the conversation lives in the
    *server*, so a test that reconnects is exercising the same thing a TUI does
    when it comes back — and one that reconnects by accident is not silently
    passing.
    """
    async with Client(server) as client:
        return await client.call_tool(
            "send_message",
            {
                "agent": agent,
                "subagent": subagent,
                "prompt": prompt,
                "channel": channel,
                **arguments,
            },
        )


async def reset(server: FastMCP, *, agent: str = DEFAULT_AGENT, subagent: str = ""):
    """Call `reset` the way a window's Ctrl+N does, and answer the tool result."""
    async with Client(server) as client:
        return await client.call_tool("reset", {"agent": agent, "subagent": subagent})


async def attach(
    server: FastMCP, sources: list[str], *, agent: str = DEFAULT_AGENT
) -> dict[str, Any]:
    """Call `attach_image` the way the run does, and answer its JSON.

    The caller's identity rides in `_meta`, exactly as it does when the loop
    makes the call on the model's behalf — and `.data`, because the shape is the
    subject here rather than the rendered text.
    """
    async with Client(server) as client:
        result = await client.call_tool(
            ATTACH_IMAGE, {"sources": sources}, meta=conversation_meta(agent)
        )
    return result.data


async def write_plan(
    server: FastMCP,
    items: list[dict[str, str]],
    *,
    agent: str = DEFAULT_AGENT,
    subagent: str = "",
) -> dict[str, Any]:
    """Call `plan_write` the way the model does, and answer its JSON.

    The caller's identity rides in `_meta`, exactly as it does when the loop
    makes the call on the model's behalf; a refusal raises out of `call_tool`,
    which is what the tests about a refused plan read.
    """
    async with Client(server) as client:
        result = await client.call_tool(
            plan.PLAN_WRITE,
            {"items": items},
            meta=conversation_meta(agent, subagent),
        )
    return result.data


async def wait_for_streams(
    backend: FakeBackend, wanted: int = 1, *, timeout: float = 60.0
) -> None:
    """Block until the backend has been asked for that many model streams.

    **Generous, and asserted rather than bounded-and-ignored.**  A run reaches
    the model only after the context has been restored and rebuilt, so a budget
    that was ample when the first thing a run did was call the model is no
    longer: a loop that merely gave up would cancel a run that had not begun,
    the cancel would be a no-op, and the failure would surface somewhere else
    entirely — `prompts_seen(backend, 1)` against a list with one entry, which
    says nothing about what actually went wrong.  A slow Windows CI worker
    shares its cores with three neighbours, and a run's opening restore and
    rebuild can take many seconds; the bound is sized for that, never spent on
    a run that reaches the model at once.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(backend.calls) >= wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"the model was asked for {len(backend.calls)} stream(s), not {wanted}"
    )


#: The opening user message's first words (`slife/libs/agent/templates/user.j2`).
OPENING = "This is a continuous conversation:"


def is_opening(m: Any) -> bool:
    """Whether *m* is the fixed opening user message of `user.j2`."""
    return (
        m.role == "user"
        and isinstance(m.content, str)
        and m.content.startswith(OPENING)
    )


def without_prompt(content: Any) -> Any:
    """One message's content with the per-run prompt lead taken off the front.

    `[RUN-PROMPT:{…}]` is added to the `_check_new_input` tool result when the
    input pair is written and removed before the run is saved, so a model call
    in between is its only reader.  Every assertion about what a run *said*
    strips it: the marker is the run's clock and plan, not its words, and
    leaving it in would make each expectation depend on the minute the test ran.

    A list's marker is its leading text part, which is the shape a message with
    an attachment has.
    """
    if isinstance(content, str):
        return strip_marker(content, RUN_PROMPT_PREFIX)
    if isinstance(content, list) and content and content[0].get("type") == "text":
        text = str(content[0].get("text", ""))
        stripped = strip_marker(text, RUN_PROMPT_PREFIX)
        if stripped != text:
            return (
                content[1:]
                if not stripped
                else [{**content[0], "text": stripped}, *content[1:]]
            )
    return content


def harness_call_of(message: Any) -> Any:
    """The harness call an assistant message carries, or `None`."""
    for call in message.tool_calls or ():
        if call.id.startswith("_harness_"):
            return call
    return None


def rendered(messages: list[Any]) -> list[str]:
    """A model request's messages as role-tagged text, the way a reader sees it.

    **The harness pairs are folded**: `_check_new_input`'s call half and its
    result are the person's message (`user:…`), and `_check_new_answer`'s pair
    is the answer (`assistant:…`) — what the conversation *is* to a reader,
    rather than the machinery's two-message spelling of it.  The system prompt
    and the fixed opening user message are dropped: they are the same on every
    call and have their own tests (`test_the_system_prompt_is_rendered_with_the_loops_own_agent_name`
    here, `test_prompt.py`'s opening-message tests).
    """
    calls: dict[str, Any] = {}
    out: list[str] = []
    for m in messages:
        if m.role == "system" or is_opening(m):
            continue
        if m.role == "assistant":
            for call in m.tool_calls or ():
                calls[call.id] = call
            wanted = harness_call_of(m)
            if wanted is not None:
                # The call half of a harness pair: its result carries the line.
                continue
            out.append(f"assistant:{without_prompt(m.content)}")
            continue
        if m.role == "tool":
            call = calls.get(m.tool_call_id or "")
            name = call.name if call is not None else ""
            if call is not None and call.id.startswith("_harness_"):
                if name == CHECK_NEW_INPUT:
                    out.append(f"user:{without_prompt(m.content)}")
                elif name == CHECK_NEW_ANSWER:
                    out.append(f"assistant:{m.content}")
                elif name in (CONTEXT_SELECT, CONTEXT_TRIM):
                    # The live-context policy's own machinery; its reports are
                    # `test_context_compact.py`'s subject.
                    continue
                else:
                    out.append(f"tool:{without_prompt(m.content)}")
            else:
                out.append(f"tool:{without_prompt(m.content)}")
            continue
        out.append(f"{m.role}:{without_prompt(m.content)}")
    return out


def prompts_seen(backend: FakeBackend, call: int = 0) -> list[str]:
    """What the model was sent on one of its calls, as role-tagged text."""
    return rendered(backend.calls[call][0])


def harness_results(messages: list[Any], name: str) -> list[str]:
    """The tool results of one harness tool's pairs, in order."""
    names: dict[str, str] = {}
    out: list[str] = []
    for m in messages:
        if m.role == "assistant":
            for call in m.tool_calls or ():
                names[call.id] = call.name
        elif m.role == "tool" and names.get(m.tool_call_id or "") == name:
            out.append(m.content)
    return out


def lead_facts(text: str) -> dict[str, Any]:
    """The `[RUN-PROMPT:{…}]` facts a tool result leads with."""
    end = text.index("] ")
    assert text.startswith(RUN_PROMPT_PREFIX)
    return json.loads(text[len(RUN_PROMPT_PREFIX) : end])


def stored(db: Path) -> list[dict[str, Any]]:
    """Every row of one message store, oldest first, as `{kind, message}`.

    `kind` is the derived class, read from the stored message (`message_kind`)
    — the schema keeps no `kind` column.
    """
    from slife.libs.store.db import message_kind

    with contextlib.closing(sqlite3.connect(db)) as connection:
        rows = connection.execute(
            "SELECT message FROM message ORDER BY rowid"
        ).fetchall()
    bodies = [json.loads(row[0]) for row in rows]
    return [{"kind": message_kind(body), "message": body} for body in bodies]


# --- the surface -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_server_exposes_its_own_tools(context, hub) -> None:
    """There is no `open_loop` because there is nothing to open.

    An id a server mints is an id a caller has to keep, and keeping it is where
    every lifetime problem starts.  A conversation is started by the first
    message that names it, so sending *is* opening — and what is left is one
    verb.

    `_check_new_input` and `_check_new_answer` are not verbs a caller has any
    use for: they are the names a message and a run's answer enter the context
    under — the *pairs* the harness writes into the conversation — and they are
    declared here because a pair has to name a tool the request carries.
    **`attach_image` is the same arrangement for the pictures of a message** —
    and it is the opposite kind of tool in one respect: the model calls it far
    more often than the harness does, because naming a file in prose is what
    most people write.

    **And the four `model_*` tools are this server's for the same reason they
    are marked for the model**: `default:` and `providers:` are what this
    process turns a conversation's model into, so the edit and the read that
    honours it are one process.  They are listed with the rest because a
    server's tool list is what it serves, not what it recommends.

    **`answer_approval` is the one entry here that a *client* calls rather than
    a model or the harness**: it is how the window answers an `_approve`
    request a run is parked on, and it is on this server because the waiting
    run is (`slife.libs.agent.loop`'s gate, SDD §7.7).

    **`check_async` and `cancel_async` are declared here even though the task
    table is this process's memory**, because the model must reach them and
    every model tool is a catalogue row: the hub asks this server for them, and
    `tool_schema.tool_load.autoload` keeps them loaded like any other.

    **`context_usage` is the read half of the compaction decision**, and it is
    here because the live view it measures is here: the model asks the run it
    is running how full it is, not the store's idea of the conversation.
    """
    async with Client(
        build_server(
            default_config(),
            context_client=context,
            hub_client=hub,
            backend=FakeBackend(),
        )
    ) as client:
        tools = await client.list_tools()
    # Sorted, because the order a server *lists* its tools in is its own
    # business — this is about which names it serves, and what they are.
    assert sorted(t.name for t in tools) == [
        "_check_new_answer",
        "_check_new_input",
        "_context_select",
        "_context_trim",
        "answer_approval",
        "answer_surface",
        "async_tasks",
        "attach_image",
        "cancel_async",
        "cancel_async_task",
        "check_async",
        "context_usage",
        "model_get",
        "model_list",
        "model_remove",
        "model_set",
        "model_switch",
        "plan_write",
        "reset",
        "send_message",
        "subagent_create",
        "subagent_remove",
        "subagents",
        "transcript",
        "watch",
    ]
    # The message-granularity kind's harness tools are parameterless: the
    # agent never sees or names a message id, and the decision model reads an
    # in-memory document inside the tool body.
    by_name = {tool.name: tool for tool in tools}
    assert by_name[CONTEXT_SELECT].input_schema == EMPTY_SCHEMA
    assert by_name[CONTEXT_TRIM].input_schema == EMPTY_SCHEMA
    assert by_name["_check_new_input"].input_schema["properties"] == {}
    assert by_name["_check_new_answer"].input_schema["properties"] == {}


@pytest.mark.asyncio
async def test_the_plan_schema_states_the_items_it_accepts(context, hub) -> None:
    """**The plan item's rules are the schema's**, not only the description's:
    the model sees the two fields, the four statuses and the caps where it
    writes the call."""
    async with Client(
        build_server(
            default_config(),
            context_client=context,
            hub_client=hub,
            backend=FakeBackend(),
        )
    ) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    items = tools["plan_write"].input_schema["properties"]["items"]
    assert items["maxItems"] == 24
    entry = items["items"]
    assert entry["additionalProperties"] is False
    assert entry["required"] == ["text", "status"]
    assert entry["properties"]["status"]["enum"] == [
        "pending",
        "active",
        "done",
        "blocked",
    ]
    assert entry["properties"]["text"]["maxLength"] == 200
    assert entry["properties"]["text"]["pattern"] == "^[^\\r\\n]+$"


@pytest.mark.asyncio
async def test_the_background_tools_are_ordinary_model_tools(context, hub) -> None:
    """**The task table is this process's, and the model still reaches it.**

    `check_async` and `cancel_async` are declared on this server rather than
    injected into the registry, so the hub catalogues them next to every other
    model tool and autoload keeps them loaded.  Their bodies still run here:
    a task id this process never issued is a refusal, not a transport fault.
    """
    async with Client(
        build_server(
            default_config(),
            context_client=context,
            hub_client=hub,
            backend=FakeBackend(),
        )
    ) as client:
        result = await client.call_tool(
            "check_async", {"task_id": "nosuch"}, raise_on_error=False
        )

    assert result.is_error
    assert "no async task 'nosuch'" in str(result.content)


@pytest.mark.asyncio
async def test_the_dashboard_manages_background_calls_through_the_agent_server(
    context, hub
) -> None:
    """The management pair the dashboard reads and cancels with.

    `async_tasks` lists one agent's calls across its conversations; the cancel
    goes through `cancel_async`'s own scope rule after looking the task up in
    that listing, so a running call is stopped and an unknown id is refused.
    """
    import slife.libs.harness.async_tasks as background
    from slife.libs.plugin.audience import conversation_key

    async def wait_forever() -> str:
        await asyncio.sleep(60)
        return ""

    async def quick() -> str:
        return ""

    handle = asyncio.create_task(wait_forever())
    finished = asyncio.create_task(quick())
    await finished
    background._tasks.clear()  # noqa: SLF001 - the registry is the thing under test
    background._tasks["t1"] = background.Task(  # noqa: SLF001
        handle=handle, call_id="c1", tool="slow", scope=conversation_key("jack")
    )
    background._tasks["t2"] = background.Task(  # noqa: SLF001
        handle=finished,
        call_id="c2",
        tool="fast",
        scope=conversation_key("jack", "scout"),
        status=background.FINISHED,
        delivered=True,
    )
    background._tasks["other"] = background.Task(  # noqa: SLF001
        handle=finished, call_id="c3", tool="elsewhere", scope=conversation_key("jill")
    )
    try:
        async with Client(
            build_server(
                default_config(),
                context_client=context,
                hub_client=hub,
                backend=FakeBackend(),
            )
        ) as client:
            listed = await client.call_tool("async_tasks", {"agent": "jack"})
            assert [row["task_id"] for row in listed.data["tasks"]] == ["t1", "t2"]
            assert listed.data["tasks"][0]["subagent"] == ""
            assert listed.data["tasks"][1]["subagent"] == "scout"

            cancelled = await client.call_tool(
                "cancel_async_task", {"agent": "jack", "task_id": "t1"}
            )
            assert cancelled.data["status"] == "cancelled"

            unknown = await client.call_tool(
                "cancel_async_task",
                {"agent": "jack", "task_id": "nosuch"},
                raise_on_error=False,
            )
            assert unknown.is_error
            assert "no async task 'nosuch'" in str(unknown.content)
    finally:
        handle.cancel()
        await asyncio.gather(handle, return_exceptions=True)
        background._tasks.clear()  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_new_conversation_is_built_from_the_config_as_it_is_now(
    context, hub
) -> None:
    """**The live half of the model config**: a conversation reads the config.

    `main` passes `load_cached`, so an edit — by the `model_*` tools or by hand —
    reaches the *next* conversation with no restart, while one already running
    keeps the model it started on.  The source is a seam here, so the test needs
    no file on disk: it answers one config and then another.
    """
    base = default_config()
    provider = base.providers["deepseek"]
    other = replace(
        base,
        providers={
            **base.providers,
            "deepseek": replace(
                provider,
                models={**provider.models, "other": ModelSettings(model="other")},
            ),
        },
        default="deepseek/other",
    )
    reads: list[int] = []

    def source():
        reads.append(1)
        return base if len(reads) == 1 else other

    server = build_server(
        base,
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("one"), text_turn("two"), text_turn("three")),
        source=source,
    )

    first = await send(server, "hello")
    assert first.data["model"] == "deepseek/deepseek-flash"
    again = await send(server, "again")
    assert again.data["model"] == "deepseek/deepseek-flash", "it keeps its model"

    elsewhere = await send(server, "hello", agent="elsewhere")
    assert elsewhere.data["model"] == "deepseek/other", "the next one reads again"
    assert reads, "the conversations read the config they started on"


@pytest.mark.asyncio
async def test_a_run_enters_as_two_harness_pairs(context, hub) -> None:
    """**Input and answer are harness tool pairs**, the message-granularity shape.

    A run does not write a `user` message and an `assistant` message: the input
    is the `_check_new_input` pair (the harness call, and the tool result
    carrying the words), and the answer is the `_check_new_answer` pair (the
    call carrying the model's reasoning, and the tool result carrying the
    answer text).  The list therefore always ends on a tool result, and the
    next run's input pair is a legal follow.

    The next call sees both pairs — the first run's pair without its prompt
    lead, which is stripped before the save — and the record keeps one row per
    message with the user's own words and the run's channel.
    """
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="first")),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    # Snapshotted when the call is made, not read out of `backend.calls`
    # afterwards: the live list is the loop's own, and the lead is stripped from
    # its tool result (in place) before the run is saved.
    as_sent: list[tuple[list[Any], list[str], list[str]]] = []
    inner = backend.stream

    def stream(messages, tools):
        as_sent.append(
            (
                list(messages),
                harness_results(messages, CHECK_NEW_INPUT),
                harness_results(messages, CHECK_NEW_ANSWER),
            )
        )
        return inner(messages, tools)

    backend.stream = stream  # type: ignore[method-assign]
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one", channel="tui")
    await send(server, "two", channel="tui")

    first, inputs, _answers = as_sent[0]
    # After the fixed head: the input pair, then the policy's own selection
    # pair — the harness calls it writes at the run's first boundary.
    assert is_opening(first[1])
    input_call, input_result = first[2], first[3]
    assert harness_call_of(input_call).name == CHECK_NEW_INPUT
    assert input_result.role == "tool"
    assert input_result.tool_call_id == input_call.tool_calls[0].id
    assert len(inputs) == 1 and inputs[0].startswith(RUN_PROMPT_PREFIX)
    assert without_prompt(inputs[0]) == "one"
    assert input_result.channel == "tui"
    assert harness_call_of(first[4]).name == CONTEXT_SELECT

    # The answer pair closes the run, and the next run's first call sees it.
    second, later_inputs, answers = as_sent[1]
    assert answers == ["first"]
    answer_call = next(
        m
        for m in second
        if m.role == "assistant"
        and (call := harness_call_of(m)) is not None
        and call.name == CHECK_NEW_ANSWER
    )
    answer_result = next(
        m
        for m in second
        if m.role == "tool" and m.tool_call_id == answer_call.tool_calls[0].id
    )
    assert answer_result.content == "first"
    assert not later_inputs[0].startswith(RUN_PROMPT_PREFIX), (
        "the first run's lead is stripped before the save"
    )
    assert later_inputs[1].startswith(RUN_PROMPT_PREFIX)

    # The second run sees the first exchange folded, and no lead on it.
    assert prompts_seen(backend, 0) == ["user:one"]
    assert prompts_seen(backend, 1) == [
        "user:one",
        "assistant:first",
        "user:two",
    ]

    # ...and the record keeps the user's own words and the answer, one row per
    # message.
    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    rows = answer.data["messages"]
    assert [r["message"]["content"] for r in rows if r["kind"] == "input"] == [
        "one",
        "two",
    ]
    assert [r["message"]["content"] for r in rows if r["kind"] == "answer"] == [
        "first",
        "second",
    ]
    assert [r["channel"] for r in rows if r["kind"] == "input"] == ["tui", "tui"]


@pytest.mark.asyncio
async def test_a_basic_input_run_writes_plain_user_and_assistant_messages(
    context, hub
) -> None:
    """**Under `basic` nothing is folded**: inputs are `user`, answers assistant.

    The conversation opens on the system prompt alone (no `user.j2` fixed
    message), each `send_message` lands as a `user` message with the per-run
    prompt lead and its channel, a run closes with the plain final `assistant`
    message, and neither `_check_new_input` nor `_check_new_answer` is served
    to the model or appears in the saved rows.  The live-context policy's own
    selection pair is still a harness pair — that is the policy's, not the
    input's.
    """
    config = with_input(default_config(), BASIC)
    hub.config = config
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="first")),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    as_sent: list[tuple[list[Any], list[str], list[Any]]] = []
    inner = backend.stream

    def stream(messages, tools):
        as_sent.append(
            (
                list(messages),
                [tool.name for tool in tools],
                [message.content for message in messages],
            )
        )
        return inner(messages, tools)

    backend.stream = stream  # type: ignore[method-assign]
    server = build_server(
        config, context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one", channel="tui")
    await send(server, "two", channel="tui")

    first, tools, texts = as_sent[0]
    # The system prompt, then the first input as a user message — no fixed
    # `user.j2` opening; the lead leads the message as sent and is stripped in
    # place before the save.
    assert [m.role for m in first[:2]] == ["system", "user"]
    assert not any(is_opening(m) for m in first), "no user.j2 opening under basic"
    assert str(texts[1]).startswith(RUN_PROMPT_PREFIX)
    assert without_prompt(texts[1]) == "one"
    assert first[1].channel == "tui"
    assert CHECK_NEW_INPUT not in tools and CHECK_NEW_ANSWER not in tools
    assert CONTEXT_SELECT in tools, "the live_context policy's own tool stays"
    # The live-context selection pair follows the input message.
    assert harness_call_of(first[2]).name == CONTEXT_SELECT

    # The second run's first call sees the plain assistant answer and the next
    # user message; no harness input/answer pair was ever written.
    second, _, _ = as_sent[1]
    assert all(
        not (
            harness_call_of(m)
            and harness_call_of(m).name in (CHECK_NEW_INPUT, CHECK_NEW_ANSWER)
        )
        for m in second
    )
    roles = [m.role for m in second]
    assert roles.count("user") == 2
    answer = next(m for m in second if m.role == "assistant" and m.content == "first")
    assert answer.tool_calls == []

    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    rows = answer.data["messages"]
    inputs = [r for r in rows if r["kind"] == "input"]
    answers = [r for r in rows if r["kind"] == "answer"]
    plain_answers = [r for r in rows if r["kind"] == "assistant"]
    assert [r["message"]["content"] for r in inputs] == ["one", "two"]
    assert [r["channel"] for r in inputs] == ["tui", "tui"]
    assert answers == [], "no `_check_new_answer` pair under basic"
    assert [r["message"]["content"] for r in plain_answers] == ["first", "second"]
    assert all(
        not str(r["message"].get("content") or "").startswith(RUN_PROMPT_PREFIX)
        for r in rows
    ), "the run lead is stripped before the save"


@pytest.mark.asyncio
async def test_a_messages_db_written_as_tool_pairs_restores_under_basic(
    context, hub
) -> None:
    """**The store is strategy-agnostic; a restart under `basic` adapts it.**

    A conversation run under `as_tool_pairs` stores each input and answer as a
    harness pair.  Restarted with `basic` selected over the same
    `messages.db`, the restored saved rows are rendered for the model as plain
    user/assistant messages — no `_check_new_input` / `_check_new_answer` call
    reaches the wire, and neither tool is declared — while the stored rows
    themselves stay exactly as they were written.
    """
    first = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("first")),
    )
    await send(first, "one", channel="tui")

    config = with_input(default_config(), BASIC)
    hub.config = config
    backend = FakeBackend(text_turn("second"))
    sent: list[tuple[list[Any], list[str], list[Any]]] = []
    inner = backend.stream

    def stream(messages, tools):
        sent.append(
            (
                list(messages),
                [tool.name for tool in tools],
                [message.content for message in messages],
            )
        )
        return inner(messages, tools)

    backend.stream = stream  # type: ignore[method-assign]
    second = build_server(
        config, context_client=context, hub_client=hub, backend=backend
    )
    await send(second, "two", channel="tui")

    messages, tools, contents = sent[0]
    called = [call.name for message in messages for call in message.tool_calls or ()]
    assert CHECK_NEW_INPUT not in called and CHECK_NEW_ANSWER not in called
    assert CHECK_NEW_INPUT not in tools and CHECK_NEW_ANSWER not in tools
    assert messages[0].role == "system"
    shown = list(zip(messages, contents, strict=True))
    assert "one" in [str(c) for m, c in shown if m.role == "user"]
    assert any(m.role == "assistant" and c == "first" for m, c in shown)
    assert any(
        m.role == "user"
        and str(c).startswith(RUN_PROMPT_PREFIX)
        and str(c).endswith("two")
        for m, c in shown
    )
    assert not any(
        m.role == "user" and isinstance(c, str) and c.startswith(OPENING)
        for m, c in shown
    ), "basic has no fixed user.j2 opening"

    # The stored rows are still the pairs as_tool_pairs wrote.
    async with Client(second) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    rows = answer.data["messages"]
    assert any(
        row["message"].get("role") == "tool"
        and str(row["message"].get("tool_call_id") or "").startswith(
            "_harness_check_new_input_"
        )
        and row["message"].get("content") == "one"
        for row in rows
    ), "the store keeps the rows as written; the adaptation is a projection"


@pytest.mark.asyncio
async def test_a_messages_db_written_as_basic_restores_under_as_tool_pairs(
    context, hub
) -> None:
    """**The other direction too**: `basic` rows are folded into pairs.

    A `basic` conversation stores plain `user`/`assistant` rows.  Restarted
    under `as_tool_pairs`, those rows are projected as harness pairs, leaving
    `user.j2` as the only `user` message and keeping both input/answer tools
    declared.
    """
    basic_config = with_input(default_config(), BASIC)
    hub.config = basic_config
    first = build_server(
        basic_config,
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("first")),
    )
    await send(first, "one", channel="tui")

    hub.config = None  # the second server runs the default as_tool_pairs config
    backend = FakeBackend(text_turn("second"))
    sent: list[tuple[list[Any], list[str], list[Any]]] = []
    inner = backend.stream

    def stream(messages, tools):
        sent.append(
            (
                list(messages),
                [tool.name for tool in tools],
                [message.content for message in messages],
            )
        )
        return inner(messages, tools)

    backend.stream = stream  # type: ignore[method-assign]
    second = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    await send(second, "two", channel="tui")

    messages, tools, contents = sent[0]
    called = [call.name for message in messages for call in message.tool_calls or ()]
    assert CHECK_NEW_INPUT in tools and CHECK_NEW_ANSWER in tools
    assert CHECK_NEW_INPUT in called and CHECK_NEW_ANSWER in called
    users = [c for m, c in zip(messages, contents, strict=True) if m.role == "user"]
    assert users and all(isinstance(c, str) and c.startswith(OPENING) for c in users), (
        "user.j2 is the only user message after the fold"
    )
    tool_texts = [
        str(c) for m, c in zip(messages, contents, strict=True) if m.role == "tool"
    ]
    assert "one" in tool_texts and "first" in tool_texts


@pytest.mark.asyncio
async def test_each_run_opens_with_its_own_clock_and_plan(context, hub) -> None:
    """**The prompt lead is for the run running, and the row never sees it.**

    `[RUN-PROMPT:{…}]` carries the clock and the plan.  It is added to the
    `_check_new_input` tool result when the input pair is written and removed
    before the run is saved, so the first call sees it on the current input,
    the next call sees the first run's input as the row holds it — the
    person's words only — and the stored rows hold no marker.  That is also
    what keeps it out of search, recall and the decision document.

    **No context figure**: the last measured call is the previous run's, and
    the selection changes the list before this run's first call.  The run's
    own estimate is `_context_select`'s report.
    """
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="first",
                usage=Usage(prompt_tokens=140_000, completion_tokens=127),
            )
        ),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    # **Copied at call time**, because the lead is removed from the live tool
    # result before the run is saved: a later read of `backend.calls` sees the
    # cleaned message, which is the row's shape and not what the model read.
    as_sent: list[list[str]] = []
    inner = backend.stream

    def stream(messages, tools):
        as_sent.append(harness_results(messages, CHECK_NEW_INPUT))
        return inner(messages, tools)

    backend.stream = stream  # type: ignore[method-assign]
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one")
    await send(server, "two")

    first = as_sent[0][0]
    assert first.startswith(RUN_PROMPT_PREFIX)
    facts = lead_facts(first)
    assert datetime.fromisoformat(facts["now"])  # a real clock reading
    assert "token-usage" not in facts, "the stale pre-rebuild figure is gone"
    assert without_prompt(first) == "one"

    previous, current = as_sent[1]
    assert RUN_PROMPT_PREFIX not in previous
    assert previous == "one"
    assert current.startswith(RUN_PROMPT_PREFIX)
    second = lead_facts(current)
    assert datetime.fromisoformat(second["now"])
    assert "token-usage" not in second
    assert without_prompt(current) == "two"

    # ...and the record holds no marker.
    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    stored = [
        row["message"]["content"]
        for row in answer.data["messages"]
        if row["kind"] == "input"
    ]
    assert stored == ["one", "two"]
    assert all(RUN_PROMPT_PREFIX not in text for text in stored)


@pytest.mark.asyncio
async def test_a_subagents_run_carries_its_own_channel_and_lead(context, hub) -> None:
    """The same pairs in the subagent's own store, with its own channel.

    A subagent owns its conversation, and its rows are written to its own
    store — the input pair's channel is the channel the message arrived on, and
    the prompt lead is stripped there as it is in its maker's.
    """
    base = default_config()
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="first")),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    as_sent: list[list[str]] = []
    raw: list[list[str]] = []
    inner = backend.stream

    def stream(messages, tools):
        as_sent.append(rendered(messages))
        raw.append(harness_results(messages, CHECK_NEW_INPUT))
        return inner(messages, tools)

    backend.stream = stream  # type: ignore[method-assign]
    server = build_server(base, context_client=context, hub_client=hub, backend=backend)
    inbound = f"{LOCAL_AGENT.channel}:{DEFAULT_AGENT}"

    await create_subagent(server, "researcher")
    await send(server, "one", subagent="researcher", channel=inbound)
    await send(server, "two", subagent="researcher", channel=inbound)

    # A subagent gets the same per-run prompt lead its maker does, and it is
    # gone from the run the next call sees.
    assert raw[0][0].startswith(RUN_PROMPT_PREFIX)
    assert RUN_PROMPT_PREFIX not in raw[1][0]
    assert as_sent[0] == ["user:one"]
    assert as_sent[1] == ["user:one", "assistant:first", "user:two"]

    async with Client(server) as client:
        answer = await client.call_tool(
            "transcript", {"agent": DEFAULT_AGENT, "subagent": "researcher"}
        )
    rows = answer.data["messages"]
    assert [r["message"]["content"] for r in rows if r["kind"] == "input"] == [
        "one",
        "two",
    ]
    assert [r["channel"] for r in rows if r["kind"] == "input"] == [inbound, inbound]


PLAN_ITEMS = [
    {"text": "read the config", "status": plan.DONE},
    {"text": "write the tool", "status": plan.ACTIVE},
    {"text": "run the tests", "status": plan.PENDING},
]


@pytest.mark.asyncio
async def test_a_plan_is_replayed_at_the_start_of_every_run_and_never_stored(
    context, hub
) -> None:
    """**The plan is the half of the prompt the selection cannot decide.**

    It rides `[RUN-PROMPT:{…}]`, which is added to the input tool result when
    the pair is written and stripped before the save — so the model reads it on
    every run, the row keeps the person's words only, and nothing about it
    depends on whether the run that wrote it is still in the context.
    """
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="first")),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    # Snapshotted at call time, because the lead is removed before the save:
    # a later read of `backend.calls` sees the cleaned message.
    as_sent: list[list[str]] = []
    inner = backend.stream

    def stream(messages, tools):
        as_sent.append(harness_results(messages, CHECK_NEW_INPUT))
        return inner(messages, tools)

    backend.stream = stream  # type: ignore[method-assign]
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    written = await write_plan(server, PLAN_ITEMS)
    assert written["done"] == 1
    assert written["total"] == len(PLAN_ITEMS)

    await send(server, "one")
    await send(server, "two")

    for call, words in ((as_sent[0], "one"), (as_sent[1], "two")):
        current = call[-1]
        facts = lead_facts(current)
        assert facts["plan"] == PLAN_ITEMS
        assert without_prompt(current) == words
    assert RUN_PROMPT_PREFIX not in as_sent[1][0], "the first run's lead is gone"

    # The stored row is the person's words; the plan is the conversation's own
    # file, answered beside the messages the window opens with.
    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    assert answer.data["plan"] == PLAN_ITEMS
    stored = [
        row["message"]["content"]
        for row in answer.data["messages"]
        if row["kind"] == "input"
    ]
    assert stored == ["one", "two"]


@pytest.mark.asyncio
async def test_a_refused_plan_leaves_the_previous_one_standing(context, hub) -> None:
    """A tool that says no must not change the file it was asked to replace."""
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(),
    )
    await write_plan(server, PLAN_ITEMS)

    with pytest.raises(ToolError, match="status"):
        await write_plan(server, [{"text": "one", "status": "doing"}])

    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    assert answer.data["plan"] == PLAN_ITEMS


@pytest.mark.asyncio
async def test_a_plan_without_a_conversation_is_refused(context, hub) -> None:
    """The shared process cannot guess whose plan a call means."""
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(),
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="did not say"):
            await client.call_tool(plan.PLAN_WRITE, {"items": []})


@pytest.mark.asyncio
async def test_a_window_can_read_the_conversation_it_left(context, hub) -> None:
    """What a terminal asks for when it opens, and the answer it needs.

    The *context* is restored by the run path; this is the other reader of the
    same stored rows — the screen, which draws the message rows the
    conversation's context is made of, oldest first.

    A read, and provably one: the run ran before it, and nothing about the
    answer moved.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=answering("42"),
    )
    await send(server, "what is 6*7?")

    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
        # ...and again, to prove it is a read rather than something that
        # consumed what it answered with.
        again = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})

    rows = answer.data["messages"]
    # The input pair, the selection pair, then the answer pair — one row per
    # message.
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "result",
        "tool_call",
        "answer",
    ]
    assert rows[1]["message"]["role"] == "tool"
    assert rows[1]["message"]["content"] == "what is 6*7?"
    assert rows[1]["created_at"], "a row that cannot say when it happened"
    assert all(
        not key.startswith("_") and key not in ("channel", "at", "kind")
        for row in rows
        for key in row["message"]
    ), "the stored body is the native LLM message; derived data is in the columns"
    assert rows[-1]["message"]["content"] == "42"
    assert again.data["messages"] == rows


@pytest.mark.asyncio
async def test_a_window_that_has_never_run_reads_nothing(context, hub) -> None:
    """Not an error, and not a heading: a new name has no past."""
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": "nobody"})

    assert answer.data["messages"] == []


class UnreadableStore:
    """A context plugin answering with the shapes this build refuses.

    The kind's `restore` and this server's `transcript` read the store's
    answers as things they must be able to trust, and a store this build
    started never returns one it cannot read — so a test of the refusals hands
    in the shape a *daemon from another build* does, by name.
    """

    def __init__(self, **answers: dict[str, Any]) -> None:
        self.answers = answers

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        if name in self.answers:
            return SimpleNamespace(data=self.answers[name])
        if name == "remember":
            # The unreadable answer is the restore's; the run's own note still
            # saves, so the refusal the caller reads is the one under test.
            count = len((arguments or {}).get("messages") or [])
            return SimpleNamespace(data={"message_ids": list(range(1, count + 1))})
        raise ToolError(f"the stub store has no answer for {name!r}")


@pytest.mark.asyncio
async def test_a_store_answer_without_a_message_list_is_refused_rather_than_adopted(
    hub,
) -> None:
    """An answer carrying no readable message list is refused, not adopted.

    Reading it as "no history" would leave the loop and the store disagreeing
    about what the context was from that point on, and the next write would
    persist the wrong list (SDD Appendix C: a value that cannot be read is not
    a value that is absent).
    """
    store = UnreadableStore(restore={"state": {"kept": []}, "rows": []})
    server = build_server(
        default_config(), context_client=store, hub_client=hub, backend=FakeBackend()
    )

    with pytest.raises(ToolError, match="message list"):
        await send(server, "hi", agent="jack")


@pytest.mark.asyncio
async def test_a_store_answer_without_a_live_state_is_refused_rather_than_adopted(
    hub,
) -> None:
    """The live state is half the answer, and a missing one is not an empty one."""
    store = UnreadableStore(restore={"messages": [], "rows": []})
    server = build_server(
        default_config(), context_client=store, hub_client=hub, backend=FakeBackend()
    )

    with pytest.raises(ToolError, match="live state"):
        await send(server, "hi", agent="jack")


@pytest.mark.asyncio
async def test_a_transcript_read_of_unreadable_rows_is_refused(hub) -> None:
    """A `rows` that is not a list became `[]`.

    A context plugin answering with a shape this build cannot read drew an empty
    conversation on a screen and said nothing — the same deformation the
    restore path refuses, one reader over.  The shape is named and the caller is
    pointed at `slife down`.
    """
    store = UnreadableStore(
        restore={"messages": [], "state": {"kept": []}, "rows": "not a list"}
    )
    server = build_server(
        default_config(), context_client=store, hub_client=hub, backend=FakeBackend()
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="message list"):
            await client.call_tool("transcript", {"agent": "jack"})


@pytest.mark.asyncio
async def test_a_run_returns_the_final_text(context, hub) -> None:
    """The result, and this call is the *no-token* case of it.

    `send` passes no progress handler, so this is also the half of the contract
    that a non-streaming client depends on: `send_message`'s progress reports are
    a silent no-op without a token, and the answer arrives anyway.  Together
    with `test_events_arrive_as_progress_notifications`, which sends *with* a
    handler and reads the events out, this covers both halves of the contract.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=tool_then_answer(),
    )
    result = await send(server, "what is 6*7?")
    assert result.data["text"] == "It is 42."


@pytest.mark.asyncio
async def test_a_run_leaves_one_line_saying_what_it_cost(
    context, hub, caplog: pytest.LogCaptureFixture
) -> None:
    """**The operator's index into a conversation.**

    Each ending — success, failure or cancellation — gets one line with the
    facts a reader needs to find the message rows and the calls, so the logs
    have run boundaries with a model call, a stored run and a tool call all
    indexed to the same run.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=tool_then_answer(),
    )
    with caplog.at_level("INFO", logger="slife.plugins.agent.core"):
        await send(server, "what is 6*7?")

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("run_done ")
    ]
    assert len(lines) == 1, caplog.text
    line = lines[0]
    assert f"agent={DEFAULT_AGENT}" in line
    assert "last_message=" in line, "an id is written when the record landed"
    assert "stop=stop" in line
    assert "iterations=2" in line
    assert "elapsed=" in line


@pytest.mark.asyncio
async def test_every_run_has_its_own_token(
    context, hub, caplog: pytest.LogCaptureFixture
) -> None:
    """**The value that joins one run's lines across processes.**

    The stored id is a rowid: it exists only once the row lands, and a cancelled
    run that produced no messages never gets one.  The token is minted before
    the run's first step and travels in every hop's `_meta`, so the context
    store's and the model backend's lines can be read as this run's.  Two runs
    of one conversation therefore must not share a token.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("one"), text_turn("two")),
    )
    with caplog.at_level("INFO", logger="slife.plugins.agent.core"):
        await send(server, "one")
        await send(server, "two")

    tokens = [
        record_.getMessage().split("token=")[1].split()[0]
        for record_ in caplog.records
        if record_.getMessage().startswith("run_done ")
    ]
    assert len(tokens) == 2, caplog.text
    assert tokens[0] != tokens[1], "two runs, two tokens"
    assert all(len(token) == 32 for token in tokens), tokens


@pytest.mark.asyncio
async def test_a_tool_call_is_logged_when_it_succeeds(
    context, hub, caplog: pytest.LogCaptureFixture
) -> None:
    """A successful call leaves a trace too.

    The line names the tool and its duration, so "what did this run actually
    do" has an answer in the log; the arguments stay out of it.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=tool_then_answer(),
    )
    with caplog.at_level("INFO", logger="slife.libs.agent.loop"):
        await send(server, "what is 6*7?")

    said = [record.getMessage() for record in caplog.records]
    assert any(message.startswith("tool_call name=skill_list ") for message in said), (
        caplog.text
    )


@pytest.mark.asyncio
async def test_a_run_reports_its_shape(context, hub) -> None:
    """What a caller needs to render and to bill — and no history.

    `new_messages` is deliberately absent: the loop owns the conversation, so the
    caller does not get a copy back.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=tool_then_answer(),
    )
    result = await send(server, "what is 6*7?")

    assert result.data["iterations"] == 2
    assert result.data["stop_reason"] == "stop"
    assert "usage" in result.data
    assert "new_messages" not in result.data


@pytest.mark.asyncio
async def test_a_run_says_what_answered(context, hub) -> None:
    """A bare provider or an empty reference does not reveal the model."""
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=answering("ok"),
    )
    result = await send(server, "hi", agent="jack")
    assert result.data["model"] == default_config().default


# --- a loop is the conversation ---------------------------------------------


@pytest.mark.asyncio
async def test_a_loop_remembers_what_was_said_to_it(context, hub) -> None:
    """The loop owns the history, not the caller.

    Two messages on one loop, and the second model call sees the first exchange.
    A stateless server would show the second call only its own prompt, because
    the caller would have to send the history back.
    """
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="first")),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one")
    await send(server, "two")

    assert prompts_seen(backend, 0) == ["user:one"]
    assert prompts_seen(backend, 1) == [
        "user:one",
        "assistant:first",
        "user:two",
    ]


@pytest.mark.asyncio
async def test_one_server_serves_two_loops_without_mixing_them(context, hub) -> None:
    """Two loops, two agents, one agent server, no cross-talk.

    Asserted concurrently on purpose — sequentially it would pass even if the
    loops were the same one, because the second run would simply run after the
    first.  This is the property that lets one agent server serve every
    instance: two agents share a process without sharing their history.
    """

    class EchoBackend:
        """Answers with the prompt it was given, so mixing is detectable."""

        name = "echo"

        def stream(self, messages, tools):
            # The run's prompt lead is not part of what this test is echoing:
            # it is about a prompt reaching the right loop, and the clock would
            # make every reply differ for a reason that is not mixing.
            prompt = without_prompt(harness_results(messages, CHECK_NEW_INPUT)[-1])

            async def chunks():
                yield Chunk(text=f"reply to {prompt}")

            async def result():
                return StreamChatResult(text=f"reply to {prompt}")

            return Stream(chunks=chunks(), result=result())

    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=EchoBackend()
    )
    async with Client(server) as first, Client(server) as second:
        one, two = await asyncio.gather(
            first.call_tool(
                "send_message",
                {"agent": "jack", "prompt": "alpha", "channel": "tui"},
            ),
            second.call_tool(
                "send_message",
                {"agent": "jill", "prompt": "beta", "channel": "tui"},
            ),
        )

    assert one.data["text"] == "reply to alpha"
    assert two.data["text"] == "reply to beta"
    # ...and neither answer contains the other's prompt.
    assert "beta" not in one.data["text"]
    assert "alpha" not in two.data["text"]


@pytest.mark.asyncio
async def test_a_subagent_is_a_conversation_of_its_own(context, hub) -> None:
    """The second half of the id separates conversations, not just agents.

    Two clients that differ only in `subagent` must not see each other.  That is
    what lets a worker be a worker, and it falls out of the key rather than out
    of a rule somebody has to remember to apply.
    """
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="main")),
        ScriptedTurn(result=StreamChatResult(text="worker")),
        ScriptedTurn(result=StreamChatResult(text="main again")),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one", agent="jack")
    await create_subagent(server, "helper", agent="jack")
    await send(server, "two", agent="jack", subagent="helper")

    # The worker was not told what the agent's own conversation said...
    assert prompts_seen(backend, 1) == ["user:two"]
    # ...nor the other way round, on the agent's next run.
    await send(server, "three", agent="jack")
    assert prompts_seen(backend, 2) == [
        "user:one",
        "assistant:main",
        "user:three",
    ]


# --- an unknown loop ---------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_starts_the_conversation_over(context, hub) -> None:
    """`Ctrl+N`'s server half: the next message starts from the system prompt alone.

    Idempotent, because a caller that had nothing to forget is already in the
    state it asked for — and a second reset of an idle conversation is not an
    error.
    """
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="first")),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one")
    assert (await reset(server)).data["reset"]
    assert not (await reset(server)).data["reset"]

    await send(server, "two")
    # The new conversation opened with its system prompt and nothing else.
    assert prompts_seen(backend, 1) == ["user:two"]


@pytest.mark.asyncio
async def test_reset_clears_a_stored_context_the_server_is_not_holding(
    context, hub
) -> None:
    """A reset after a restart or an idle sweep clears the *stored* context too.

    Dropping the in-memory loop alone would not clear the conversation: the
    next message under the key restores what the store holds.  The rows stay
    in the log, so `message_list` still finds them.
    """
    first = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("first")),
    )
    await send(first, "one")

    # A second server over the same store: it holds no loop for the key, as a
    # process that restarted or reaped it does not.
    backend = FakeBackend(text_turn("second"))
    second = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    assert not (await reset(second)).data["reset"]

    await send(second, "two")
    assert prompts_seen(backend, 0) == ["user:two"]

    listed = await context.call_tool(
        "message_list", {}, meta=conversation_meta(DEFAULT_AGENT)
    )
    assert listed.data["total"] == 12, "the log keeps the rows reset dropped"


@pytest.mark.asyncio
async def test_reset_removes_the_plan_with_the_conversation(context, hub) -> None:
    """The plan is conversation state, not part of the log a reset keeps."""
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(),
    )
    await write_plan(server, PLAN_ITEMS)

    await reset(server)

    assert plan.read(DEFAULT_AGENT, "") == []


@pytest.mark.asyncio
async def test_reset_refuses_while_a_run_still_holds_the_conversation(
    context, hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reset that cannot happen is refused, not half-applied.

    The wait is bounded: a run still going is the server saying no, and the
    conversation (and its stored context) is left exactly as it was.
    """
    monkeypatch.setattr(_T.timeouts.grace, "run", 0.05)
    backend = FakeBackend(
        text_turn(
            "slow",
            chunks=["s", "l", "o", "w"],
            delay=0.2,  # timeouts: the value this test is built around, not a budget
        )
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    running = asyncio.create_task(send(server, "one"))
    await wait_for_streams(backend, 1)

    with pytest.raises(ToolError, match="still running; wait for it"):
        await reset(server)

    await running
    stored = await context.call_tool(
        "restore",
        {"agent": DEFAULT_AGENT, "messages": []},
    )
    assert [row["message_id"] for row in stored.data["rows"]] == [1, 2, 3, 4, 5, 6]


@pytest.mark.asyncio
async def test_reset_right_after_a_cancelled_run_starts_the_next_one_clean(
    context, hub
) -> None:
    """`Ctrl+N` cancels the run and resets at once, which must not resurrect it.

    A cancelled run's record is written when it settles, and the reset waits
    for the loop to go idle first, so the next message cannot restore the run
    it ended.
    """
    backend = FakeBackend(
        text_turn(
            "slow",
            chunks=["s", "l", "o", "w"],
            delay=0.2,  # timeouts: the value this test is built around, not a budget
        ),
        text_turn("fresh"),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    interrupted = asyncio.create_task(send(server, "one"))
    await wait_for_streams(backend, 1)
    interrupted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await interrupted

    assert (await reset(server)).data["reset"] is True
    await send(server, "two")
    assert prompts_seen(backend, 1) == ["user:two"]


@pytest.mark.asyncio
async def test_an_idle_conversation_simply_starts_again(
    context, monkeypatch, hub
) -> None:
    """The idle sweep reclaims memory, and the conversation comes back whole.

    The sweep does not make an id go stale — a key cannot go stale, so no caller
    needs a path for "your conversation is gone" — and since the context is
    *stored* rather than only held, the second call restoring what the first one
    recorded is what makes "the sweep only reclaims memory" true rather than
    merely reassuring.  The run that was reaped is in the prompt the next one
    sends, which is the observable form of that.
    """
    monkeypatch.setattr(_T.timeouts.pacing, "loop_idle", 0.0)
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="first")),
        ScriptedTurn(result=StreamChatResult(text="second")),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one")
    await send(server, "two")

    # Swept in between, so the second call began a conversation rather than
    # continuing one — and what it began with is what the first one recorded:
    # the reaped run is in the prompt, which is the whole claim that the sweep
    # only ever reclaimed memory.
    seen = prompts_seen(backend, 1)
    assert seen[0].startswith("user:one"), seen
    assert seen[1] == "assistant:first"
    assert seen[-1] == "user:two"


# --- the inbox ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_message_sent_to_a_busy_loop_waits_and_then_runs(context, hub) -> None:
    """A message is never dropped and never displaces the run it arrives in.

    A second message arrives while the first run is still streaming.  It waits
    in the inbox, runs in its own run, and both answers come back.

    **This is the run with nothing to cut into**, and it is the reason both
    halves are needed.  The first run here is one iteration: the model answered
    and asked for no tools, so the loop made one call and returned, and there
    was no later boundary for the arrival to be delivered at.  It keeps its
    place and its own run.  `test_a_message_sent_to_a_busy_loop_is_folded_into_the_running_run`
    is the other half, on a run that does take a second iteration.

    What the second assertion still catches is the mistake the pairing exists to
    prevent: the arrival must not reach the model as *this run's* input.
    """
    backend = FakeBackend(
        text_turn(
            "slow answer",
            delay=0.15,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("second answer"),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    first = asyncio.create_task(send(server, "one"))
    # The first run has begun only once the backend has been asked for a
    # stream; anything earlier and the second message might win the race for
    # the lock and this would assert nothing.
    await wait_for_streams(backend)

    second = asyncio.create_task(send(server, "two"))
    await asyncio.sleep(0.05)
    assert not second.done(), "the second message did not wait for the first"

    one, two = await asyncio.gather(first, second)
    assert one.data["text"] == "slow answer"
    assert two.data["text"] == "second answer"

    # The running run never saw the queued message.
    assert all("two" not in prompt for prompt in prompts_seen(backend, 0))
    # ...and the second run saw the first exchange plus its own message.
    assert prompts_seen(backend, 1) == [
        "user:one",
        "assistant:slow answer",
        "user:two",
    ]


def wired(
    backend: FakeBackend,
    context: Client,
    config: Any = None,
    *,
    cabinet_client: Client | None = None,
) -> tuple[Client, FastMCP]:
    """A hub and an agent that can reach each other, which takes a holder.

    **The circle is real and it is the feature.**  The pair the cut-in writes has
    to name a tool the model's request carries, so `_check_new_input` reaches the
    model the way every other tool does — through the hub — which means the hub
    asks the *agent* for a tool list, while the agent asks the hub for the same
    list.  Neither can be built first.

    So the hub is built with a transport that resolves the agent later, and the
    agent is built pointing at a hub client that has not been entered yet.  A
    transport is only *called* when the hub starts, which the caller does once
    both objects exist — and `plugin_transports`'s agent entry is a `blank_plugin`
    otherwise, which would leave the loop with a registry that has no such tool
    and the pair naming one the model was never offered.

    **`config` is for a test that needs a tool on the model's list**: what starts
    loaded is `tool_schema.tool_load.autoload`, and a test whose scripted model calls a
    plugin's tool has to put its name there.  Left out, the default is the
    required set — which the cut-in's own pair works with.
    """
    from slife.plugins.toolhub.server import build_server as build_hub
    from tests.fakes import plugin_transports

    config = config or default_config()
    holder: dict[str, Any] = {}
    transports = plugin_transports(config)
    transports["agent"] = lambda _settings: holder["agent"]
    hub_server = build_hub(config, transports=transports, embedder=StubEmbedder())
    hub_client = Client(hub_server)
    server = build_server(
        config,
        context_client=context,
        hub_client=hub_client,
        cabinet_client=cabinet_client,
        backend=backend,
    )
    holder["agent"] = server
    return hub_client, server


@pytest.mark.asyncio
async def test_a_message_sent_to_a_busy_loop_is_folded_into_the_running_run(
    context,
) -> None:
    """The cut-in: the arrival is handed to the run that is already running.

    The first run here takes two iterations — the model asks for `skill_list`
    and is told — so there *is* a boundary after the message arrives, and at it
    the message is delivered as a `_check_new_input` call and answered with its
    own words.  The model reads it as something that arrived mid-run, which is
    what it is.

    Its sender is answered by that run rather than by one of its own: the
    sender is parked on the reply queue expecting `{text, usage, iterations}`,
    not a channel that can give up.  It gets the answer the message was
    actually given, and `injected` says so — without which a caller could not
    tell this from a run of its own that happened to say the same thing.
    """
    backend = FakeBackend(
        asks_for_a_tool(
            delay=0.1  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("It is 42, and yes to that too."),
        # Scripted so that a second run *can* start: if the message were not
        # folded in, this test would fail on the assertion below rather than on
        # the backend running out of runs.
        text_turn("second answer"),
    )
    hub_client, server = wired(backend, context)

    async with hub_client:
        await wait_until_settled(hub_client)
        first = asyncio.create_task(send(server, "one"))
        await wait_for_streams(backend)
        second = asyncio.create_task(send(server, "two"))
        await asyncio.sleep(0.05)
        one, two = await asyncio.gather(first, second)

    # The run answered both, and the answer is the same answer.
    assert one.data["text"] == "It is 42, and yes to that too."
    assert one.data["injected"] is False
    assert two.data["text"] == one.data["text"]
    assert two.data["injected"] is True
    # **The same key set, `refused` included.**  A folded-in reply built by a
    # second copy of the dict would drift and lose `refused`, so a caller that
    # read `reply["refused"]` would get a `KeyError` on exactly this path — the
    # one path a caller cannot recognise by anything else in the answer.  A
    # caller must not have to know which path answered it to read a field of
    # the reply.
    assert one.data.keys() == two.data.keys()
    assert two.data["refused"] == []

    # Delivered at the boundary as the `_check_new_input` pair, read by the
    # same run's next call.
    assert prompts_seen(backend, 1).count("user:two") == 1
    # ...and it never became a run of its own: two model calls, one run.
    assert len(backend.calls) == 2


@pytest.mark.asyncio
async def test_a_call_from_another_run_cannot_use_this_runs_live_loop(
    context,
) -> None:
    """**The conversation id does not name a run; the token does.**

    An agent task stands in for the same agent or subagent, so its calls carry
    the same `(agent, subagent)` — but its list is its own, in its own process,
    and the agent server's live loop is the *other* run on that id.  A call
    that names a different run is answered by the tool's honest no: the cut-in
    has nothing to hand over, and the image tool attaches nothing.  The message
    queued for the running run is still folded by the run it belongs to, which
    is what proves the foreign call did not take it.
    """
    backend = FakeBackend(
        asks_for_a_tool(
            delay=0.2  # timeouts: the value this test is built around, not a budget
        ),
        text_turn("It is 42, and yes to that too."),
    )
    hub_client, server = wired(backend, context)
    foreign = {**conversation_meta(DEFAULT_AGENT), ROUND: "a-task's-own-run"}

    async with hub_client:
        await wait_until_settled(hub_client)
        first = asyncio.create_task(send(server, "one"))
        await wait_for_streams(backend)
        second = asyncio.create_task(send(server, "two"))
        await asyncio.sleep(0.05)
        async with Client(server) as other:
            nothing = await other.call_tool(CHECK_NEW_INPUT, {}, meta=foreign)
            with pytest.raises(ToolError, match="not this conversation's running one"):
                await other.call_tool(
                    ATTACH_IMAGE,
                    {"sources": ["data:image/png;base64,AAAA"]},
                    meta=foreign,
                )
        one, two = await asyncio.gather(first, second)

    assert nothing.data == NOTHING_WAITING
    assert two.data["injected"] is True, "the running run still folded its own message"
    assert one.data["text"] == two.data["text"]


@pytest.mark.asyncio
async def test_a_model_asking_for_input_is_told_an_image_message_waits(
    context, hub, cabinet
) -> None:
    """**`NOTHING_WAITING` would be false.**  A message with images cannot ride
    a tool result, so `take_waiting` refuses it — and the model's own call is
    owed that reason rather than "nothing has arrived"."""
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(ToolCall(id="c1", name=CHECK_NEW_INPUT, arguments={}),),
                stop_reason="tool_calls",
                usage=Usage(),
            ),
            chunks=[Chunk(text="checking")],
            delay=0.1,  # timeouts: the value this test is built around, not a budget
        ),
        text_turn("done"),
        text_turn("the picture"),
    )
    hub_client, server = wired(backend, context, cabinet_client=cabinet)

    async with hub_client:
        await wait_until_settled(hub_client)
        first = asyncio.create_task(send(server, "one"))
        await wait_for_streams(backend)
        second = asyncio.create_task(
            send(server, "look", images=["data:image/png;base64,AAAA"])
        )
        await asyncio.sleep(0.05)
        one, two = await asyncio.gather(first, second)

    tools = [
        str(message.content)
        for message in backend.calls[1][0]
        if message.role == "tool"
    ]
    assert any("A message with an image is waiting" in text for text in tools)
    assert one.data["text"]
    assert two.data["injected"] is False, "the image message kept its own run"


@pytest.mark.asyncio
async def test_a_cut_in_says_where_it_came_from_and_which_submission_it_drew(
    context,
) -> None:
    """The event is the display's one account of a message that jumped the queue.

    It carries the words — the tool's own answer — the channel the message
    arrived on, and the receipt its submitter chose.  The window needs all three
    and can derive none of them: it has no event of its own for a folded message,
    and matching by the words would confuse two people who said the same thing.
    """
    backend = FakeBackend(
        asks_for_a_tool(
            delay=0.1  # timeouts: the value this test is built around, not a budget
        ),
        text_turn("answered together"),
    )
    hub_client, server = wired(backend, context)
    seen: list[RunEvent] = []

    async def on_progress(progress, total, message):
        event = decode(message or "")
        if event is not None:
            seen.append(event)

    async with hub_client:
        await wait_until_settled(hub_client)
        async with Client(server) as first_client:
            first = asyncio.create_task(
                first_client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "one", "channel": "tui"},
                    progress_handler=on_progress,
                )
            )
            await wait_for_streams(backend)
            second = asyncio.create_task(
                send(
                    server,
                    "two",
                    channel="wechat",
                    receipt="window-7",
                )
            )
            await asyncio.sleep(0.05)
            await asyncio.gather(first, second)

    cut_ins = [
        event for event in seen if isinstance(event, MessageCutIn) and event.channel
    ]
    assert cut_ins == [
        MessageCutIn(
            text="two",
            channel="wechat",
            receipt="window-7",
            mids=("cur.6", "cur.7"),
        ),
    ]


@pytest.mark.asyncio
async def test_a_cancelled_run_still_delivered_the_cut_in_it_folded(context) -> None:
    """**A recorded cut-in is delivered even when its absorbing run was cancelled.**

    The run folds "two" in at its boundary — the pair completes and goes into
    the repair — and is cancelled in the next stream.  Its `result` is `None`
    because it produced no answer, but the pair is in the rows the cancelled run
    still records.  A parked caller that ran its own run on the empty `result`
    would put "two" in the conversation twice and have the model answer it
    twice; the reply therefore says it was injected, with empty text: delivered,
    not answered.
    """
    backend = FakeBackend(
        asks_for_a_tool(
            delay=0.1  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("third answer"),
    )
    hub_client, server = wired(backend, context)

    async with hub_client:
        await wait_until_settled(hub_client)
        first = asyncio.create_task(send(server, "one"))
        await wait_for_streams(backend)
        second = asyncio.create_task(send(server, "two"))
        await asyncio.sleep(0.05)
        # The second stream is the one after the fold: the cut-in pair is in
        # the run when the interruption lands.
        await wait_for_streams(backend, 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        answer = await second
        # And the conversation the next run draws on holds it exactly once.
        await send(server, "three")

    assert answer.data["injected"] is True
    assert answer.data["text"] == "", "there was no answer to repeat"
    assert prompts_seen(backend, 2).count("user:two") == 1, (
        "the cut-in appears in the conversation twice"
    )


@pytest.mark.asyncio
async def test_a_cancellation_in_the_final_reports_keeps_the_folded_answer(
    context,
) -> None:
    """**The answer was in the conversation before the cancellation landed.**

    The absorbing run appends its answer and then emits its closing reports; a
    caller that cancels in those awaits stopped waiting, but the folded sender
    did not — and the rows hold the words.  It is told that answer rather than
    `injected` with empty text, which claimed there was none to repeat.
    """
    backend = FakeBackend(
        asks_for_a_tool(
            delay=0.1  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("answered together"),
    )
    hub_client, server = wired(backend, context)
    final_report = asyncio.Event()
    reports = 0

    async def on_progress(progress, total, message):
        nonlocal reports
        event = decode(message or "")
        if isinstance(event, UsageReported):
            reports += 1
            if reports == 2:
                final_report.set()
                # Hold the closing report open until the caller is cancelled:
                # the answer is already in the list and the result is held.
                await asyncio.Event().wait()

    async with hub_client:
        await wait_until_settled(hub_client)
        async with Client(server) as first_client:
            first = asyncio.create_task(
                first_client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "one", "channel": "tui"},
                    progress_handler=on_progress,
                )
            )
            await wait_for_streams(backend)
            second = asyncio.create_task(send(server, "two"))
            # The fold happens at the boundary after the first stream.
            await asyncio.sleep(0.05)
            await asyncio.wait_for(final_report.wait(), 60)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            answer = await second

    assert answer.data["injected"] is True
    assert answer.data["text"] == "answered together"


@pytest.mark.asyncio
async def test_a_cancellation_in_the_final_reports_adds_no_marker(context) -> None:
    """The answer is already the run's ending; nothing is added after it.

    A cancellation that lands while the loop emits its closing reports finds
    the answer appended and `AgentLoop.result` held.  The run ends on that
    answer pair — `[RUN-INTERRUPTED:…]` would be a line after the very words the
    run produced, and the next request would carry both.
    """
    backend = FakeBackend(
        asks_for_a_tool(
            delay=0.1  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("answered together"),
    )
    hub_client, server = wired(backend, context)
    final_report = asyncio.Event()
    reports = 0

    async def on_progress(progress, total, message):
        nonlocal reports
        event = decode(message or "")
        if isinstance(event, UsageReported):
            reports += 1
            if reports == 2:
                final_report.set()
                # Hold the closing report open until the caller is cancelled:
                # the answer is already in the list and the result is held.
                await asyncio.Event().wait()

    async with hub_client:
        await wait_until_settled(hub_client)
        async with Client(server) as first_client:
            first = asyncio.create_task(
                first_client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "one", "channel": "tui"},
                    progress_handler=on_progress,
                )
            )
            await wait_for_streams(backend)
            await asyncio.wait_for(final_report.wait(), 60)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        # The write is detached from the cancelled handler; give it a moment
        # to land rather than racing it.
        await asyncio.sleep(0.5)
        async with Client(server) as reader:
            answer = await reader.call_tool("transcript", {"agent": DEFAULT_AGENT})

    rows = answer.data["messages"]
    assert rows[-1]["kind"] == "answer"
    assert rows[-1]["message"]["role"] == "tool"
    assert rows[-1]["message"]["content"] == "answered together", (
        "the answer is the run's ending; no marker follows it"
    )
    assert all(
        run_interrupted_reason(row["message"].get("content")) is None for row in rows
    )


@pytest.mark.asyncio
async def test_a_cut_in_whose_pair_never_landed_runs_its_own_run(context, hub) -> None:
    """**A take is not a delivery.**  The pair is written after the call returns.

    The message is popped and marked taken on the far side of the
    `_check_new_input` hop, and the loop appends the pair only once the call has
    answered.  A run cancelled after the take and before that commit leaves the
    message in no record at all, so its parked sender must run its own run;
    answering it `injected` with empty text would tell it the conversation holds
    words it never got.  `delivered` is therefore set by the commit
    (`folded_message`), not by the take.
    """
    backend = FakeBackend(
        asks_for_a_tool(
            delay=0.1  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("second answer"),
    )

    class ParksAfterTake:
        """The hub client, parked after the cut-in's take has happened.

        The real call runs first — it pops the message and answers with its
        text — and then the wrapper waits until the run is cancelled: the
        window between a take and its pair's commit.
        """

        def __init__(self, hub: Any) -> None:
            self.hub = hub
            self.taken = asyncio.Event()
            self.hung = False

        async def call_tool(
            self, name: str, arguments: dict[str, Any] | None = None, **kwargs: Any
        ) -> Any:
            result = await self.hub.call_tool(name, arguments, **kwargs)
            if (
                name == "call_tool"
                and (arguments or {}).get("name") == CHECK_NEW_INPUT
                and not self.hung
                and str((result.data or {}).get("text", "")).startswith("two")
            ):
                self.hung = True
                self.taken.set()
                await asyncio.Event().wait()
            return result

    client = ParksAfterTake(hub)
    server = build_server(
        default_config(), context_client=context, hub_client=client, backend=backend
    )
    first = asyncio.create_task(send(server, "one"))
    await wait_for_streams(backend)
    # A large prompt, so the folded message is unmistakable in what follows.
    second = asyncio.create_task(send(server, "two " * 20_000))
    await asyncio.wait_for(client.taken.wait(), 60)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    answer = await second

    assert answer.data["injected"] is False, (
        "a take whose pair never landed is not delivery"
    )
    assert answer.data["text"] == "second answer"
    prompts = prompts_seen(backend, 1)
    assert any(one.startswith("user:two two") for one in prompts), prompts
    assert not any(one.startswith("tool:") and "two two" in one for one in prompts), (
        "the swallowed cut-in was written as a pair too"
    )


@pytest.mark.asyncio
async def test_a_run_that_failed_still_delivered_the_cut_in_it_folded(
    context,
) -> None:
    """A failure records the fold too, so it is delivery and not a run to run.

    The absorbing run raises here — a provider 500 on its second call — so
    there is no repair, but the pair is already complete and the failed run's
    rows keep it.  The sender is told it was injected with no text; running its
    own run because `result` is empty would write the same prompt into the
    conversation a second time.  Only a record that was *refused*, and whose
    messages were rolled back, leaves the message owing itself a run.
    """

    class FailsOnTheSecondCall(FakeBackend):
        """A provider that answers once and then dies, the way a 500 does."""

        def stream(self, messages, tools) -> Stream:
            if len(self.calls) == 1:
                self.calls.append((list(messages), list(tools)))
                raise RuntimeError("the provider answered 500")
            return super().stream(messages, tools)

    backend = FailsOnTheSecondCall(
        asks_for_a_tool(
            delay=0.1  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("second answer"),
    )
    hub_client, server = wired(backend, context)

    async with hub_client:
        await wait_until_settled(hub_client)
        first = asyncio.create_task(send(server, "one"))
        await wait_for_streams(backend)
        second = asyncio.create_task(send(server, "two"))
        await asyncio.sleep(0.05)
        with pytest.raises(Exception, match="500"):
            await first
        answer = await second

    assert answer.data["injected"] is True
    assert answer.data["text"] == ""


@pytest.mark.asyncio
async def test_a_cancelled_message_leaves_the_lock_free(context, hub) -> None:
    """A caller that goes away while queued is not a lock held forever."""
    backend = FakeBackend(
        text_turn(
            "slow",
            delay=0.2,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn(
            "next"
        ),  # timeouts: the value this test is built around, not a budget
    )  # timeouts: the value this test is built around, not a budget
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    first = asyncio.create_task(send(server, "one"))
    await wait_for_streams(backend)

    queued = asyncio.create_task(send(server, "doomed"))
    await asyncio.sleep(0.02)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued

    # The one that was already running is untouched, and the loop still works.
    result = await first
    assert result.data["text"] == "slow"
    assert (await send(server, "after")).data["text"] == "next"


# --- cancellation ------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_interrupted_stream_ends_the_run_with_the_harness_marker(
    context, hub
) -> None:
    """The stream case: nothing was produced, and the run still closes with a note.

    The loop appends a response only after its stream completes, so an
    interruption that lands in the stream has no work to keep.  What survives is
    the input pair — losing it is the failure this whole arrangement exists to
    prevent — followed by the harness's `_check_new_answer` pair carrying the
    `[RUN-INTERRUPTED:…]` note, so the record ends on a tool result and the next
    request carries why the run stopped.  The batch case, where there *is* work
    to keep, is `test_an_interrupted_run_keeps_the_tool_batch_it_finished`.

    Asserted through the next run rather than by reaching inside: what the
    model is sent is the only thing that actually matters.
    """
    backend = FakeBackend(
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn(
            "fine"
        ),  # timeouts: the value this test is built around, not a budget
    )  # timeouts: the value this test is built around, not a budget
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    interrupted = asyncio.create_task(send(server, "one"))
    await wait_for_streams(backend)
    interrupted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await interrupted

    await send(server, "two")
    assert prompts_seen(backend, 1) == [
        "user:one",
        f"assistant:{run_interrupted_note('cancelled')}",
        "user:two",
    ]
    assert harness_results(backend.calls[1][0], CHECK_NEW_ANSWER) == [
        run_interrupted_note("cancelled")
    ]


@pytest.mark.asyncio
async def test_an_interrupted_run_keeps_the_tool_batch_it_finished(
    context, hub
) -> None:
    """What the run completed survives, and the next "continue" runs on it.

    The first iteration asks for a tool and is answered; the interruption lands
    in the second iteration's stream.  The exchange the run had finished is
    kept — in the live list, in the next model call, and in the rows — which is
    what makes a follow-up resume instead of restarting from the question.
    """
    backend = FakeBackend(
        asks_for_a_tool(),
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("continued"),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    interrupted = asyncio.create_task(send(server, "one"))
    await wait_for_streams(backend, 2)
    interrupted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await interrupted
    # The row is written on the detached path; give it a moment before the
    # transcript read below, as the other interruption tests do.
    await asyncio.sleep(0.5)

    await send(server, "continue")

    sent = [m for m in backend.calls[2][0] if m.role != "system" and not is_opening(m)]
    called = next(
        m
        for m in sent
        if m.role == "assistant" and any(call.id == "c1" for call in m.tool_calls)
    )
    assert called.content == "checking"
    assert called.tool_calls[0].name == "skill_list"
    result = next(m for m in sent if m.role == "tool" and m.tool_call_id == "c1")
    assert result.content and result.content != INTERRUPTED, (
        "the call answered before the interruption, so its result is the real one"
    )
    assert prompts_seen(backend, 2) == [
        "user:one",
        "assistant:checking",
        f"tool:{result.content}",
        f"assistant:{run_interrupted_note('cancelled')}",
        "user:continue",
    ]

    # And the record is what the conversation resumes from after a restart.
    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    rows = answer.data["messages"]
    # The first eight rows are the interrupted run's; the run after it follows.
    assert [row["kind"] for row in rows[:8]] == [
        "tool_call",
        "input",
        "tool_call",
        "result",
        "tool_call",
        "result",
        "tool_call",
        "answer",
    ]
    assert run_interrupted_reason(rows[7]["message"]["content"]) == "cancelled"


@pytest.mark.asyncio
async def test_an_interrupted_run_is_still_recorded(
    context, hub, tmp_path, monkeypatch
) -> None:
    """Recording is unconditional, so the cancel path is not a special case.

    A run that happened gets its rows, and a cancelled one is the shape of an
    input pair with the harness's interruption note as the answer pair's result
    — the record ends on a tool result like every other run.  The alternative is
    a message the user can see, the model will see, and the database has never
    heard of.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    backend = FakeBackend(
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        )  # timeouts: the value this test is built around, not a budget
    )  # timeouts: the value this test is built around, not a budget
    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            backend=backend,
            context_client=context_client,
            hub_client=hub,
        )
        interrupted = asyncio.create_task(send(server, "one"))
        await wait_for_streams(backend)
        interrupted.cancel()
        with pytest.raises(asyncio.CancelledError):
            await interrupted
        # The write runs in the resident loop rather than the cancelled request,
        # so wait for the rows to land rather than racing them with a fixed
        # sleep — a loaded Windows CI runner has been seen to stretch the
        # ending past it.  The store is read while the context client is still
        # open: closing it first would cut off a write still in flight.
        deadline = time.monotonic() + 30.0  # timeouts: test patience for the write
        db = agent_dir(DEFAULT_AGENT) / "messages.db"
        rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            try:
                rows = stored(db)
            except sqlite3.OperationalError:
                rows = []
            if rows:
                break
            await asyncio.sleep(0.02)

    rows = stored(agent_dir(DEFAULT_AGENT) / "messages.db")
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "result",
        "tool_call",
        "answer",
    ], "the cancelled run was not recorded"
    assert rows[1]["message"]["content"] == "one"
    assert rows[-1]["message"]["content"] == run_interrupted_note("cancelled")


@pytest.mark.asyncio
async def test_a_cancelled_run_records_the_calls_that_completed(
    context, hub, caplog: pytest.LogCaptureFixture
) -> None:
    """A cancellation is not a refund.

    The run's first model call answered and its tool ran before the second
    call was cut off.  Those tokens are on the bill, so the rows and the
    `run_done` line carry them — reporting zero was the one path where a
    timeout-cancelled run cost nothing on paper while costing the provider
    everything it had answered.
    """
    from slife.libs.host.paths import agent_dir

    spent = Usage(
        prompt_tokens=90, completion_tokens=10, cache_read=70, cache_creation=5
    )
    backend = FakeBackend(
        asks_for_a_tool(usage=spent),
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    with caplog.at_level("INFO", logger="slife.plugins.agent.core"):
        interrupted = asyncio.create_task(send(server, "one"))
        # The first call answered and its tool ran; the cut lands in the second
        # call's stream.
        await wait_for_streams(backend, 2)
        interrupted.cancel()
        with pytest.raises(asyncio.CancelledError):
            await interrupted
        # The row and the line are written by the cancelled run's ending;
        # wait for the line rather than racing it with a fixed sleep.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 15.0  # timeouts: test patience for the write
        while loop.time() < deadline:
            if any(
                record_.getMessage().startswith("run_done ")
                for record_ in caplog.records
            ):
                break
            await asyncio.sleep(0.02)

    record = MessageStore(agent_dir(DEFAULT_AGENT) / "messages.db").messages(limit=100)[
        0
    ][0]
    assert record.kind == "answer"
    assert record.token_count == spent.total_tokens
    assert record.context_tokens == spent.total_tokens
    assert record.usage == spent

    lines = [
        record_.getMessage()
        for record_ in caplog.records
        if record_.getMessage().startswith("run_done ")
    ]
    assert any(
        "stop=cancelled" in line
        and f"cache_read={spent.cache_read}" in line
        and f"cache_creation={spent.cache_creation}" in line
        for line in lines
    ), caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_a_run_whose_model_call_failed_is_still_recorded(
    hub, tmp_path, monkeypatch
) -> None:
    """A failure is a way a run ends, not a reason to lose it.

    The cancel path is one case of the rule, and not the only one: a provider
    that answers a 500 has already had the input pair written into the
    conversation, so the next run sends it and the transcript shows it — which
    makes a missing row the same "conversation the database has never heard of"
    the rule exists to prevent.  Recording is therefore keyed on the run having
    happened, not on how it ended.

    And the rows end the way the conversation does: with the harness's
    `_check_new_answer` pair carrying the `[RUN-FAILED:…]` note, because a run
    that cannot go on says so rather than leaving an unanswered question
    behind.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))

    class Refusing(FakeBackend):
        """A model call that fails the way a provider's error does."""

        def stream(self, messages, tools) -> Stream:
            self.calls.append((list(messages), list(tools)))
            raise RuntimeError("the provider answered 500")

    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            backend=Refusing(),
            context_client=context_client,
            hub_client=hub,
        )
        with pytest.raises(Exception, match="500"):
            await send(server, "one")
        # The write is detached so that a store which is also gone cannot
        # replace the failure the caller needs to see; give it a moment.
        await asyncio.sleep(0.5)

    rows = stored(agent_dir(DEFAULT_AGENT) / "messages.db")
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "result",
        "tool_call",
        "answer",
    ], "the failed run was not recorded"
    assert rows[1]["message"]["content"] == "one"
    assert run_failed_error(rows[-1]["message"]["content"]) == (
        "RuntimeError: the provider answered 500"
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_a_run_whose_model_answered_nothing_is_a_failed_run(
    hub, tmp_path, monkeypatch
) -> None:
    """**An empty answer is a failure, not a verdict.**

    The model call returned a *readable* result with no text and no tool call —
    the shape a provider that legitimately stops without saying anything
    produces, and the shape a call that produced nothing has too.  The wire
    check cannot tell them apart, and the run's product is its answer, so the
    loop fails the run (SDD §5.1).  What this pins is the whole ending: the
    caller is told, the conversation keeps the input pair, and the rows end
    with the harness's `[RUN-FAILED:…]` note rather than an empty assistant
    message that later requests would carry and providers would reject.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))

    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="", stop_reason="stop"))
    )
    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            backend=backend,
            context_client=context_client,
            hub_client=hub,
        )
        with pytest.raises(Exception, match="no text and no tool call"):
            await send(server, "one")
        # The write is detached so that a store which is also gone cannot
        # replace the failure the caller needs to see; give it a moment.
        await asyncio.sleep(0.5)

    rows = stored(agent_dir(DEFAULT_AGENT) / "messages.db")
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "result",
        "tool_call",
        "answer",
    ], "the failed run was not recorded"
    assert rows[1]["message"]["content"] == "one"
    assert "no text and no tool call" in (
        run_failed_error(rows[-1]["message"]["content"]) or ""
    )


DEAD_PLUGIN = "a plugin is not answering — peer-agent: MCPError: Connection closed"


@pytest.mark.asyncio(loop_scope="function")
async def test_a_run_that_died_before_the_loop_keeps_a_resolved_picture(
    hub, cabinet, tmp_path, monkeypatch
) -> None:
    """A hub that cannot answer is no refusal, so the picture stays.

    The source was resolved before the hub's tool-list ask failed; the failure
    is not the provider refusing the request, so the opening keeps its image
    part and the record keeps the picture the same way any recorded run does —
    as the cabinet's `[Image:…]` reference, never as raw image parts.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))

    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            context_client=context_client,
            hub_client=FlakyHub(hub, DEAD_PLUGIN),
            cabinet_client=cabinet,
            backend=FakeBackend(),
        )
        with pytest.raises(Exception, match="not answering"):
            await send(server, "look", images=["https://example.test/a.png"])

    rows = stored(agent_dir(DEFAULT_AGENT) / "messages.db")
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "input",
        "tool_call",
        "answer",
    ], "the failed run was not recorded"
    text = json.dumps(rows)
    assert "https://example.test/a.png" in text
    assert "image_url" not in text, "a source no provider can fetch was kept"


class FlakyHub:
    """A hub whose tool-list ask fails, the way a dead plugin makes it fail.

    `run_tools` asks the hub for the whole catalogue before the model's first
    call, and the hub fails that ask for the whole list when one plugin behind
    it does not answer — the list is one list, and half of it is not a shorter
    one.  So this is the failure that arrives *before* the input pair is
    appended, which is the case these tests are about.

    `times` is how many asks fail: `None` never answers again, and a number is a
    hub that comes back — the shape a test needs when it asks what the *next*
    run saw.
    """

    def __init__(self, hub: Client, reason: str, times: int | None = None) -> None:
        self.hub = hub
        self.reason = reason
        self.times = times

    async def call_tool(self, name: str, arguments: Any = None, **kwargs: Any) -> Any:
        if name == "list_tools" and (self.times is None or self.times > 0):
            if self.times is not None:
                self.times -= 1
            raise RuntimeError(self.reason)
        return await self.hub.call_tool(name, arguments, **kwargs)


@pytest.mark.asyncio(loop_scope="function")
async def test_a_run_the_hub_could_not_open_is_still_recorded(
    hub, tmp_path, monkeypatch
) -> None:
    """**A message accepted into a conversation is kept even when no run can run.**

    The tool list is asked for before the model's first call, and a plugin that
    has stopped answering fails that ask.  The harness writes the input pair,
    so a failure after that point would leave the caller's words in neither
    the conversation nor the log, and a restart would find them gone — the one
    ending that makes "a run that happened is recorded" (SDD §5.6) a rule with a
    hole in it.  A message that arrived is a run however it ended (Appendix A
    rule 10).
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))

    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            context_client=context_client,
            hub_client=FlakyHub(hub, DEAD_PLUGIN),
            backend=FakeBackend(),
        )
        with pytest.raises(Exception, match="not answering"):
            await send(server, "one")

    rows = stored(agent_dir(DEFAULT_AGENT) / "messages.db")
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "answer",
    ], "the failed run was not recorded"
    assert rows[1]["message"]["content"] == "one"
    assert run_failed_error(rows[-1]["message"]["content"]) == (
        f"RuntimeError: {DEAD_PLUGIN}"
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_a_run_that_could_not_go_on_ends_with_the_harness_saying_so(
    hub, tmp_path, monkeypatch
) -> None:
    """**An unanswered question alone makes the model guess the reason.**

    A tool's failure is text in the result the model reads and the run carries
    on; an exception stops the run.  The run then *ends* with the harness's
    `_check_new_answer` pair carrying the reason — a harness marker, because
    the harness is what failed, and not prose in the model's voice.  It is
    recorded with the run, so a restart still has it and the next request
    replays it in place.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    backend = answering("second answer")

    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            context_client=context_client,
            hub_client=FlakyHub(hub, DEAD_PLUGIN, times=1),
            backend=backend,
        )
        with pytest.raises(Exception, match="not answering"):
            await send(server, "one")
        assert (await send(server, "two")).data["text"] == "second answer"

    rows = stored(agent_dir(DEFAULT_AGENT) / "messages.db")
    assert rows[1]["message"]["content"] == "one"
    assert run_failed_error(rows[3]["message"]["content"]) == (
        f"RuntimeError: {DEAD_PLUGIN}"
    )

    # ...and the next request replays it after the message it belongs to.
    assert prompts_seen(backend, 0) == [
        "user:one",
        f"assistant:{run_failed_note(f'RuntimeError: {DEAD_PLUGIN}')}",
        "user:two",
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_a_subagents_failed_run_is_recorded_in_its_own_store(
    hub, tmp_path, monkeypatch
) -> None:
    """A subagent is a conversation, and the rule travels with its key.

    The same dead hub that fails the agent's own run fails this one's, and what
    is kept is kept where the subagent's messages live: its own store, under
    its own directory — the one `subagent_remove` deletes.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))

    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            context_client=context_client,
            hub_client=FlakyHub(hub, DEAD_PLUGIN),
            backend=FakeBackend(),
        )
        await create_subagent(server, "worker")
        with pytest.raises(Exception, match="not answering"):
            await send(server, "one", subagent="worker")
    rows = stored(agent_dir(DEFAULT_AGENT, "worker") / "messages.db")
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "answer",
    ], "the failed run was not recorded"
    assert rows[1]["message"]["content"] == "one"
    assert run_failed_error(rows[-1]["message"]["content"]) == (
        f"RuntimeError: {DEAD_PLUGIN}"
    )


@pytest.mark.asyncio
async def test_a_run_that_follows_a_failed_one_keeps_it_in_the_context(
    hub,
) -> None:
    """**The run after a failed one keeps it in the conversation, once.**

    A failed run stays in the live list and its rows are written: the input
    pair, the selection pair the policy ran, and the `_check_new_answer` pair
    carrying the `[RUN-FAILED:…]` note.  The next run starts from that list —
    nothing dropped and nothing twice — and every run's selection sees the
    previous runs' saved rows.

    Asserted through the model, which is the only reader that matters: the
    third run is sent the whole conversation, in order, once.
    """
    from slife.plugins.context.server import build_server as build_context

    class RefusesOnce(FakeBackend):
        """A provider that answers a 500 to the first call and works after it."""

        def stream(self, messages, tools) -> Stream:
            if not self.calls:
                self.calls.append((list(messages), list(tools)))
                raise RuntimeError("the provider answered 500")
            return super().stream(messages, tools)

    backend = RefusesOnce(text_turn("second answer"), text_turn("third answer"))

    async with Client(
        build_context(default_config(), embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            default_config(),
            context_client=context_client,
            hub_client=hub,
            backend=backend,
        )
        with pytest.raises(Exception, match="500"):
            await send(server, "one")
        assert (await send(server, "two")).data["text"] == "second answer"
        assert (await send(server, "three")).data["text"] == "third answer"

    assert prompts_seen(backend, 2) == [
        "user:one",
        f"assistant:{run_failed_note('RuntimeError: the provider answered 500')}",
        "user:two",
        "assistant:second answer",
        "user:three",
    ], "the failed run is still in the conversation, and nothing is twice"


def test_two_identical_prompts_are_two_places_in_the_queue() -> None:
    """The inbox holds submissions, not values.

    `deque.remove` compares by equality, so a `Pending` that compared by its
    fields would make two callers who sent the same text a single entry: the
    run that starts takes its own message out, and the removal on the way out
    — a no-op for the entry it already took — then silently takes the place of
    the caller still waiting behind it.  The queue would count fewer waiters
    than it has, and `MAX_QUEUED`, whose whole job is to bound that wait, would
    stop firing when it should.
    """
    first = Pending(prompt="same", images=[], channel="tui")
    second = Pending(prompt="same", images=[], channel="tui")
    queue: deque[Pending] = deque([first, second])

    # What `send_message` does: once when the run starts, once on the way out.
    with contextlib.suppress(ValueError):
        queue.remove(first)
    with contextlib.suppress(ValueError):
        queue.remove(first)

    assert list(queue) == [second], "the waiting caller lost its place"


def test_a_folded_reply_with_no_answer_has_the_same_key_set() -> None:
    """`_reply` promises one key set; the injected no-answer case must obey it.

    The empty case must use `_reply`'s key set, so a key added to `_reply`
    cannot leave a hole in the one reply a caller reads after a cancelled
    absorbing run.
    """
    from slife.libs.agent.loop import RunResult
    from slife.plugins.agent import core as core_module

    item = Pending(prompt="folded", images=[], channel="tui")
    folded = core_module._injected_reply(item)
    answered = core_module._reply(
        RunResult(
            text="an answer",
            usage=Usage(),
            iterations=1,
            stop_reason="stop",
            last_usage=Usage(),
        ),
        model="local/small",
        injected=False,
        refused=[],
    )

    assert folded.keys() == answered.keys()


@pytest.mark.asyncio(loop_scope="function")
async def test_a_second_session_opens_clients_that_work(tmp_path, monkeypatch) -> None:
    """A client the lifespan closed is also a client it forgot.

    FastMCP runs the lifespan once per client session over the in-memory
    transport — `lifespan`'s own comment says so, and `send` reconnects on
    every call — so a client left in `db_conn`/`hub_conn` after being closed is
    one the next session is handed already shut, and every run of that session
    fails at its first hop.  No other test here notices, because every other
    one injects its clients rather than letting the server own them.
    """
    from slife.libs.agent import runtime as runtime_module
    from slife.libs.host.config import CONTEXT_SERVER_NAME, TOOLHUB_SERVER_NAME
    from slife.libs.host.paths import DATA_ENV_VAR
    from slife.plugins.context.server import build_server as build_context
    from slife.plugins.toolhub.server import build_server as build_hub
    from tests.fakes import plugin_transports

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    opened: list[str] = []

    async def open_ours(_url, **kwargs):
        name = kwargs.get("name", "")
        opened.append(name)
        if name == CONTEXT_SERVER_NAME:
            client = Client(
                build_context(
                    default_config(), embedder=StubEmbedder(), ask=keep_the_context
                )
            )
        else:
            assert name == TOOLHUB_SERVER_NAME
            # The hub reaches the agent server under test: the model's tool
            # list — the harness tools included — is listed by asking it.
            transports = plugin_transports(default_config())
            transports["agent"] = lambda _settings: holder["agent"]
            client = Client(
                build_hub(
                    default_config(),
                    transports=transports,
                    embedder=StubEmbedder(),
                )
            )
        await client.__aenter__()
        return client

    monkeypatch.setattr(runtime_module, "open_server", open_ours)
    holder: dict[str, Any] = {}
    server = build_server(
        default_config(),
        backend=FakeBackend(text_turn("the answer"), text_turn("the answer")),
    )
    holder["agent"] = server

    assert (await send(server, "one")).data["text"] == "the answer"
    assert (await send(server, "two")).data["text"] == "the answer"
    assert opened.count(CONTEXT_SERVER_NAME) == 2, "a session reused a closed client"


# --- persistence -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_run_is_written_to_the_db(tmp_path, monkeypatch, hub) -> None:
    """The run lands in that agent's own database, and nowhere else.

    Both halves matter.  Written at all, because a store that nothing
    calls is a plugin that does nothing; and written to *that agent's* file,
    because isolation between agents is the reason the file is per-agent in the
    first place.

    Every column is checked, not just the two obvious ones.  A column that is
    silently empty because nobody wired it up looks exactly like a column that
    is empty because there was nothing to put in it, and only an assertion can
    tell those apart.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir, agents_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = default_config()

    # Two model calls, of different sizes, so the two token columns can be told
    # apart: one is the run's total, the other is only the last call's.
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(ToolCall(id="c1", name="skill_list", arguments={}),),
                usage=Usage(prompt_tokens=100, completion_tokens=10),
                stop_reason="tool_calls",
            ),
        ),
        ScriptedTurn(
            result=StreamChatResult(
                text="It is 42.",
                usage=Usage(prompt_tokens=130, completion_tokens=5),
                stop_reason="stop",
            ),
        ),
    )

    async with Client(
        build_context(cfg, embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            cfg, backend=backend, context_client=context_client, hub_client=hub
        )
        await send(server, "what is 2+2?", agent="jack", channel="tui")

    jack = agent_dir("jack") / "messages.db"
    assert jack.is_file(), "the run was not recorded"
    rows = stored(jack)
    # One row per message: the input pair, the selection pair, the tool
    # exchange the model asked for, and the answer pair.
    assert [row["kind"] for row in rows] == [
        "tool_call",
        "input",
        "tool_call",
        "result",
        "tool_call",
        "result",
        "tool_call",
        "answer",
    ]
    assert rows[1]["message"]["content"] == "what is 2+2?"
    assert rows[-1]["message"]["content"] == "It is 42."
    # The system prompt is *not* here: it belongs to the loop, not the log.
    assert all(row["message"]["role"] != "system" for row in rows)

    store = MessageStore(jack)
    records, total = store.messages(limit=100)
    assert total == 8
    records = list(reversed(records))  # oldest first
    first, input_row, last = records[0], records[1], records[-1]
    assert input_row.kind == "input"
    assert input_row.channel == "tui"
    assert input_row.created_at
    assert last.created_at
    assert input_row.created_at <= last.created_at
    # The bill for the run against the size it had grown to by the end.
    assert (last.token_count, last.context_tokens) == (245, 135)
    # No `message_summarize` call in this run, so the two hooks stay empty; the
    # capture path is the test below.
    assert (last.summary, last.tags) == ("", "")
    assert last.who_helped == "jack"
    # What actually answered, which with an injected backend is the backend —
    # not the config's default, which is a model that never ran.
    assert last.what_model == "fake"
    assert all(r.summary == "" and r.tags == "" for r in records)
    assert all(r.who_helped == "" for r in records[:-1])
    assert first.kind == "tool_call"

    # ...and no other agent's database was created along the way: only the
    # agents that were named have a directory.
    #
    # The one file here that is nobody's is the tool catalogue — the hub's, and
    # per home (`slife.plugins.toolhub.server.Catalogue.store`): this run asked a
    # hub that was itself built against another data directory, so *this*
    # home's catalogue was built by this home's first ask.  Which is the
    # rule rather than a leak: a home is served the tool set it is configured
    # with, in the file that home owns.
    here = list(agents_dir().iterdir())
    assert sorted(p.name for p in here if p.is_dir()) == ["jack"]
    assert [p.name for p in here if p.is_file()] and all(
        p.name.startswith("tools.db") for p in here if p.is_file()
    ), "the only file in a home's agents/ is its own tool catalogue"


@pytest.mark.asyncio
async def test_a_message_summarize_call_annotates_the_answer_row(
    tmp_path, monkeypatch, hub
) -> None:
    """The rowid-less annotation is applied at the save point, not written early.

    The model annotates the in-flight run by calling `message_summarize` with
    no `message_id`; the values land on the run's answer row at the one save
    point.
    """
    from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
    from slife.plugins.context.server import build_server as build_context

    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = default_config()

    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="",
                tool_calls=(
                    ToolCall(
                        id="c1",
                        name="message_summarize",
                        arguments={
                            "summary": "the quarterly forecast",
                            "tags": "planning",
                        },
                    ),
                ),
                usage=Usage(prompt_tokens=100, completion_tokens=10),
                stop_reason="tool_calls",
            ),
        ),
        ScriptedTurn(
            result=StreamChatResult(
                text="Noted.",
                usage=Usage(prompt_tokens=120, completion_tokens=5),
                stop_reason="stop",
            ),
        ),
    )

    async with Client(
        build_context(cfg, embedder=StubEmbedder(), ask=keep_the_context)
    ) as context_client:
        server = build_server(
            cfg, backend=backend, context_client=context_client, hub_client=hub
        )
        await send(server, "remember this", agent="jack", channel="tui")

    records, _ = MessageStore(agent_dir("jack") / "messages.db").messages(limit=100)
    annotated = [r for r in records if r.summary or r.tags]
    assert len(annotated) == 1, "the annotation belongs to one row"
    assert annotated[0].kind == "answer"
    assert (annotated[0].summary, annotated[0].tags) == (
        "the quarterly forecast",
        "planning",
    )


@pytest.mark.asyncio
async def test_opening_a_loop_fails_when_the_context_store_is_gone(
    hub, real_dialer: Any
) -> None:
    """A missing context store is a broken system, not a degraded one.

    Asked before anything is spent rather than at the write: the point of the
    guard is to find out *before* a model call has been paid for, not once the
    answer exists and has nowhere to go.

    The store here is a URL nothing is listening on, which is what a `slife
    down` looks like from the agent server's side.  Port 9 rather than the
    configured 24010, which would make this pass or fail on whether the developer
    happens to have slife running.

    **The sentence asserted is `open_server`'s, so the dial is the subject** and
    it is the real one being asked — `real_dialer` says so, because the suite's
    `no_live_stack` guard refuses every dial a test did not inject, and a test
    that refuses its own subject asserts a sentence the product never wrote.
    """
    real_dialer("slife.libs.agent.runtime")
    base = default_config()
    cfg = replace(
        base,
        servers={**base.servers, "context": replace(base.servers["context"], port=9)},
    )
    server = build_server(cfg, hub_client=hub, backend=answering("the answer"))

    with pytest.raises(ToolError, match="nothing is listening on 127.0.0.1:9"):
        await send(server, "hi", agent="jack")


# --- images ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_images_reach_the_model_as_content_parts(context, hub, cabinet) -> None:
    """A prompt with an image is a list of parts, not a string."""
    from slife.libs.host.config import ModelSettings, ProviderSettings

    backend = answering("I see it")
    vision = replace(
        default_config(),
        providers={
            "deepseek": ProviderSettings(
                api="openai-completions",
                base_url="https://example.test",
                api_key_ref="x",
                models={
                    "deepseek-flash": ModelSettings(
                        model="deepseek-flash", input=("text", "image")
                    )
                },
            )
        },
    )
    server = build_server(
        vision,
        context_client=context,
        hub_client=hub,
        cabinet_client=cabinet,
        backend=backend,
    )
    await send(server, "what is this?", images=["data:image/png;base64,AAAA"])

    messages = backend.calls[0][0]
    # The words ride the `_check_new_input` tool result; the pixels follow on a
    # media `user` message right after the pair.
    inputs = harness_results(messages, CHECK_NEW_INPUT)
    assert len(inputs) == 1
    assert without_prompt(inputs[0]) == "what is this?"
    sent = next(m for m in messages if m.role == "user" and not is_opening(m))
    assert isinstance(sent.content, list)
    assert sent.content == [
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,AAAA"},
        }
    ]
    index = messages.index(sent)
    assert messages[index - 1].role == "tool"
    assert without_prompt(messages[index - 1].content) == "what is this?"


@pytest.mark.asyncio
async def test_images_are_refused_by_a_model_that_cannot_read_them(
    context, hub
) -> None:
    """Dropping an attachment somebody made is worse than saying no.

    The config listing only `text` under `input` is the config saying so, and
    the alternative is a model that quietly ignores what was sent.  Note that
    the *default* model is a vision model, so this has to be built explicitly —
    which is the point: the check reads the config rather than assuming.

    **The refusal is a tool result and not an exception.**  The run simply proceeds,
    the tool answers with why, and the model reads that — so it can tell the
    person instead of the run failing with a message only a programmer sees.  A
    tool result also needs no assistant line written for it: the history stays
    well formed without the harness speaking for the model.
    """
    from slife.libs.host.config import ModelSettings, ProviderSettings

    text_only = replace(
        default_config(),
        providers={
            "deepseek": ProviderSettings(
                api="openai-completions",
                base_url="https://example.test",
                api_key_ref="x",
                models={"deepseek-flash": ModelSettings(model="deepseek-flash")},
            )
        },
    )
    backend = answering("ok")
    result = await send(
        build_server(
            text_only, context_client=context, hub_client=hub, backend=backend
        ),
        "look",
        images=["data:image/png;base64,AAAA"],
    )

    # **And the caller is told which source it was**, which is the half that was
    # missing: a reply that quietly carried fewer pictures than the call asked
    # for is the one thing a caller cannot detect for itself.
    assert result.data["refused"], "the refusal reaches the caller"
    assert "cannot read images" in result.data["refused"][0]

    # The model was asked with the text alone — nothing was encoded for it, so
    # there is no part a provider would reject — and the caller is told which
    # source was not attached, because a call whose pictures were fewer than it
    # asked for cannot tell by itself.
    messages = backend.calls[0][0]
    asked = without_prompt(harness_results(messages, CHECK_NEW_INPUT)[0])
    assert asked == "look"
    assert "data:image" not in asked
    assert not any(m.role == "user" and not is_opening(m) for m in messages), (
        "no media message was written for a refused image"
    )


def carries_an_image(messages) -> bool:
    """Whether a request would carry a picture — the one thing this fake refuses.

    Of *parts* and not of content: a message repaired by the drop is still a list
    of parts, and a list of text is what every provider accepts.
    """
    return any(
        isinstance(message.content, list)
        and any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for part in message.content
        )
        for message in messages
    )


def provider_refusal(message: str) -> ToolError:
    """What the agent reads when the model server reports the provider's refusal.

    `slife.plugins.llm.server_common.stream_chat` composes the detail (the SDK
    exception's name, its words, and the refusal clause), FastMCP puts its
    `Error calling tool` prefix on it, and the MCP client raises the text as a
    `ToolError` — the shape the agent server receives from the real backend.
    `vocabulary.provider_refused` is the reader of that clause; the LLM server
    tests hold the writer side.
    """
    return ToolError(
        "Error calling tool 'stream_chat': fake/model failed: "
        f"BadRequestError: {message}; {PROVIDER_REFUSED} (HTTP 400)"
    )


class RefusesImages(FakeBackend):
    """A provider that answers a request carrying an image with a 400.

    **Nothing is scripted for that call and none is consumed**, because the
    request itself is the failure: it is not one run's bad luck but the request
    every later run would send, which is what the repair is about.
    """

    def stream(self, messages, tools) -> Stream:
        if carries_an_image(messages):
            self.calls.append((list(messages), list(tools)))
            raise provider_refusal("400: You have uploaded an unsupported image")
        return super().stream(messages, tools)


@pytest.mark.asyncio
async def test_a_refused_image_does_not_end_the_conversation(context, hub) -> None:
    """The repair: the pixels go, the words stay, and the next run proceeds.

    What is wrong without it is not the failed run — that is recorded, and the
    person's own message stays in the conversation — but every run *after* it:
    the failed run's messages stay in the conversation and in the record, so a
    picture the provider refused is refused again by every request that
    follows.  The loop lives in the server process and outlives the
    terminal, so there is no restart that gets back to a usable conversation:
    that is the state this asserts against.
    """
    backend = RefusesImages(text_turn("the answer after"))
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    with pytest.raises(Exception, match="unsupported image") as failed:
        await send(server, "what is this?", images=["data:image/png;base64,AAAA"])
    # Told, rather than left to notice later that the picture stopped being sent.
    assert attachments.DROPPED_IMAGES in str(failed.value)

    answer = await send(server, "hi")

    assert answer.data["text"] == "the answer after"
    assert "user:what is this?" in prompts_seen(backend, 1)
    sent = next(
        m for m in backend.calls[1][0] if m.role == "user" and not is_opening(m)
    )
    assert sent.content[0]["type"] == "text"
    assert "image not stored" in sent.content[0]["text"]
    assert "data:image" not in sent.content[0]["text"], "the bytes are gone"


@pytest.mark.asyncio
async def test_a_transient_failure_keeps_the_picture_for_the_retry(
    context, hub, cabinet
) -> None:
    """**A failure the provider never answered is not a refused picture.**

    The repair exists for a picture the provider refuses — re-sent by every
    request that follows, refused every time.  A timeout (like a dropped
    connection, a rate limit or a 5xx) refused nothing: the next run may
    succeed, and the conversation keeps the picture.  Dropping it here would
    cost the person their attachment for a blip that was never about the image.

    The failed run is still recorded, so the cabinet keeps the picture and the
    next run's selection (§5.7: a rebuilt conversation is text plus
    references) carries its `[Image:…]` address — the picture was kept, not
    replaced by a "not stored" note the model could never attach again.
    """

    class TimesOutOverImages(FakeBackend):
        """A provider whose first call carrying an image times out."""

        def stream(self, messages, tools) -> Stream:
            if carries_an_image(messages) and not self.calls:
                self.calls.append((list(messages), list(tools)))
                raise ToolError(
                    "Error calling tool 'stream_chat': fake/model failed: "
                    "APITimeoutError: Request to example timed out after 5s; "
                    "the failure carries no HTTP status code"
                )
            return super().stream(messages, tools)

    backend = TimesOutOverImages(text_turn("the retry worked"))
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        cabinet_client=cabinet,
        backend=backend,
    )

    with pytest.raises(Exception, match="timed out") as failed:
        await send(server, "what is this?", images=["data:image/png;base64,AAAA"])
    assert attachments.DROPPED_IMAGES not in str(failed.value)

    answer = await send(server, "what is this again?")

    assert answer.data["text"] == "the retry worked"
    retried = next(
        m for m in backend.calls[-1][0] if m.role == "user" and not is_opening(m)
    )
    texts = [
        str(part.get("text") or "")
        for part in retried.content
        if isinstance(part, dict)
    ]
    reference = next(
        (text for text in texts if text.startswith(attachments.IMAGE_PREFIX)), ""
    )
    assert reference and '"key"' in reference, (
        "the picture is still on the conversation the retry sends, as its "
        "cabinet address"
    )
    assert "not stored" not in " ".join(texts)


@pytest.mark.asyncio
async def test_a_later_failure_keeps_a_stored_images_address(
    context, hub, cabinet
) -> None:
    """**A picture already in the cabinet comes back as its reference.**

    The first run's image is kept and the row holds `[Image:key]`.  A later
    run is refused and the repair drops every live picture — including that
    kept one, whose part is still in the live list.  Replacing it with "not
    stored" contradicted the row (and a restore) and took away the address the
    model attaches it from; the reference is what both already hold.
    """

    class RefusesOnTheSecondCall(FakeBackend):
        """A provider that answers once and then refuses the request."""

        def stream(self, messages, tools) -> Stream:
            if len(self.calls) == 1:
                self.calls.append((list(messages), list(tools)))
                raise provider_refusal("400: the request was refused")
            return super().stream(messages, tools)

    backend = RefusesOnTheSecondCall(text_turn("kept"), text_turn("after"))
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        cabinet_client=cabinet,
        backend=backend,
    )

    await send(server, "look", images=["data:image/png;base64,AAAA"])
    with pytest.raises(Exception, match="refused"):
        await send(server, "two")
    answer = await send(server, "three")

    assert answer.data["text"] == "after"
    sent = next(
        message
        for message in backend.calls[-1][0]
        if message.role == "user" and isinstance(message.content, list)
    )
    texts = [
        str(part.get("text") or "") for part in sent.content if isinstance(part, dict)
    ]
    reference = next(
        text for text in texts if text.startswith(attachments.IMAGE_PREFIX)
    )
    assert "not stored" not in " ".join(texts)
    assert '"key"' in reference, "the address is the cabinet key"


@pytest.mark.asyncio
async def test_the_attachment_report_names_what_went_in_and_what_did_not(
    context, hub, tmp_path: Path
) -> None:
    """The model's own call answers which sources it can now see.

    **The batch rule reaches the model as two lists**, and that is what makes it
    useful: one unreadable path among two must not read as a call that failed,
    because the fault is the file's and the other picture is attached.  A refusal
    carried in the *same* answer is also the only place the model can learn it —
    a request that quietly carried fewer pictures than it named is the one thing
    it cannot detect for itself.
    """
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"pretend png bytes")
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("ok")),
    )
    # A loop exists only for a conversation that has run, and this is the model
    # calling the tool inside a run of one.
    await send(server, "look")

    answer = await attach(server, [str(shot), str(tmp_path / "gone.png")])

    assert answer["attached"] == [str(shot)]
    assert len(answer["refused"]) == 1
    assert str(tmp_path / "gone.png") in answer["refused"][0]
    assert "no such file" in answer["refused"][0], "and why, not just which"


def marker_of(content: Any) -> dict[str, Any]:
    """The `[Image:…]` payload in a stored message's parts, or fail."""
    parts = (
        content if isinstance(content, list) else [{"type": "text", "text": content}]
    )
    text = next(
        str(part.get("text") or "")
        for part in parts
        if isinstance(part, dict) and str(part.get("text") or "").startswith("[Image:")
    )
    return json.loads(text[len("[Image:") : -1])


@pytest.mark.asyncio
async def test_a_kept_image_is_a_cabinet_reference_in_the_row(
    context, hub, cabinet
) -> None:
    """The row names the cabinet copy; the next run's context names it too.

    The image is a cabinet document, so the row is text plus an address
    rather than a note saying the picture is gone.  Recording does not rewrite
    the live list — the model is still reasoning about the pixels in this run —
    and the next run's selection rebuilds the conversation from the rows, so
    its model call carries the same `[Image:…]` reference the row holds.
    """
    backend = FakeBackend(text_turn("I see it"), text_turn("and again"))
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        cabinet_client=cabinet,
        backend=backend,
    )
    data = "data:image/png;base64,AAAA"
    await send(server, "what is this?", images=[data])
    await send(server, "and now?")

    live = next(
        m for m in backend.calls[1][0] if m.role == "user" and not is_opening(m)
    )
    assert isinstance(live.content, list)
    marker = marker_of(live.content)
    assert marker["key"].startswith("pictures/"), (
        "the rebuilt conversation carries the row's reference"
    )
    assert marker["mime"] == "image/png"

    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    row = next(
        row
        for row in answer.data["messages"]
        if row["message"]["role"] == "user"
        and isinstance(row["message"]["content"], list)
    )
    stored = row["message"]["content"]
    assert stored == live.content
    text = "".join(
        str(part.get("text") or "") for part in stored if isinstance(part, dict)
    )
    assert "data:image" not in text and "AAAA" not in text


@pytest.mark.asyncio
async def test_a_marker_key_attaches_the_image_again(context, hub, cabinet) -> None:
    """The reference is an address: `attach_image` takes its key.

    A rebuilt or restored conversation carries the marker instead of the
    picture, and the cabinet is how the picture comes back: the model calls
    `attach_image` with the reference's key during its next run, and the
    picture lands on that run's media user message.  No new syntax: the key is
    an ordinary source to the tool that already attaches images.
    """
    backend = FakeBackend(text_turn("I see it"))
    server = build_server(
        with_tool_load(default_config(), "attach_image"),
        context_client=context,
        hub_client=hub,
        cabinet_client=cabinet,
        backend=backend,
    )
    await send(server, "what is this?", images=["data:image/png;base64,AAAA"])

    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    row = next(
        row
        for row in answer.data["messages"]
        if row["message"]["role"] == "user"
        and isinstance(row["message"]["content"], list)
    )
    key = marker_of(row["message"]["content"])["key"]

    # The next run: the model reads the reference and attaches the key.
    backend._turns.extend(
        [
            ScriptedTurn(
                result=StreamChatResult(
                    text="",
                    tool_calls=(
                        ToolCall(
                            id="c1",
                            name="attach_image",
                            arguments={"sources": [key]},
                        ),
                    ),
                    stop_reason="tool_calls",
                )
            ),
            text_turn("I see it again"),
        ]
    )
    again = await send(server, "look again")
    assert again.data["text"] == "I see it again"

    # The call after the attach carries the picture as an image part, on the
    # media user message the tool appended.
    urls = [
        part["image_url"]["url"]
        for message in backend.calls[2][0]
        if message.role == "user"
        and not is_opening(message)
        and isinstance(message.content, list)
        for part in message.content
        if isinstance(part, dict) and part.get("type") == "image_url"
    ]
    assert any(url.startswith("data:image/png;base64,") for url in urls), (
        "the cabinet key came back as the picture"
    )


@pytest.mark.asyncio
async def test_an_interrupted_image_run_records_its_picture(
    context, hub, cabinet
) -> None:
    """The cabinet copy is what makes an interrupted run's picture durable.

    The run is interrupted mid-stream; it is still recorded like any other, and
    its media message goes into the cabinet — the row holds the `[Image:…]`
    reference, and the next run's selection rebuilds the conversation with the
    same reference, so the picture has an address to attach it again.
    """
    backend = FakeBackend(
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("continued"),
    )
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        cabinet_client=cabinet,
        backend=backend,
    )

    interrupted = asyncio.create_task(
        send(server, "look", images=["data:image/png;base64,AAAA"])
    )
    await wait_for_streams(backend)
    interrupted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await interrupted
    await send(server, "continue")

    live = next(
        m for m in backend.calls[1][0] if m.role == "user" and not is_opening(m)
    )
    assert isinstance(live.content, list)
    marker = marker_of(live.content)
    assert marker["key"].startswith("pictures/")

    async with Client(server) as client:
        answer = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
    row = next(
        row
        for row in answer.data["messages"]
        if row["message"]["role"] == "user"
        and isinstance(row["message"]["content"], list)
    )
    assert row["message"]["content"] == live.content


@pytest.mark.asyncio
async def test_an_interrupted_subagent_image_run_records_its_picture(
    context, hub, cabinet
) -> None:
    """The same rule on a subagent's own conversation and its own cabinet."""
    backend = FakeBackend(
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("continued"),
    )
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        cabinet_client=cabinet,
        backend=backend,
    )

    await create_subagent(server, "researcher")
    interrupted = asyncio.create_task(
        send(
            server,
            "look",
            subagent="researcher",
            images=["data:image/png;base64,AAAA"],
        )
    )
    await wait_for_streams(backend)
    interrupted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await interrupted
    await send(server, "continue", subagent="researcher")

    async with Client(server) as client:
        answer = await client.call_tool(
            "transcript", {"agent": DEFAULT_AGENT, "subagent": "researcher"}
        )
    row = next(
        row
        for row in answer.data["messages"]
        if row["message"]["role"] == "user"
        and isinstance(row["message"]["content"], list)
    )
    assert marker_of(row["message"]["content"])["key"].startswith("pictures/")


def refusing_store() -> tuple[FastMCP, dict[str, Any]]:
    """A context store that refuses its next record and accepts after.

    The `restore`/`rebuild` shapes are the shipped kind's; `remember` is the
    refusal under test.  A counter rather than an always-refusing store, because
    the run *after* the failed one has to be recordable for the test to see what
    the conversation holds.
    """
    stub = FastMCP("context-stub")

    @stub.tool
    async def restore(
        agent: str, messages: list[dict], subagent: str = ""
    ) -> dict[str, Any]:
        return {"messages": messages, "state": {"kept": []}, "rows": []}

    @stub.tool
    async def rebuild(
        agent: str,
        messages: list[dict],
        state: dict[str, Any] | None = None,
        subagent: str = "",
        model: str = "",
        carried: int = 0,
        publish: bool = True,
        context_tokens: int = 0,
        prompt_window: int = 0,
    ) -> dict[str, Any]:
        return {
            "messages": messages,
            "state": state or {"kept": []},
            "changed": False,
            "kept": 0,
            "in_hand": 0,
            "running": carried,
            "recalled_messages": 0,
            "outside": 0,
            "screen_kept": 0,
            "screen_offered": 0,
            "final_keep": len(messages),
            "trimmed": 0,
            "rerank": "",
            "screen": "",
            "decision": "",
            "reason": "",
            "tokens": "",
        }

    state = {"refuse_next": True, "next_id": 1}

    @stub.tool
    async def remember(
        agent: str,
        messages: list[dict],
        subagent: str = "",
        token_count: int = 0,
        context_tokens: int = 0,
        usage: dict[str, int] | None = None,
        who_helped: str = "",
        what_model: str = "",
        channel: str = "",
        summary: str = "",
        tags: str = "",
        created_at: str = "",
        completed_at: str = "",
    ) -> dict[str, Any]:
        if state["refuse_next"]:
            state["refuse_next"] = False
            raise ToolError("this store refuses the request")
        start = state["next_id"]
        ids = list(range(start, start + len(messages)))
        state["next_id"] = start + len(messages)
        return {"message_ids": ids}

    return stub, state


@pytest.mark.asyncio
async def test_a_refused_record_fails_the_run_and_rolls_it_back(context, hub) -> None:
    """A run the store will not write is a hard failure, not a silent memory.

    The live list is rolled back to the prefix the run began on: a later run
    must not run on a message no keep-list can name.  The same rule holds for an
    agent's own conversation and for a subagent's.
    """
    stub, state = refusing_store()

    async with Client(stub) as store:
        for subagent in ("", "researcher"):
            state["refuse_next"] = True
            backend = FakeBackend(text_turn("first"), text_turn("second"))
            server = build_server(
                default_config(), context_client=store, hub_client=hub, backend=backend
            )
            if subagent:
                await create_subagent(server, subagent)
            with pytest.raises(Exception, match="refuses the request"):
                await send(server, "one", subagent=subagent)
            await send(server, "two", subagent=subagent)
            assert prompts_seen(backend, 1) == ["user:two"], (
                f"the unrecorded run was not rolled back for {subagent!r}"
            )


@pytest.mark.asyncio
async def test_a_refused_record_logs_the_run_as_failed(
    context, hub, caplog: pytest.LogCaptureFixture
) -> None:
    """**The run's one line must say what the caller is about to be told.**

    The refusal branch raises from the `else` of the try/except that captures a
    failure, so `failure` stayed `None`: the log said `stop=stop` about a run
    whose messages were rolled back and whose caller raised.
    """
    stub, _state = refusing_store()

    async with Client(stub) as store:
        server = build_server(
            default_config(),
            context_client=store,
            hub_client=hub,
            backend=FakeBackend(text_turn("first")),
        )
        with caplog.at_level("INFO", logger="slife.plugins.agent.core"):
            with pytest.raises(Exception, match="refuses the request"):
                await send(server, "one")

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("run_done ")
    ]
    assert len(lines) == 1, caplog.text
    assert "stop=failed" in lines[0]
    assert "refuses the request" in lines[0], "and the refusal's own words are there"


@pytest.mark.asyncio
async def test_a_refused_record_of_an_interrupted_run_rolls_it_back(
    context, hub
) -> None:
    """The interrupted path applies the same rule: no row, no message.

    The interruption's write happens after its caller is gone, so the record
    attempt is where the refusal is seen — and it rolls the tail back before
    the next run runs.
    """
    stub, _state = refusing_store()
    backend = FakeBackend(
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn("second"),
    )
    async with Client(stub) as store:
        server = build_server(
            default_config(), context_client=store, hub_client=hub, backend=backend
        )
        interrupted = asyncio.create_task(send(server, "one"))
        await wait_for_streams(backend)
        interrupted.cancel()
        with pytest.raises(asyncio.CancelledError):
            await interrupted
        await send(server, "two")

    assert prompts_seen(backend, 1) == ["user:two"], (
        "the unrecorded interrupted run was rolled back"
    )


@pytest.mark.asyncio
async def test_a_refused_image_keep_fails_the_run(context, hub) -> None:
    """The cabinet is a hard failure too, and leaves no half-recorded run."""
    stub = FastMCP("cabinet-stub")

    @stub.tool
    async def image_save(url: str) -> dict[str, Any]:
        raise ToolError("the cabinet refuses the image")

    backend = FakeBackend(text_turn("I see it"), text_turn("continued"))
    async with Client(stub) as keeper:
        server = build_server(
            default_config(),
            context_client=context,
            hub_client=hub,
            cabinet_client=keeper,
            backend=backend,
        )
        with pytest.raises(Exception, match="refuses the image"):
            await send(server, "look", images=["data:image/png;base64,AAAA"])
        await send(server, "continue")

    assert prompts_seen(backend, 1) == ["user:continue"], (
        "the run whose image could not be kept is not in the conversation"
    )


@pytest.mark.asyncio
async def test_a_model_that_cannot_read_images_is_refused_by_name(context, hub) -> None:
    """The refusal is the tool's, and it is the tool the model called.

    The config listing only `text` under `input` is the config saying so, and the
    alternative is a model that quietly ignores what it was handed.  Nothing was
    attached, so this is a refusal of the call rather than a fact about the
    batch: the model's declared input is enough to refuse it before there is
    anything to encode.
    """
    from slife.libs.host.config import ProviderSettings

    text_only = replace(
        default_config(),
        providers={
            "deepseek": ProviderSettings(
                api="openai-completions",
                base_url="https://example.test",
                api_key_ref="x",
                models={"deepseek-flash": ModelSettings(model="deepseek-flash")},
            )
        },
    )
    server = build_server(
        text_only,
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("ok")),
    )
    await send(server, "look")

    with pytest.raises(ToolError, match="cannot read images"):
        await attach(server, ["data:image/png;base64,AAAA"])


@pytest.mark.asyncio
async def test_the_models_own_attachment_is_repaired_the_same_way(context) -> None:
    """The route the report came in on: `attach_image`, then a refused call.

    Nothing here distinguishes a picture the model attached from one a caller
    passed — the repair works on the conversation rather than on who put the
    picture in it — and that is the property worth having, since naming a file
    in a sentence is the way a person actually sends one.
    """
    backend = RefusesImages(
        ScriptedTurn(
            result=StreamChatResult(
                text="let me look",
                tool_calls=(
                    ToolCall(
                        id="c1",
                        name="attach_image",
                        arguments={"sources": ["data:image/png;base64,AAAA"]},
                    ),
                ),
                stop_reason="tool_calls",
            )
        ),
        text_turn("a cat, and the next turn works"),
    )
    base = default_config()
    hub_client, server = wired(
        backend,
        context,
        with_tool_load(base, "attach_image"),
    )

    async with hub_client:
        await wait_until_settled(hub_client)
        with pytest.raises(Exception, match="unsupported image"):
            await send(server, "看看这张图 D:\\shots\\a.png")
        answer = await send(server, "hi")

    assert answer.data["text"] == "a cat, and the next turn works"


@pytest.mark.asyncio
async def test_a_failure_with_no_image_anywhere_is_raised_as_it_was(
    context, hub
) -> None:
    """The repair stays quiet when there is nothing to repair.

    One handler catches every failure, so this is the branch that keeps an
    ordinary one ordinary: a sentence about pictures on a run that never had one
    is the system explaining a thing that did not happen.
    """

    class Refusing(FakeBackend):
        """The `:932` shape: a model call that fails the way a 500 does."""

        def stream(self, messages, tools) -> Stream:
            self.calls.append((list(messages), list(tools)))
            raise RuntimeError("the provider answered 500")

    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=Refusing()
    )

    with pytest.raises(Exception, match="500") as failed:
        await send(server, "one")

    assert attachments.DROPPED_IMAGES not in str(failed.value)


# --- the system prompt -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_system_prompt_is_rendered_with_the_loops_own_agent_name(
    context, hub
) -> None:
    """The shipped prompt, personalised by whoever the loop belongs to.

    Rendered when the loop is opened rather than once at startup, because the
    agent name is a property of the *loop* — the server is shared, so two
    instances are two names asking one process.  Rendering at startup would hand
    the first caller's name to everybody, which is the failure this asserts
    against.
    """
    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="ok")),
        ScriptedTurn(result=StreamChatResult(text="ok")),
    )
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=backend,
    )

    await send(server, "hello", agent="jack")
    await send(server, "hello", agent="jill")

    assert backend.calls[0][0][0].content.startswith("You are jack,")
    assert backend.calls[1][0][0].content.startswith("You are jill,")


@pytest.mark.asyncio
async def test_the_prompt_knows_whether_anybody_is_watching(context, hub) -> None:
    """Three states of one question, and the third is the interesting one.

    `_approve` is a courtesy extended to somebody who is there, and the model is
    what decides whether to use it: nothing in the machinery branches on being
    unattended, so the prompt is where an unattended agent has to be able to find
    out (`slife --headless`, SDD §10.5).  **And the server is what has to find
    it out**, in a process that never saw that command line: the question is not
    about this call (`watched`) but about who is holding the agent's name, which
    is what the claim records.

    The third case is the one a narrower reading would miss: **nobody is running
    under that name at all** is the same situation, not a fourth thing — a peer
    asking something of an agent with no window is told that there is nobody,
    rather than served by a conversation nobody is running (`slife.libs.harness.handover`).
    """
    from slife.libs.host.runtime import AgentClaim, clear_claim, write_claim

    async def prompt_with(claim: AgentClaim | None) -> str:
        clear_claim(DEFAULT_AGENT)
        if claim is not None:
            write_claim(claim)
        backend = answering("ok")
        server = build_server(
            default_config(),
            context_client=context,
            hub_client=hub,
            backend=backend,
        )
        await send(server, "hi")
        return backend.calls[0][0][0].content

    unattended = await prompt_with(AgentClaim.now(DEFAULT_AGENT, headless=True))
    attended = await prompt_with(AgentClaim.now(DEFAULT_AGENT))
    nobody = await prompt_with(None)

    assert "Nobody is watching this conversation" in unattended
    assert "Nobody is watching this conversation" not in attended
    assert "Nobody is watching this conversation" in nobody


@pytest.mark.asyncio
async def test_a_headless_prompt_names_its_reply_tools_not_their_schema(
    context, hub
) -> None:
    """The unattended sentence points a reply at the sender's tool.

    **A headless window has nobody to read prose** (`slife --headless`,
    SDD §10.5): what reaches it came from a peer, a channel or a schedule, so
    the answer has to leave the way the sender can receive it.  The prompt names
    the tools; the arguments — `outcome`, `message_type` — stay in the tool
    descriptions, exactly as they do for a subagent
    (`test_a_subagents_prompt_names_its_reply_tools_not_their_schema`).
    """
    from slife.libs.host.runtime import AgentClaim, clear_claim, write_claim

    clear_claim(DEFAULT_AGENT)
    write_claim(AgentClaim.now(DEFAULT_AGENT, headless=True))
    try:
        backend = answering("ok")
        server = build_server(
            default_config(), context_client=context, hub_client=hub, backend=backend
        )
        await send(server, "hi")
        prompt = backend.calls[0][0][0].content
    finally:
        clear_claim(DEFAULT_AGENT)

    assert "peer_agent_task_response" in prompt
    assert "peer_agent_send_message" in prompt
    assert "peer_agent_continue_task" in prompt
    assert "peer_agent_broadcast" in prompt
    assert "peer_agent_group_send_message" in prompt
    assert "channel's own send tool" in prompt
    assert "message_type" not in prompt


# --- the streaming contract --------------------------------------------------


async def send_with_progress(
    server: FastMCP,
    prompt: str,
    handler,
    *,
    agent: str = DEFAULT_AGENT,
    channel: str = "tui",
    **arguments,
):
    async with Client(server) as client:
        return await client.call_tool(
            "send_message",
            {"agent": agent, "prompt": prompt, "channel": channel, **arguments},
            progress_handler=handler,
        )


@pytest.mark.asyncio
async def test_a_message_needs_a_channel(context, hub) -> None:
    """**An empty channel is refused**: every input names where it came from."""
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    async with Client(server) as client:
        for channel in ("", "   "):
            with pytest.raises(ToolError, match="needs a channel"):
                await client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "hi", "channel": channel},
                )


@pytest.mark.asyncio
async def test_events_arrive_as_progress_notifications(context, hub) -> None:
    # **A tool that is already in the list**, because this test also asserts
    # that the count is the hub's list: `skill_list` is loaded on demand, and a
    # call to it would change the list between the two counts (the harness
    # loads every catalogued name a call uses).  `tool_search` is always loaded.
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(
                    ToolCall(
                        id="c1",
                        name="tool_search",
                        arguments={"sentences": ["anything"]},
                    ),
                ),
                stop_reason="tool_calls",
            ),
            chunks=[Chunk(text="checking")],
        ),
        ScriptedTurn(
            result=StreamChatResult(text="It is 42.", stop_reason="stop"),
            chunks=[Chunk(text="It is 42.")],
        ),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    seen: list[RunEvent] = []

    async def on_progress(progress, total, message):
        event = decode(message or "")
        assert event is not None, f"not one of our payloads: {message!r}"
        seen.append(event)

    await send_with_progress(server, "what is 6*7?", on_progress)

    kinds = [type(e).__name__ for e in seen]
    # The selection's report comes first — the harness tool's answer the person
    # sees before any model call — then the tool count: it is what the
    # request's list was.
    assert kinds[0] == "MessageCutIn"
    assert "ToolsCounted" in kinds
    assert "TextDelta" in kinds
    assert "ToolCallStarted" in kinds
    assert "ToolCallFinished" in kinds
    assert kinds[-1] == "RunFinished"

    # **The size of the catalogue, not the length of the list beside it.**
    # This run's model list is the hub's loaded set, which is a handful; the
    # count is the hub's own whole-catalogue answer, and it is asked again with
    # each model call — two of them here.
    counted = [event for event in seen if isinstance(event, ToolsCounted)]
    catalogued = await hub.call_tool("list_tools", {})
    assert [event.total for event in counted] == [catalogued.data["total"]] * 2
    # The request's list is the hub's list: every model tool, the background
    # pair included, is a catalogue row and nothing is added beside it.
    assert [event.loaded for event in counted] == [len(catalogued.data["tools"])] * 2

    finished = seen[-1]
    assert finished.text == "It is 42."  # type: ignore[union-attr]
    assert finished.iterations == 2  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_burst_of_text_deltas_arrives_coalesced(context, hub) -> None:
    """A token-at-a-time stream reaches the caller as fewer notifications.

    The leading delta goes out at once and the rest of the run is held for
    `pacing.delta_coalesce`, then flushed before the run's next event, so the
    display gets the text without one notification per token.
    """
    text = "abcdefgh"
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(text=text, stop_reason="stop"),
            chunks=[Chunk(text=piece) for piece in text],
        )
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    seen: list[RunEvent] = []

    async def on_progress(progress, total, message):
        event = decode(message or "")
        if event is not None:
            seen.append(event)

    await send_with_progress(server, "x", on_progress)

    deltas = [event for event in seen if isinstance(event, TextDelta)]
    assert deltas[0] == TextDelta("a"), "the leading delta is not held"
    assert "".join(event.text for event in deltas) == text
    assert len(deltas) < len(text), "the burst did not coalesce"
    last_text = max(i for i, event in enumerate(seen) if isinstance(event, TextDelta))
    finished = next(i for i, event in enumerate(seen) if isinstance(event, RunFinished))
    assert last_text < finished, "a delta leaked past the run's end"


@pytest.mark.asyncio
async def test_held_deltas_are_flushed_while_the_provider_is_quiet(
    context, hub
) -> None:
    """The window is a time bound, not only a boundary: a held run reaches the
    caller while the model stream waits for its next token."""
    release = asyncio.Event()

    class Gated:
        name = "gated"

        def stream(self, messages, tools):
            async def chunks():
                yield Chunk(text="he")
                yield Chunk(text="llo")
                await release.wait()

            async def result():
                await release.wait()
                return StreamChatResult(text="hello", stop_reason="stop")

            return Stream(chunks=chunks(), result=result())

    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=Gated()
    )
    deltas: list[TextDelta] = []
    held = asyncio.Event()

    async def on_progress(progress, total, message):
        event = decode(message or "")
        if isinstance(event, TextDelta):
            deltas.append(event)
            if "".join(one.text for one in deltas) == "hello":
                held.set()

    turn = asyncio.create_task(send_with_progress(server, "x", on_progress))
    try:
        await asyncio.wait_for(held.wait(), timeout=60)
    finally:
        release.set()
    await turn

    assert [one.text for one in deltas] == ["he", "llo"]


@pytest.mark.asyncio
async def test_a_rebuild_hop_that_fails_is_not_asked_again(context, hub) -> None:
    """**The run's automatic selection is one attempt, not one per boundary.**

    The flag must be set before the hub hop, not by the tool's body on the far
    side: a hop that fails never reaches the body, so the next boundary would
    ask again and write an error pair per iteration.  This run makes two model
    calls; the stub counts the attempts and must see one.
    """
    reached: list[str] = []

    class FailingSelect:
        """The hub client, failing the selection hop before the tool body."""

        def __init__(self, hub: Any) -> None:
            self.hub = hub

        async def call_tool(
            self, name: str, arguments: dict[str, Any] | None = None, **kwargs: Any
        ) -> Any:
            if name == "call_tool" and (arguments or {}).get("name") == CONTEXT_SELECT:
                reached.append(CONTEXT_SELECT)
                raise RuntimeError("the context server is down")
            return await self.hub.call_tool(name, arguments, **kwargs)

    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="",
                tool_calls=(
                    ToolCall(
                        id="c1",
                        name="tool_search",
                        arguments={"sentences": ["anything"]},
                    ),
                ),
                stop_reason="tool_calls",
            )
        ),
        ScriptedTurn(result=StreamChatResult(text="done", stop_reason="stop")),
    )
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=FailingSelect(hub),
        backend=backend,
    )
    result = await send(server, "one")

    assert result.data["text"] == "done"
    assert reached == [CONTEXT_SELECT], f"one attempt for the run (reached={reached})"


@pytest.mark.asyncio
async def test_a_catalogued_tool_is_loaded_and_run_without_a_load_call(
    context, hub
) -> None:
    """**The harness invokes the load; the model does not spend a call on it.**

    `skill_list` is a catalogue row outside the request's list.  The run loads
    it, runs it, and the next request advertises it — no `func_tool_load` call
    of the model's own.
    """
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(ToolCall(id="c1", name="skill_list", arguments={}),),
                stop_reason="tool_calls",
            ),
            chunks=[Chunk(text="checking")],
        ),
        ScriptedTurn(
            result=StreamChatResult(text="done.", stop_reason="stop"),
            chunks=[Chunk(text="done.")],
        ),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    seen: list[RunEvent] = []

    async def on_progress(progress, total, message):
        event = decode(message or "")
        if event is not None:
            seen.append(event)

    await send_with_progress(server, "list the skills", on_progress)

    finished = [event for event in seen if isinstance(event, ToolCallFinished)]
    assert finished and finished[0].ok is True, "the tool ran, not the load hint"
    assert "skill_list" in {spec.name for spec in backend.calls[1][1]}
    listed = await hub.call_tool("list_tools", {})
    assert "skill_list" in {tool["name"] for tool in listed.data["tools"]}


@pytest.mark.asyncio
async def test_a_catalogued_tool_runs_even_when_its_arguments_do_not_fit(
    context, hub
) -> None:
    """**The catalogue row is not a schema gate; the tool's server is the judge.**

    A model that knows a tool from its history may name it with arguments an
    older build taught it — `peer_agent_send_message(agent_name=…)` where the
    declaration says `agent`.  Refusing here told the model to load a tool it
    had already named, and the load was the whole next step: it wasted the
    round trip and answered nothing.  The harness loads the tool and dispatches
    the call, so the tool's own refusal names the argument it got wrong, and
    the next request carries the declaration the model should have used.
    """
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(
                    ToolCall(id="c1", name="skill_list", arguments={"unexpected": "x"}),
                ),
                stop_reason="tool_calls",
            ),
            chunks=[Chunk(text="checking")],
        ),
        ScriptedTurn(
            result=StreamChatResult(text="done.", stop_reason="stop"),
            chunks=[Chunk(text="done.")],
        ),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    seen: list[RunEvent] = []

    async def on_progress(progress, total, message):
        event = decode(message or "")
        if event is not None:
            seen.append(event)

    await send_with_progress(server, "list the skills", on_progress)

    finished = [event for event in seen if isinstance(event, ToolCallFinished)]
    assert finished and finished[0].ok is False, "the tool ran and refused it"
    assert "Unexpected keyword argument" in finished[0].result_preview
    assert "load it with func_tool_load" not in finished[0].result_preview
    assert "skill_list" in {spec.name for spec in backend.calls[1][1]}


@pytest.mark.asyncio
async def test_progress_values_are_a_monotonic_counter(context, hub) -> None:
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=tool_then_answer(),
    )
    values: list[float] = []

    async def on_progress(progress, total, message):
        values.append(progress)
        assert total is None, "inventing a total would render a fake percentage"

    await send_with_progress(server, "x", on_progress)

    assert values == sorted(values)
    assert len(set(values)) == len(values)


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_a_broken_observer_does_not_lose_the_message(
    context, hub, monkeypatch
) -> None:
    """A UI that throws must not end a run — the server's own events included.

    The server's own `ToolsCounted` is reported *before* the run's first model
    call, so an exception from the observer there would land before the prompt
    has been answered or recorded: it would propagate out of `send_message`, the
    caller would be told the run failed, and the message would be gone — nowhere
    in the conversation and nowhere in the log.  `emit` is the seam that swallows
    it, and the server raises its events through it for exactly this reason;
    the same observer failing on a `TextDelta` is swallowed one layer down.
    """
    from slife.plugins.agent import core as core_module

    class Broken:
        """An observer whose progress stream is closed: every report throws."""

        def __init__(self, _item: Any, **_options: Any) -> None: ...

        async def on_event(self, _event: RunEvent) -> None:
            raise RuntimeError("the progress stream is closed")

        def close(self) -> None:
            return None

    monkeypatch.setattr(core_module, "RunObserverImpl", Broken)

    backend = FakeBackend(text_turn("the answer"))
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    result = await send(server, "one")

    assert result.data["text"] == "the answer"
    # The message survived with it: it reached the model, which is the half a
    # raise from the emission would have destroyed.
    assert prompts_seen(backend) == ["user:one"]


@pytest.mark.asyncio
async def test_an_approval_request_that_cannot_be_written_refuses_the_call(
    context, hub, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """**A request nobody was told about is a call nobody may wait for.**

    The request is announced to whoever is watching before the run waits for
    the answer, and a broken stream throws from that announcement.  Swallowing
    the throw would protect the run but leave it parked on a future no client
    saw: the approval has no deadline, so that run never ends.  The emission's
    answer is read — a request that could not be written, or one not answered
    within `deliver.approval`, refuses the call and the run goes on.
    """
    from slife.plugins.agent import core as core_module

    class Broken:
        def __init__(self, _item: Any, **_options: Any) -> None: ...

        async def on_event(self, _event: RunEvent) -> None:
            raise RuntimeError("the progress stream is closed")

        def close(self) -> None:
            return None

    monkeypatch.setattr(core_module, "RunObserverImpl", Broken)
    caplog.set_level(logging.WARNING, logger="slife.libs.agent.events")

    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(
                    ToolCall(id="c1", name="skill_list", arguments={"_approve": True}),
                ),
                stop_reason="tool_calls",
            ),
            chunks=[Chunk(text="checking")],
        ),
        text_turn("done"),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    # **Bounded, because the way this fails is a run that never ends.**  The
    # run is watched, so it asks; the stream is broken, so nobody can answer.
    turn = await asyncio.wait_for(
        send(server, "one", watched=True),
        timeout=_T.timeouts.deliver.approval,  # timeouts: the defect was having no bound
    )
    assert turn.data["text"] == "done"

    # The model was told the call was refused, so the run is a model's answer
    # and not a hang; and nothing is left waiting for an answer that would be
    # late by now.
    assert any(DENIED in line for line in prompts_seen(backend, 1)), (
        "the unemitted approval did not refuse the call"
    )
    assert any(
        "observer failed on ToolApprovalRequested" in record.getMessage()
        for record in caplog.records
    )
    async with Client(server) as client:
        answer = await client.call_tool(
            "answer_approval",
            {"agent": DEFAULT_AGENT, "request_id": "c1", "approved": True},
        )
    assert answer.data["answered"] is False, "a future was left waiting"


@pytest.mark.asyncio
async def test_an_approval_answer_names_the_request_not_the_reused_call_id(
    context, hub
) -> None:
    """**A call id is not unique over time, so it is not the answer's key.**

    The provider's ids restart with every response; an answer that names `c1`
    may belong to a call from a run that has ended, and it must not decide a
    later question.  The request carries its own token, the window sends it
    back, and the id alone answers nothing (SDD §10.3).
    """
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(
                    ToolCall(id="c1", name="skill_list", arguments={"_approve": True}),
                ),
                stop_reason="tool_calls",
            ),
            chunks=[Chunk(text="checking")],
        ),
        text_turn("done"),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    asked = asyncio.Event()
    request_id = ""

    async def on_progress(progress, total, message) -> None:
        nonlocal request_id
        event = decode(message or "")
        if isinstance(event, ToolApprovalRequested):
            request_id = event.request_id
            asked.set()

    # **The bounds are the design's, not a budget.**  What this test is about is
    # the token, not speed: the run reaches the request through the hub's own
    # round trips, and `deliver.approval` is the only duration the handshake
    # promises — a shorter number is a fast runner's luck.  A real hang still
    # ends the job at faulthandler's bound (`pyproject.toml`) with every stack.
    sending = asyncio.create_task(
        send_with_progress(server, "one", on_progress, watched=True)
    )
    try:
        await asyncio.wait_for(
            asked.wait(),
            timeout=_T.timeouts.deliver.approval,  # timeouts: the handshake's bound
        )
        assert request_id and request_id != "c1", (
            "the request must carry a token of its own"
        )
        async with Client(server) as client:
            late = await client.call_tool(
                "answer_approval",
                {"agent": DEFAULT_AGENT, "request_id": "c1", "approved": True},
            )
            assert late.data["answered"] is False, "the call id answered a request"
            taken = await client.call_tool(
                "answer_approval",
                {"agent": DEFAULT_AGENT, "request_id": request_id, "approved": True},
            )
            assert taken.data["answered"] is True
        turn = await asyncio.wait_for(
            sending,
            timeout=_T.timeouts.deliver.approval,  # timeouts: the handshake's bound
        )
    finally:
        sending.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sending

    assert turn.data["text"] == "done"


def _org_config():
    """A home whose default agent took the post `approver` in profile `acme`."""
    from slife.libs.host.config import PostSettings
    from slife.libs.host.runtime import AgentClaim, write_claim

    write_claim(AgentClaim.now(DEFAULT_AGENT, post="approver", post_profile="acme"))
    return replace(
        default_config(),
        organization=OrganizationSettings(
            profiles={
                "acme": ProfileSettings(
                    posts={"approver": PostSettings(description="the approval post")}
                )
            },
        ),
    )


def _one_tool_call(arguments: dict[str, Any]) -> FakeBackend:
    return FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(ToolCall(id="c1", name="skill_list", arguments=arguments),),
                stop_reason="tool_calls",
            ),
            chunks=[Chunk(text="checking")],
        ),
        text_turn("done"),
    )


@pytest.mark.asyncio
async def test_a_classic_post_target_is_refused_not_asked_locally(context, hub) -> None:
    """**A classic profile has no posts**, and a string must not become "ask me".

    The classic schema advertises a boolean; a model that writes a post name
    anyway gets a sentence, and no local window is bothered.
    """
    backend = _one_tool_call({"_approve": "ceo"})
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    turn = await send(server, "one", watched=True)

    assert turn.data["text"] == "done"
    seen = "\n".join(prompts_seen(backend, 1))
    assert "has no posts" in seen


@pytest.mark.asyncio
async def test_an_org_headless_local_approval_is_refused_at_once(context, hub) -> None:
    """**Nobody is there, so the call is not parked for ten minutes.**

    The org profile reads the staffing fact at the approval: a headless claim
    refuses the local request immediately and names the delegation spelling.
    The staffing read comes before the unwatched grant, because a headless
    window cannot answer — it declares its runs `watched=false` (§7.7) — and
    an unattended post refuses a local request whether or not anybody could
    have been asked.
    """
    from slife.libs.host.runtime import AgentClaim, clear_claim, write_claim

    backend = _one_tool_call({"_approve": True})
    server = build_server(
        _org_config(), context_client=context, hub_client=hub, backend=backend
    )
    write_claim(
        AgentClaim.now(
            DEFAULT_AGENT,
            headless=True,
            post="approver",
            post_profile="acme",
        )
    )
    try:
        turn = await send(server, "one")
    finally:
        clear_claim(DEFAULT_AGENT)

    assert turn.data["text"] == "done"
    seen = "\n".join(prompts_seen(backend, 1))
    assert "unattended" in seen
    assert 'delegate with `_approve: "<post>"`' in seen


@pytest.mark.asyncio
async def test_a_classic_unwatched_approval_runs_without_asking(context, hub) -> None:
    """**A channel with no person behind it does not ask and the call runs.**

    A headless window declares its runs unwatched (§7.7) and a subagent's
    runs are never watched, so both take this branch: `_approve: true` runs
    the call rather than parking on a prompt nobody can answer.
    """
    backend = _one_tool_call({"_approve": True})
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    turn = await send(server, "one")

    assert turn.data["text"] == "done"
    seen = "\n".join(prompts_seen(backend, 1))
    assert DENIED not in seen


@pytest.mark.asyncio
async def test_a_subagents_background_result_returns_to_its_own_conversation(
    context, hub
) -> None:
    """**A subagent's background call answers the subagent, not its maker.**

    A headless agent's finished `_async` call becomes a run of its own
    conversation; a subagent has no window to hand it to, so the agent server
    runs the same run on the subagent's own conversation — the maker did not
    make the call, and a result about a tool it never ran would be a puzzle,
    not news.
    """
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(
                    ToolCall(
                        id="c1",
                        name="skill_list",
                        arguments={"_async": True},
                    ),
                ),
                stop_reason="tool_calls",
            )
        ),
        text_turn("noted"),
        text_turn("saw the result"),
    )
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    await create_subagent(server, "researcher")

    turn = await send(server, "one", subagent="researcher")
    assert turn.data["text"] == "noted"

    async def landed() -> bool:
        async with Client(server) as client:
            answer = await client.call_tool(
                "transcript",
                {"agent": DEFAULT_AGENT, "subagent": "researcher"},
            )
            maker = await client.call_tool("transcript", {"agent": DEFAULT_AGENT})
        return (
            "[AgentToolResult:" in json.dumps(answer.data["messages"])
            and maker.data["messages"] == []
        )

    deadline = time.monotonic() + 60  # timeouts: a test's patience, in short polls
    while time.monotonic() < deadline:
        if await landed():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(
        "the background result never reached the subagent's own conversation"
    )


@pytest.mark.asyncio
async def test_a_subagent_keeps_the_classic_approval_branch_in_an_org_home(
    context, hub
) -> None:
    """**A subagent is not a post** (SDD §4.5), so an org home does not change
    its `_approve`: the local request runs (its run is never watched) and a
    post target is refused as a classic profile refuses it, never delegated."""
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(
                    ToolCall(id="c1", name="skill_list", arguments={"_approve": True}),
                ),
                stop_reason="tool_calls",
            )
        ),
        text_turn("done"),
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(
                    ToolCall(
                        id="c2", name="skill_list", arguments={"_approve": "approver"}
                    ),
                ),
                stop_reason="tool_calls",
            )
        ),
        text_turn("done"),
    )
    server = build_server(
        _org_config(), context_client=context, hub_client=hub, backend=backend
    )
    await create_subagent(server, "researcher")

    first = await send(server, "one", subagent="researcher")
    second = await send(server, "two", subagent="researcher")

    assert first.data["text"] == "done" and second.data["text"] == "done"
    assert DENIED not in "\n".join(prompts_seen(backend, 1))
    assert "has no posts" in "\n".join(prompts_seen(backend, 3))


@pytest.mark.asyncio
async def test_an_org_post_cannot_approve_its_own_call(context, hub) -> None:
    backend = _one_tool_call({"_approve": "approver"})
    server = build_server(
        _org_config(), context_client=context, hub_client=hub, backend=backend
    )

    turn = await send(server, "one", watched=True)

    assert turn.data["text"] == "done"
    seen = "\n".join(prompts_seen(backend, 1))
    assert "cannot approve its own call" in seen


@pytest.mark.asyncio
async def test_leaving_a_post_mid_run_re_renders_the_system_prompt(
    context, hub
) -> None:
    """**The charter paragraph is part of the prompt, so leaving re-renders it.**

    `peer_agent_take_post` changes the claim while the conversation is open;
    the next run must not leave the model told it still holds the role.  The
    prompt is rebuilt from the claim, and the pair the loop remembers is what
    decides that an unchanged run re-reads nothing.
    """
    from slife.libs.host.runtime import AgentClaim, write_claim

    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="one")),
        ScriptedTurn(result=StreamChatResult(text="two")),
    )
    server = build_server(
        _org_config(), context_client=context, hub_client=hub, backend=backend
    )

    await send(server, "one", watched=True)
    write_claim(AgentClaim.now(DEFAULT_AGENT))  # clocked off
    await send(server, "two", watched=True)

    def system_prompt(call: int) -> str:
        return "\n".join(
            message.content
            for message in backend.calls[call][0]
            if message.role == "system"
        )

    assert "the approval post" in system_prompt(0)
    assert "the approval post" not in system_prompt(1)


@pytest.mark.asyncio
async def test_a_staffing_snapshot_reaches_the_prompt_and_refreshes(
    context, hub
) -> None:
    """**The prompt's staffing sentence follows the mesh's snapshot.**

    The first run reads the file the peer plugin wrote; a peer clocks in, the
    plugin rewrites it, and the next run re-renders the sentence — without the
    model calling a tool.
    """
    from slife.libs.host import organization_doc

    backend = FakeBackend(
        ScriptedTurn(result=StreamChatResult(text="one")),
        ScriptedTurn(result=StreamChatResult(text="two")),
    )
    server = build_server(
        _org_config(), context_client=context, hub_client=hub, backend=backend
    )
    organization_doc.write_roster(
        "localhost",
        1883,
        "default",
        "default",
        "acme",
        {"approver": {"agent": "", "status": "unfilled"}},
    )

    await send(server, "one", watched=True)
    organization_doc.write_roster(
        "localhost",
        1883,
        "default",
        "default",
        "acme",
        {"approver": {"agent": DEFAULT_AGENT, "status": "online"}},
    )
    await send(server, "two", watched=True)

    def system_prompt(call: int) -> str:
        return "\n".join(
            message.content
            for message in backend.calls[call][0]
            if message.role == "system"
        )

    assert "approver — unfilled" in system_prompt(0)
    assert f"{DEFAULT_AGENT} (online)" in system_prompt(1)
    assert "approver — unfilled" not in system_prompt(1)


class FakeA2A:
    """The a2a server's private approval call, answered by the test."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(
        self, name: str, arguments: dict[str, Any], **_kwargs: Any
    ) -> SimpleNamespace:
        self.calls.append((name, arguments))
        return SimpleNamespace(data=self.data)


@pytest.mark.asyncio
async def test_an_org_delegated_approval_calls_the_peer(context, hub) -> None:
    fake = FakeA2A(
        {
            "approved": True,
            "deferred": False,
            "reason": "",
            "task_id": "t1",
            "post": "jill",
        }
    )
    backend = _one_tool_call({"_approve": "jill"})
    server = build_server(
        _org_config(),
        context_client=context,
        hub_client=hub,
        backend=backend,
        a2a_client=fake,
    )

    turn = await send(server, "one", watched=True)

    assert turn.data["text"] == "done"
    assert len(fake.calls) == 1
    name, arguments = fake.calls[0]
    assert name == "peer_agent_approval_request"
    assert arguments["post"] == "jill"
    assert arguments["call_id"] == "c1"
    # The gated call ran: the model's second request is the tool's result, not
    # the refusal sentence.
    seen = "\n".join(prompts_seen(backend, 1))
    assert "approval request" not in seen
    assert "not run" not in seen


# --- everything above, over a real socket ------------------------------------


@asynccontextmanager
async def over_http(server: FastMCP) -> AsyncGenerator[str]:
    """Serve a built server on a real port, and yield its URL.

    A real socket rather than the in-memory transport, because both of the
    properties asserted below are properties of the wire: that progress
    notifications survive HTTP framing, and that closing a response stream
    cancels the run behind it.  Neither can be shown in-process.
    """
    app = server.http_app(path="/mcp", json_response=False, stateless_http=True)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    import uvicorn

    uv = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    serve_task = asyncio.create_task(uv.serve(sockets=[sock]))
    try:
        assert await poll_until(lambda: bool(uv.started), timeout=60), (
            "the server did not start"
        )
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        uv.should_exit = True
        await asyncio.wait_for(
            serve_task,
            timeout=30,  # timeouts: a generous stop, not a budget
        )  # timeouts: a generous stop, not a budget
        sock.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_progress_streams_over_real_http(context, hub) -> None:
    """The one test that binds a port for the streaming contract.

    The in-memory transport cannot prove that progress notifications survive
    HTTP framing, and `json_response=True` would break them silently while still
    returning correct results — so this asserts they arrive *during* the call
    with more than one of them, not as a single buffered dump at the end.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=tool_then_answer(),
    )
    arrivals: list[tuple[float, str]] = []

    async def on_progress(progress, total, message):
        event = decode(message or "")
        if event is not None:
            arrivals.append((progress, type(event).__name__))

    async with over_http(server) as url, Client(url) as client:
        result = await client.call_tool(
            "send_message",
            {"agent": "jack", "prompt": "what is 6*7?", "channel": "tui"},
            progress_handler=on_progress,
        )

    assert result.data["text"] == "It is 42."
    assert len(arrivals) > 1
    assert arrivals[-1][1] == "RunFinished"
    assert "ToolCallStarted" in [name for _, name in arrivals]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_cancelled_run_is_repaired_over_real_http(context, hub) -> None:
    """The load-bearing assumption, measured rather than read.

    Everything the loop does on the way out depends on one property of the
    transport: closing a response stream cancels the handler behind it, *at the
    await point it has reached*.  At this revision that is the only cancellation
    signal there is — a conforming client never puts `notifications/cancelled`
    on the wire, and the server acknowledges one that arrives without acting on
    it, because honouring it by client-chosen request id would let one caller
    cancel another's work.

    So the assertion is end-to-end and behavioural: a run is cut off
    mid-stream, and the *next* run's model call shows the user's message
    survived and nothing the interrupted run produced did.  The alternative —
    an assistant message whose tool calls are only partly answered — is a 400
    from every provider, and nothing inside the process can show that.
    """
    backend = FakeBackend(
        text_turn(
            "never finished",
            delay=0.4,  # timeouts: the value this test is built around, not a budget
        ),  # timeouts: the value this test is built around, not a budget
        text_turn(
            "fine"
        ),  # timeouts: the value this test is built around, not a budget
    )  # timeouts: the value this test is built around, not a budget
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    async with over_http(server) as url:
        async with Client(url) as client:
            interrupted = asyncio.create_task(
                client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "one", "channel": "tui"},
                )
            )
            await wait_for_streams(backend)

            interrupted.cancel()
            with pytest.raises(asyncio.CancelledError):
                await interrupted

        # A fresh connection, which also shows the server was not poisoned by
        # the cancellation, and one more message — which is how the repair is
        # observed: what the loop holds is what the model is next sent.
        async with Client(url) as client:
            result = await client.call_tool(
                "send_message",
                {"agent": DEFAULT_AGENT, "prompt": "two", "channel": "tui"},
            )

    assert result.data["text"] == "fine"
    assert prompts_seen(backend, 1) == [
        "user:one",
        f"assistant:{run_interrupted_note('cancelled')}",
        "user:two",
    ]


# --- subagents ---------------------------------------------------------------


async def create_subagent(
    server: FastMCP,
    name: str,
    *,
    agent: str = DEFAULT_AGENT,
    model: str = "",
    role: str = "subagent",
):
    """Name a subagent, with the caller's conversation id attached — as a run does."""
    async with Client(server) as client:
        return await client.call_tool(
            SUBAGENT_CREATE,
            {"name": name, "model": model, "role": role},
            meta=conversation_meta(agent),
        )


async def remove_subagent(server: FastMCP, name: str, *, agent: str = DEFAULT_AGENT):
    """Unmake one, the same way."""
    async with Client(server) as client:
        return await client.call_tool(
            SUBAGENT_REMOVE, {"name": name}, meta=conversation_meta(agent)
        )


def subagent_of(agent: str, name: str) -> Path:
    """Where a subagent's directory is, without asking the code under test.

    Spelt the long way on purpose: what the tests around this one are *for* is
    that a subagent is a directory in a named container and nothing else is, so a
    helper that asked `agent_dir` where it lives would agree with any layout.
    """
    return agents_dir() / agent / "subagents" / name


@pytest.mark.asyncio
async def test_a_name_that_cannot_be_a_directory_is_refused(context, hub) -> None:
    """**A name with no ASCII letter or digit cannot become a directory.**

    `safe_agent_name` strips everything it replaces, so `研究` reduces to
    nothing and the path builder raised a bare `ValueError`.  Create refuses
    with the constraint; remove answers the missing name as it does any other.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )

    with pytest.raises(ToolError, match="ASCII letter or digit"):
        await create_subagent(server, "研究")

    answer = await remove_subagent(server, "研究")
    assert answer.data == {"name": "研究", "removed": False}


@pytest.mark.asyncio
async def test_a_subagent_is_a_directory_inside_its_makers(context, hub) -> None:
    """`subagent_create` makes a member: a directory, and the record that says so.

    The record is what `subagent_remove` proves its blast radius with, and it
    holds the whole of what a subagent *is* — the model it runs on, the role it
    was made for, and when it was made — which is the part of an agent's
    identity that is neither its conversation nor its work, so it is in the file
    rather than in a registry somewhere.  Which is also what makes a subagent's
    settings as short-lived as the subagent: `subagent_remove` deletes the
    directory, and there is nothing else holding them.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )

    made = await create_subagent(
        server,
        "researcher",
        model="deepseek/deepseek-flash",
        role="code reviewer",
    )

    assert made.data["created"] is True
    assert made.data["name"] == "researcher"
    assert made.data["model"] == "deepseek/deepseek-flash"
    assert made.data["role"] == "code reviewer"
    assert subagent_of(DEFAULT_AGENT, "researcher").is_dir()
    record = subagent_file(DEFAULT_AGENT, "researcher")
    assert record.is_file(), "the file is what makes the directory a subagent's"
    stored = YAML(typ="safe").load(record.read_text(encoding="utf-8"))
    # The answer names what the model acts on; when it was made is the record's
    # own, the part the model never reads.
    assert stored.pop("created_at")
    assert stored == {
        "name": "researcher",
        "model": "deepseek/deepseek-flash",
        "role": "code reviewer",
    }


@pytest.mark.asyncio
async def test_naming_a_subagent_twice_is_the_same_subagent(context, hub) -> None:
    """Creation is idempotent: what a model may say twice without thinking.

    What a second call changes is what the subagent *runs on* and what it is
    *for* — its model and its role, which are its settings.  What it does not
    change is when it was made: that is not a question a later call is
    answering.  Removing it and naming it again is how a maker asks for a
    different one.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )

    first = await create_subagent(server, "researcher", model="one/one")
    before = YAML(typ="safe").load(
        subagent_file(DEFAULT_AGENT, "researcher").read_text(encoding="utf-8")
    )
    again = await create_subagent(
        server, "researcher", model="two/two", role="code reviewer"
    )
    after = YAML(typ="safe").load(
        subagent_file(DEFAULT_AGENT, "researcher").read_text(encoding="utf-8")
    )

    assert first.data["created"] is True
    assert again.data["created"] is False, "the same subagent, not a second one"
    assert again.data["model"] == "two/two"
    assert again.data["role"] == "code reviewer"
    assert after["created_at"] == before["created_at"], "when it was made is kept"
    assert len(subagent_dirs(DEFAULT_AGENT)) == 1


@pytest.mark.asyncio
async def test_a_subagent_cannot_make_a_subagent(context, hub) -> None:
    """The tree stops at one level, and stops by name rather than by accident.

    The local network holds a place for a maker's *own* subagents and no further
    in (`slife.plugins.a2a.server.place_for`), so a member of a member would be
    a conversation with nothing listening for it — a refusal from the tool rather
    than a subagent that exists and can never answer (SDD §4.5.3).
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )

    async with Client(server) as client:
        with pytest.raises(ToolError) as refused:
            await client.call_tool(
                SUBAGENT_CREATE,
                {"name": "deeper"},
                meta=conversation_meta(DEFAULT_AGENT, "researcher"),
            )

    assert "cannot make a subagent" in str(refused.value)
    assert not subagent_of(DEFAULT_AGENT, "researcher").exists()


@pytest.mark.asyncio
async def test_naming_the_existing_subagent_is_not_a_second_one(context, hub) -> None:
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(),
    )

    await create_subagent(server, "one")
    # Naming the one that is already there is not a second subagent.
    assert (await create_subagent(server, "one")).data["created"] is False


@pytest.mark.asyncio
async def test_a_name_the_agent_already_uses_is_refused(context, hub) -> None:
    """A subagent's name is a directory inside the agent's, and some are taken.

    `cabinet` is one of them — the agent's own — and a name that resolves to
    something which is not a subagent is refused rather than adopted, so a call
    cannot turn the cabinet into a subagent by naming it.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    cabinet = subagent_of(DEFAULT_AGENT, "cabinet")
    cabinet.mkdir(parents=True)
    (cabinet / "note.md").write_text("mine", encoding="utf-8")

    with pytest.raises(ToolError) as refused:
        await create_subagent(server, "cabinet")

    assert "not a subagent" in str(refused.value)
    assert (cabinet / "note.md").read_text(encoding="utf-8") == "mine"


def test_a_name_being_removed_cannot_start_a_conversation() -> None:
    """**The removal claim is the loops table's, and every path asks the same object.**

    `Conversations` owns the claim: `start` refuses a claimed name, and
    `refuse_removal` is the one reader every path that would touch the name
    asks.  A second removal is refused by the claim itself rather than by a
    separate check.
    """
    conversations = Conversations()
    key = conversation_key(DEFAULT_AGENT, "researcher")
    sentinel = SimpleNamespace()

    with conversations.removal(key, subject=repr("researcher")):
        with pytest.raises(ToolError) as taken:
            with conversations.removal(key, subject=repr("researcher")):
                pass
        assert "already being removed" in str(taken.value)
        with pytest.raises(ToolError) as starting:
            conversations.start(
                key,
                subject="jack/researcher",
                factory=lambda: pytest.fail("a claimed name started a loop"),
            )
        assert "being removed" in str(starting.value)
        with pytest.raises(ToolError):
            conversations.refuse_removal(key, subject="jack/researcher")

    loop = conversations.start(key, subject="jack/researcher", factory=lambda: sentinel)
    assert loop is sentinel
    assert conversations.get(key) is sentinel


@pytest.mark.asyncio
async def test_wait_idle_believes_the_event_over_a_timeout_that_raced_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`wait_idle` answers from `idle`, not from `wait_for`'s timer.

    The timeout callback and the run's `idle.set()` can be queued for the same
    loop turn with the timer first: `wait_for` then raises `TimeoutError` for an
    event that is already set, and every caller — removal, reset, the settings
    update — would read "still running" for a loop that has just gone idle.
    """
    from slife.plugins.agent import state as state_module
    from slife.plugins.agent.state import Loop

    loop = Loop(
        agent=DEFAULT_AGENT,
        subagent="researcher",
        model="deepseek/deepseek-flash",
        prompt_window=0,
        policy=None,
        compact_at=0.0,
        input_policy=None,
        messages=[],
        last_used=0.0,
    )
    loop.idle.clear()

    async def racing_wait_for(awaitable, timeout):
        awaitable.close()  # the timeout cancels the inner wait
        loop.idle.set()  # ...in the same turn the run settled
        raise TimeoutError

    monkeypatch.setattr(state_module.asyncio, "wait_for", racing_wait_for)
    assert await loop.wait_idle(timeout=0.05) is True


@pytest.mark.asyncio
async def test_removing_a_subagent_takes_its_directory_with_it(context, hub) -> None:
    """One directory, one operation — the whole reason the nesting exists.

    Idempotent: a caller that wanted something gone and finds it gone is in the
    state it asked for.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    await create_subagent(server, "researcher")
    (subagent_of(DEFAULT_AGENT, "researcher") / "work.txt").write_text(
        "something it made", encoding="utf-8"
    )

    done = await remove_subagent(server, "researcher")

    assert done.data == {"name": "researcher", "removed": True}
    assert not subagent_of(DEFAULT_AGENT, "researcher").exists()
    assert (await remove_subagent(server, "researcher")).data["removed"] is False


@pytest.mark.asyncio
async def test_removing_something_that_is_not_a_subagent_is_refused(
    context, hub
) -> None:
    """The blast radius is proved by the record, not by the name.

    A directory without it is not a subagent's, so the one deletion this system
    does cannot be pointed at an agent's own cabinet by naming it.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    cabinet = subagent_of(DEFAULT_AGENT, "cabinet")
    cabinet.mkdir(parents=True)
    (cabinet / "note.md").write_text("mine", encoding="utf-8")

    with pytest.raises(ToolError) as refused:
        await remove_subagent(server, "cabinet")

    assert "not a subagent" in str(refused.value)
    assert (cabinet / "note.md").read_text(encoding="utf-8") == "mine"


@pytest.mark.asyncio
async def test_removing_a_subagent_mid_run_stops_the_run_and_removes_it(
    context, hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**Removal is a forced cleanup, idle or mid-run** (SDD §4.5.4).

    The run holds the conversation's store write on the way out, so the
    directory cannot go until the run has ended — but nothing in this process
    could end it, and a wait-then-refuse made a mid-run removal impossible: the
    maker had no lever at all (`subagent_cancel_task` could not reach a run
    either).

    **The network is the lever, and it is told first.**  `forget` drops the
    member's session, which cancels the call that runs the run — a subagent has
    no window, so its run *is* a call this process made.  The recorder proves
    the order: the call arrives while the run is still running.  A run that the
    clean stop does not reach is ended by cancelling its run task — this fake
    cancels nothing, so that is the path it leaves.  The model call is parked
    until cancelled rather than timed in seconds, so the run cannot settle on
    a slow runner before the removal reaches it.
    """
    monkeypatch.setattr(_T.timeouts.grace, "run", 0.05)
    # Patience for the cancelled run's own record to land on a loaded runner;
    # what this test is about is the forced removal, not the drain bound.
    monkeypatch.setattr(_T.timeouts.grace, "drain", 30.0)

    class ParkedBackend:
        """A model call that streams one chunk and then never returns.

        The removal under test is the only thing that can end this run, so it
        stays in flight however long the runner takes to get there.
        """

        name = "parked"

        def __init__(self) -> None:
            self.calls: list[tuple[list[Any], list[Any]]] = []

        def stream(self, messages, tools):
            self.calls.append((list(messages), list(tools)))

            async def chunks():
                yield Chunk(text="s")
                await asyncio.Event().wait()  # cancelled by the run

            async def result():
                await asyncio.Event().wait()  # cancelled by the run
                return StreamChatResult(text="slow", stop_reason="stop")

            return Stream(chunks=chunks(), result=result())

    backend = ParkedBackend()
    #: Whether the run was still running when the network was told.
    seen: list[bool] = []
    turn: asyncio.Task[Any] | None = None
    mcp: FastMCP = FastMCP("mesh")

    @mcp.tool
    async def forget(agent: str, subagent: str = "") -> dict[str, Any]:
        seen.append(turn is None or not turn.done())
        return {"agent": agent, "subagent": subagent, "forgotten": True}

    base = default_config()
    async with Client(mcp) as mesh:
        server = build_server(
            replace(
                base,
                subagent=replace(base.subagent, network=A2ASettings(configured=True)),
            ),
            context_client=context,
            hub_client=hub,
            backend=backend,
            mesh_client=mesh,
        )
        await create_subagent(server, "researcher")
        turn = asyncio.create_task(send(server, "one", subagent="researcher"))
        # The run is in flight once the model call has started; waiting for it
        # generously rather than polling a fixed budget keeps the removal
        # landing mid-run on a loaded runner too.
        await wait_for_streams(backend)

        done = await remove_subagent(server, "researcher")
        assert done.data["removed"] is True
        assert seen and seen[0] is True, (
            "the network was told after the run ended, not as its stop"
        )
        await asyncio.gather(turn, return_exceptions=True)
        assert not subagent_of(DEFAULT_AGENT, "researcher").exists()


@pytest.mark.asyncio
async def test_a_subagents_messages_are_recorded_in_its_own_store(context, hub) -> None:
    """What a subagent owns, it owns: its conversation is written, and to itself.

    A subagent's messages are written to one file per subagent, inside the
    subagent's own directory, which is what `subagent_remove` deletes — never to
    the maker's conversation.  One row per message: the input pair, the
    selection pair, the answer pair.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("hello from the subagent")),
    )

    await create_subagent(server, "researcher")
    await send(server, "one", subagent="researcher")

    own = subagent_of(DEFAULT_AGENT, "researcher") / "messages.db"
    assert own.is_file(), "recorded, in its own store"
    assert not (agents_dir() / DEFAULT_AGENT / "messages.db").exists(), (
        "and not in the maker's — nobody said anything to the maker"
    )
    assert MessageStore(own).count() == 6


@pytest.mark.asyncio
async def test_a_message_to_a_removed_subagent_is_refused_and_recreates_nothing(
    context, hub
) -> None:
    """**The record is the membership, and a message does not make one.**

    `subagent_remove` deletes the directory.  Without this refusal, a message
    addressed to the stale name would start a conversation, and its save would
    recreate `subagents/<name>/messages.db` — with no `subagent.yaml`, which is
    the state `subagent_create` refuses as "already a directory that is not a
    subagent" and `subagent_remove` refuses as not one of yours: the name would
    be blocked for both until somebody cleaned the filesystem by hand.  The
    read path already refuses to create the directory (`read_store_for`); this
    is the write half.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    await create_subagent(server, "researcher")
    await remove_subagent(server, "researcher")
    assert not subagent_of(DEFAULT_AGENT, "researcher").exists()

    with pytest.raises(ToolError, match="there is no subagent"):
        await send(server, "one", subagent="researcher")

    assert not subagent_of(DEFAULT_AGENT, "researcher").exists(), (
        "the refused message recreated the directory"
    )


@pytest.mark.asyncio
async def test_a_subagent_is_told_its_own_name_whose_it_is_and_where_work_comes_from(
    context, hub
) -> None:
    """Its prompt says who it is, whose it is, and where its work comes from.

    The agent's name alone would be a model told it is somebody else; told
    *whose* subagent it is and that a task or message arrives from that agent or
    a sibling, it can address its answer.
    """
    backend = FakeBackend(text_turn("hello"), text_turn("hello"))
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await create_subagent(server, "researcher")
    await send(server, "one", subagent="researcher")
    await send(server, "two")

    subagent_prompt = backend.calls[0][0][0].content
    maker_prompt = backend.calls[1][0][0].content
    assert subagent_prompt.startswith("You are researcher. Be concise.")
    assert "a terminal agent" not in subagent_prompt
    assert f"one of {DEFAULT_AGENT}'s subagents" in subagent_prompt, (
        "it is told whose it is, which is also the member it answers"
    )
    assert "Nobody is watching this conversation" in subagent_prompt, (
        "it is told it is unattended, as a headless agent's prompt says"
    )
    assert f"from {DEFAULT_AGENT} or another subagent" in subagent_prompt
    assert maker_prompt.startswith(f"You are {DEFAULT_AGENT},")
    assert f"You are {DEFAULT_AGENT}," not in subagent_prompt, (
        "its maker's name would be a model told it is somebody else"
    )


@pytest.mark.asyncio
async def test_a_subagents_prompt_names_its_reply_tools_not_their_schema(
    context, hub
) -> None:
    """The prompt names the reply tools; their schema stays on the tools.

    A subagent's answer has to leave by `subagent_task_response`,
    `subagent_send_message`, `subagent_continue_task`, `subagent_broadcast` or
    `subagent_group_send_message`, and naming them here is what points a fresh
    conversation at the right ones.  *How* to answer — `outcome` and
    `message_type` — and the group's casual-silence rule belong to the tool
    descriptions, where the model already reads the arguments; repeating them
    here would be a second schema kept in step by hand.
    """
    backend = FakeBackend(text_turn("hello"))
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )

    await create_subagent(server, "researcher")
    await send(server, "one", subagent="researcher")

    prompt = backend.calls[0][0][0].content
    assert "subagent_task_response" in prompt
    assert "subagent_send_message" in prompt
    assert "subagent_continue_task" in prompt
    assert "subagent_broadcast" in prompt
    assert "subagent_group_send_message" in prompt
    assert "message_type" not in prompt


def a_second_model():
    """A config with two models on it, so "which one it runs on" is observable.

    The default config has one provider, and a subagent that names no model is
    supposed to run on its maker's — so a second model is what makes the
    difference between "read the subagent's file" and "read the default" visible
    at all.
    """
    from slife.libs.host.config import ProviderSettings

    base = default_config()
    return replace(
        base,
        providers={
            **base.providers,
            "other": ProviderSettings(
                api="openai-completions",
                base_url="https://example.test",
                api_key_ref="x",
                models={"slow": ModelSettings(model="slow")},
            ),
        },
    )


@pytest.mark.asyncio
async def test_a_subagent_runs_on_the_model_its_own_file_names(context, hub) -> None:
    """The point of naming a model: the subagent runs on it, and not on another.

    Read when its conversation starts and not when the record was written, which
    is what makes the file a *config* rather than a note: a subagent that has not
    started yet runs on what its file says now, and one that has started keeps
    what it began on — the same rule `model_switch` and the config's `default:`
    follow, one level in.
    """
    server = build_server(
        a_second_model(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("ok"), text_turn("ok")),
    )
    await create_subagent(server, "researcher", model="other/slow")
    await create_subagent(server, "helper")

    named = await send(server, "one", subagent="researcher")
    plain = await send(server, "one", subagent="helper")

    assert named.data["model"] == "other/slow"
    assert plain.data["model"] == "deepseek/deepseek-flash", "the maker's own"


@pytest.mark.asyncio
async def test_a_subagents_prompt_is_its_own_and_says_what_it_is(context, hub) -> None:
    """`role` reaches the prompt, and the prompt is not the maker's.

    An agent's own conversation opens with the shipped `system.j2`; a subagent
    is told what it is instead (`subagent.j2`).  Which is why `role` is a word
    and not a template: it is the one part of what a subagent is that its maker
    decides.
    """
    backend = FakeBackend(text_turn("ok"), text_turn("ok"))
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=backend,
    )
    await create_subagent(server, "researcher", role="code reviewer")
    await create_subagent(server, "helper")

    await send(server, "one", subagent="researcher")
    await send(server, "one")

    named = backend.calls[0][0][0].content
    assert named.startswith("You are researcher. Be concise.")
    assert "a terminal agent" not in named
    assert f"one of {DEFAULT_AGENT}'s subagents — your role is code reviewer." in named
    assert f"from {DEFAULT_AGENT} or another subagent" in named
    assert backend.calls[1][0][0].content.startswith(f"You are {DEFAULT_AGENT},")
    record = YAML(typ="safe").load(
        subagent_file(DEFAULT_AGENT, "helper").read_text(encoding="utf-8")
    )
    assert record["role"] == "subagent", "the role a subagent is made with unnamed"


def test_a_removal_waits_for_a_file_and_then_says_so_in_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**Windows will not delete a file that is open, and a model cannot read `WinError 32`.**

    The OS's own sentence, in the OS's own language — `[WinError 32]
    另一个程序正在使用此文件，进程无法访问。:
    …\\tester\\messages.db` — would name neither what happened nor what to do.  The
    holder is the subagent's own conversation store, and the honest answer is to
    wait out a write that is still landing (milliseconds) and then, if it is
    still held, to say the file is open in another process and to ask again.

    **The record is removed last**, so the refused attempt leaves a directory
    that is still a *subagent* — one a second `subagent_remove` can finish —
    rather than a locked name no tool can own.
    """
    from slife.plugins.agent import membership as membership_module

    directory = tmp_path / "subagents" / "researcher"
    directory.mkdir(parents=True)
    busy = directory / "messages.db"
    busy.write_bytes(b"")
    record = directory / "subagent.yaml"
    record.write_text("name: researcher\n", encoding="utf-8")

    def busy_error() -> PermissionError:
        return PermissionError(32, "The process cannot access the file", str(busy))

    attempts: list[int] = []

    def always_held(path):
        attempts.append(1)
        raise busy_error()

    monkeypatch.setattr(membership_module, "_delete_file", always_held)
    monkeypatch.setattr(_T.timeouts.storage, "sqlite_busy", 0.05)
    with pytest.raises(ToolError) as refused:
        _remove_tree(directory)

    assert len(attempts) > 1, "it did not wait for the holder at all"
    said = str(refused.value)
    assert str(busy) in said, "the refusal does not name the file that is held"
    assert "another process" in said and "Ask again" in said
    assert "WinError" not in said, "the OS's own words are not an answer"
    assert directory.exists(), "a refused removal leaves the directory alone"
    assert record.exists(), "the record goes last, so the name is still a subagent"

    # A holder that lets go inside the budget is waited out rather than reported:
    # the first attempt finds the file busy, the second finds it free.
    monkeypatch.setattr(_T.timeouts.storage, "sqlite_busy", 5.0)
    calls: list[int] = []

    def goes_quiet(path):
        calls.append(1)
        if len(calls) == 1:
            raise busy_error()
        path.unlink(missing_ok=True)

    monkeypatch.setattr(membership_module, "_delete_file", goes_quiet)
    _remove_tree(directory)

    assert len(calls) == 2, "a holder that let go was not waited out"
    assert not directory.exists()
    assert not record.exists()


@pytest.mark.asyncio
async def test_removing_a_subagent_tells_the_network_before_it_deletes(
    context, hub
) -> None:
    """**The place on the network goes first, and it is the third `forget`.**

    A removal is one directory and three processes hold something of it: this
    server holds the conversation, the context store holds the list it would
    restore from, and the subagent network holds the *place* — an MQTT connection
    subscribed to the name, answering whoever sends to it.  A deleted directory
    cannot unsubscribe anything, so the plugin is told, and this is asserted at
    the one moment the order is visible: the recorder looks at the filesystem as
    the call arrives, and finds the subagent still there.
    """
    told: list[dict[str, Any]] = []
    still_there: list[bool] = []
    mcp: FastMCP = FastMCP("mesh")

    @mcp.tool
    async def forget(agent: str, subagent: str = "") -> dict[str, Any]:
        told.append({"agent": agent, "subagent": subagent})
        still_there.append(subagent_of(DEFAULT_AGENT, subagent).exists())
        return {"agent": agent, "subagent": subagent, "forgotten": True}

    base = default_config()
    async with Client(mcp) as mesh:
        server = build_server(
            replace(
                base,
                subagent=replace(base.subagent, network=A2ASettings(configured=True)),
            ),
            context_client=context,
            hub_client=hub,
            backend=FakeBackend(),
            mesh_client=mesh,
        )
        await create_subagent(server, "researcher")
        directory = subagent_of(DEFAULT_AGENT, "researcher")
        assert directory.is_dir(), "nothing to remove, so nothing to tell"

        answer = await remove_subagent(server, "researcher")

    assert answer.data["removed"] is True
    assert told == [{"agent": DEFAULT_AGENT, "subagent": "researcher"}]
    assert still_there == [True], "the network was told after the files went"
    assert not directory.exists()


@pytest.mark.asyncio
async def test_a_removal_claim_refuses_messages_resets_and_creates_while_it_runs(
    context, hub
) -> None:
    """**The claim is one invariant, tested at the wire.**

    `subagent_remove` holds it from before its first await until the directory
    is gone.  A message, a `reset` or a second `subagent_create` that names the
    subagent in that window is refused by the loops table rather than racing
    the delete: a run would save into the directory the removal then deletes,
    a reset would clear a store on its way out, and a create would rewrite the
    record — or make the directory again — behind it.
    """
    entered = asyncio.Event()
    release = asyncio.Event()
    mcp: FastMCP = FastMCP("mesh")

    @mcp.tool
    async def forget(agent: str, subagent: str = "") -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"agent": agent, "subagent": subagent, "forgotten": True}

    base = default_config()
    async with Client(mcp) as mesh:
        server = build_server(
            replace(
                base,
                subagent=replace(base.subagent, network=A2ASettings(configured=True)),
            ),
            context_client=context,
            hub_client=hub,
            backend=FakeBackend(),
            mesh_client=mesh,
        )
        await create_subagent(server, "researcher")
        removing = asyncio.create_task(remove_subagent(server, "researcher"))
        # The first step is the network notification, and it is where the
        # removal waits — the claim is already held.
        await entered.wait()

        with pytest.raises(ToolError) as sent:
            await send(server, "are you there?", subagent="researcher")
        assert "being removed" in str(sent.value)

        with pytest.raises(ToolError) as resetting:
            await reset(server, subagent="researcher")
        assert "being removed" in str(resetting.value)

        # A second create is the other path: without the claim it would rewrite
        # the record the removal is about to delete, or make the directory again
        # if the delete had already run.
        with pytest.raises(ToolError) as made:
            await create_subagent(server, "researcher")
        assert "being removed" in str(made.value)

        release.set()
        assert (await removing).data["removed"] is True

    assert not subagent_of(DEFAULT_AGENT, "researcher").exists()


@pytest.mark.asyncio
async def test_a_machine_with_no_subagent_network_removes_without_telling_anyone(
    context, hub
) -> None:
    """The one case `leave_the_mesh` returns without a call, and it is the usual one.

    A machine with no `subagent:` section has no network to tell — that section's
    presence is what a network *is* (`SubagentSettings.network.configured`) — so a
    removal is this server's loop and the files, and nothing is dialled.  Which is
    what every test above this one exercises: their config has no such section,
    and the `no_live_stack` guard would refuse the dial if one were made.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    await create_subagent(server, "researcher")

    assert (await remove_subagent(server, "researcher")).data["removed"] is True
    assert not subagent_of(DEFAULT_AGENT, "researcher").exists()


# --- watching a conversation -------------------------------------------------


@contextlib.asynccontextmanager
async def watching(
    server: FastMCP, *, agent: str = DEFAULT_AGENT, subagent: str = ""
) -> AsyncGenerator[tuple[list[Any], asyncio.Task[Any]]]:
    """A watch call held open, and the frames it has been handed so far.

    The call is started as a task and *probed* for its snapshot rather than
    slept on: what proves a watcher is registered is that the server has
    answered it at all — the same question every caller of the tool asks.
    """
    frames: list[Any] = []
    snapshot = asyncio.Event()

    async def on_progress(
        progress: float, total: float | None, message: str | None
    ) -> None:
        item = decode_watch(message or "")
        if item is None:
            return
        frames.append(item)
        if isinstance(item, Snapshot):
            snapshot.set()

    async with Client(server) as client:
        task = asyncio.create_task(
            client.call_tool(
                "watch",
                {"agent": agent, "subagent": subagent},
                progress_handler=on_progress,
                timeout=None,
            )
        )
        try:
            await asyncio.wait_for(snapshot.wait(), timeout=30)
            yield frames, task
        finally:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def wait_for_frame(
    frames: list[Any], wanted: type, *, timeout: float = 30
) -> Any:
    """Wait for one frame of a type, and answer with it.

    A poll rather than an event: a test wants *a particular* frame out of a
    stream whose length it cannot know, and the stream is live — the progress
    callback appends in arrival order.
    """
    for _ in range(int(timeout / 0.01)):
        for item in frames:
            if isinstance(item, wanted):
                return item
        await asyncio.sleep(0.01)
    raise AssertionError(f"no {wanted.__name__} arrived; frames: {frames!r}")


@pytest.mark.asyncio
async def test_the_subagent_list_is_the_makers_directories(context, hub) -> None:
    """The list a screen offers is the directories, not the mesh roster.

    A subagent is a directory carrying its record
    (`slife.libs.host.paths.subagent_dirs`), so that is the list — one that
    asked `subagent_list` would be the model's roster, which connects the mesh
    and wakes members to answer, and a picker must not do either.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    await create_subagent(server, "researcher", role="code reviewer")
    await create_subagent(server, "scout", model="deepseek/deepseek-flash")

    async with Client(server) as client:
        answer = await client.call_tool("subagents", {"agent": DEFAULT_AGENT})
        none = await client.call_tool("subagents", {"agent": "jill"})

    assert answer.data == {
        "subagents": [
            {
                "name": "researcher",
                "model": "",
                "role": "code reviewer",
            },
            {
                "name": "scout",
                "model": "deepseek/deepseek-flash",
                "role": "subagent",
            },
        ]
    }, "sorted, with the record's own facts"
    assert none.data == {"subagents": []}, "an agent that made none has none"


@pytest.mark.asyncio
async def test_a_watch_opens_with_the_history_and_not_a_replayed_run(
    context, hub
) -> None:
    """A run already in the store is the snapshot's, and the tap stands down.

    The tap holds the last or current run, and a run that has just been recorded
    is both in the store and in the tap.  `recorded_message` is what tells the
    two apart: when the snapshot contains that id, replaying the tap would draw
    the same run twice.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=answering("hello back"),
    )
    await create_subagent(server, "scout")
    await send(server, "hello", subagent="scout")

    async with watching(server, subagent="scout") as (frames, _):
        first = frames[0]
        assert isinstance(first, Snapshot)
        assert [row["kind"] for row in first.messages] == [
            "tool_call",
            "input",
            "tool_call",
            "result",
            "tool_call",
            "answer",
        ]
        assert any(
            row["kind"] == "input" and row["message"]["content"] == "hello"
            for row in first.messages
        ), "the stored message is the one that was sent"
        # Give the handler its turn at the replay decision, then assert it made
        # none: one frame is the whole stream for a conversation with no live
        # run.
        await asyncio.sleep(0.05)
        assert [type(item) for item in frames] == [Snapshot]


@pytest.mark.asyncio
async def test_a_watch_does_not_replay_a_run_whose_record_is_still_in_flight(
    context, hub
) -> None:
    """**The store can have the rows before the tap has its id.**

    A run's write commits the rows and only then answers, and
    `recorded_message` is set from that answer.  A watcher whose snapshot read
    landed in between would see the run in the snapshot *and* replay the tap —
    the same run drawn twice.  `Tap.writing` is the in-flight write, and the
    watcher waits it out before deciding.
    """

    class Gated:
        """The context client, with `remember` parked after its row is committed."""

        def __init__(self, client: Client) -> None:
            self.client = client
            self.committed = asyncio.Event()
            self.read = asyncio.Event()
            self.release = asyncio.Event()

        async def call_tool(self, name: str, arguments=None, **kwargs):
            result = await self.client.call_tool(name, arguments, **kwargs)
            if name == "remember":
                self.committed.set()
                await self.release.wait()
            elif name == "restore":
                self.read.set()
            return result

    gated = Gated(context)
    server = build_server(
        default_config(),
        context_client=gated,
        hub_client=hub,
        backend=answering("hello back"),
    )
    await create_subagent(server, "scout")
    turn = asyncio.create_task(send(server, "hello", subagent="scout"))
    try:
        await asyncio.wait_for(gated.committed.wait(), timeout=30)

        frames: list[Any] = []
        snapshot = asyncio.Event()

        async def on_progress(
            progress: float, total: float | None, message: str | None
        ):
            item = decode_watch(message or "")
            if item is None:
                return
            frames.append(item)
            if isinstance(item, Snapshot):
                snapshot.set()

        async with Client(server) as client:
            watching = asyncio.create_task(
                client.call_tool(
                    "watch",
                    {"agent": DEFAULT_AGENT, "subagent": "scout"},
                    progress_handler=on_progress,
                    timeout=None,
                )
            )
            try:
                # The snapshot has been read; the write is still parked, so the
                # row is in the store and the tap does not have its id yet.
                await asyncio.wait_for(gated.read.wait(), timeout=30)
                await asyncio.sleep(0.05)
                gated.release.set()
                await asyncio.wait_for(snapshot.wait(), timeout=30)
                await asyncio.sleep(0.05)
                assert [type(item) for item in frames] == [Snapshot], (
                    "the run was replayed as well as snapshotted"
                )
                assert frames[0].messages, "the snapshot is the recorded run"
            finally:
                if not watching.done():
                    watching.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watching
    finally:
        gated.release.set()
        await turn


@pytest.mark.asyncio
async def test_a_watch_snapshot_carries_the_conversations_plan(context, hub) -> None:
    """A plan is not a message, so the snapshot's rows cannot supply it.

    The watcher's first frame is the opening read a window gets, and a window
    that opened beside it would draw this plan; a watcher without it would show
    the same conversation without the strip.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=answering("hello"),
    )
    await write_plan(server, PLAN_ITEMS)

    async with watching(server) as (frames, _):
        first = frames[0]
        assert isinstance(first, Snapshot)
        assert first.plan == PLAN_ITEMS


@pytest.mark.asyncio
async def test_a_watched_conversation_streams_its_next_run(context, hub) -> None:
    """A watcher that is already attached sees a run's whole vocabulary.

    `RunStarted` is the one frame a run's own caller never needs: it sent the
    message.  A watcher did not, so it is what says what is being answered.
    """
    server = build_server(
        default_config(),
        context_client=context,
        hub_client=hub,
        backend=FakeBackend(text_turn("hi")),
    )

    await create_subagent(server, "scout")

    async with watching(server, subagent="scout") as (frames, _):
        await send(server, "hello", subagent="scout")
        ended = await wait_for_frame(frames, RunFinished)
        started = await wait_for_frame(frames, RunStarted)

        assert started.text == "hello"
        assert started.channel == "tui"
        assert any(isinstance(item, TextDelta) for item in frames)
        assert ended.text == "hi"


@pytest.mark.asyncio
async def test_a_watch_that_joins_mid_run_is_handed_the_run_from_its_start(
    context, hub
) -> None:
    """**The tap is why switching to a running conversation shows its start.**

    The store has nothing for a run in flight — its rows are written when it
    ends — so a watcher that only read the store would see the answer without
    the question, and the deltas after the moment it arrived without the ones
    before.  The tap holds the run from `RunStarted` on, and the snapshot here
    is genuinely empty: the run's start can only have come from it.
    """
    backend = FakeBackend(text_turn("abcdef", delay=0.15))
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=backend
    )
    await create_subagent(server, "scout")
    running = asyncio.create_task(send(server, "slow one", subagent="scout"))
    # The run has reached the model, and has streamed at least one chunk by
    # the time the watch opens — so the replay has something to replay.
    await wait_for_streams(backend, 1)
    await asyncio.sleep(0.25)

    async with watching(server, subagent="scout") as (frames, _):
        first = frames[0]
        assert isinstance(first, Snapshot)
        assert first.messages == [], "the store has no rows yet — it is in flight"

        started = await wait_for_frame(frames, RunStarted)
        assert started.text == "slow one", "the message the watcher never sent"
        await wait_for_frame(frames, RunFinished)
        assert any(isinstance(item, TextDelta) for item in frames)

    assert (await running).data["text"] == "abcdef"


@pytest.mark.asyncio
async def test_removing_a_subagent_ends_its_watch(context, hub) -> None:
    """The last frame says why, and the call returns rather than going quiet.

    A stream that simply stopped would be indistinguishable from an idle
    conversation, which is the opposite news.  `Closed` is the sentence, and the
    handler's own return is what makes the far end's call come back.
    """
    server = build_server(
        default_config(), context_client=context, hub_client=hub, backend=FakeBackend()
    )
    await create_subagent(server, "scout")

    async with watching(server, subagent="scout") as (frames, task):
        await remove_subagent(server, "scout")
        result = await asyncio.wait_for(task, timeout=30)

    assert result.data == {"closed": True}
    assert isinstance(frames[-1], Closed)
    assert "scout was removed" in frames[-1].reason


@pytest.mark.asyncio
async def test_a_tools_image_result_reaches_the_model_as_an_attachment(
    context, cabinet
) -> None:
    """An MCP image block becomes an `image_url` part the model can read.

    The chain is the whole point: a tool result carries media beside its text,
    the loop hands it to this server's handler, the handler injects the picture
    on the last user message and the tool result keeps the note saying so.
    """
    from slife.libs.host.config import CLI_SERVER_NAME
    from slife.plugins.toolhub.server import build_server as build_hub

    media_server = FastMCP(CLI_SERVER_NAME)

    @media_server.tool(meta=FOR_THE_MODEL)
    def shot() -> ToolResult:
        """Take a screenshot."""
        return ToolResult(
            content=[
                TextContent(type="text", text="taken"),
                ImageContent(type="image", data="aGk=", mimeType="image/png"),
            ]
        )

    cfg = with_tool_load(default_config(), "shot")
    holder: dict[str, Any] = {}
    transports = plugin_transports(cfg, {"cli-server": lambda _settings: media_server})
    transports["agent"] = lambda _settings: holder["agent"]
    hub_server = build_hub(cfg, transports=transports, embedder=StubEmbedder())
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="",
                tool_calls=(ToolCall(id="c1", name="shot", arguments={}),),
                stop_reason="tool_calls",
            )
        ),
        ScriptedTurn(result=StreamChatResult(text="I see it", stop_reason="stop")),
    )

    async with Client(hub_server) as hub_client:
        server = build_server(
            cfg,
            context_client=context,
            hub_client=hub_client,
            cabinet_client=cabinet,
            backend=backend,
        )
        holder["agent"] = server
        result = await send(server, "take a screenshot")

    assert result.data["text"] == "I see it"
    second_call = backend.calls[1][0]
    user = next(
        message
        for message in second_call
        if message.role == "user" and not is_opening(message)
    )
    assert isinstance(user.content, list)
    assert any(
        isinstance(part, dict)
        and part.get("type") == "image_url"
        and part["image_url"]["url"] == "data:image/png;base64,aGk="
        for part in user.content
    ), "the image part was not injected on the user message"
    tool = next(
        message
        for message in second_call
        if message.role == "tool"
        and isinstance(message.content, str)
        and "image attached: image/png" in message.content
    )
    assert tool.content
