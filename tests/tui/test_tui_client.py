"""What the TUI puts on the wire.

`MCPAgentClient` is the one client with nothing else watching it — every TUI
test injects a stand-in — and a blind spot like that lets two parameters slip:
`--model` reaches the window title and nothing else, and an image is read,
turned into a `data:` URL, handed to this class, and dropped.  Both would be
invisible from either end, because the client honours its own signature and the
server honours its own schema.

So this is a test of the *payload*: which tool is called, which keys go out, and
what is in them.  The transport underneath is stubbed, because the wire is not
the part that can be wrong.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from slife.clients.toolclient import ServerCounts
from slife.libs.agent.watch import Closed, RunStarted, Snapshot, TaskBrief
from slife.libs.agent.watch import encode as encode_watch
from slife.libs.plugin import protocol as protocol_module
from slife.libs.plugin.vocabulary import ANSWER_SIGN, ATTACH, Handover, encode
from slife.tui.client import (
    MCPAgentClient,
    MCPAgentTaskClient,
    MCPFamilyClient,
    MCPPeerClient,
    MCPScheduleClient,
    MCPServersClient,
    MCPWindowClient,
)

pytestmark = pytest.mark.unit


class FakeTransport:
    """The MCP client `MCPAgentClient` would have built, with the wire stubbed."""

    def __init__(
        self, tools: tuple[str, ...] = ("send_message",), *, name: str | None = None
    ) -> None:
        self.tools = tools
        #: What the handshake reported this server calls itself.  `None` is a
        #: server that reported no name — the case `identifies` falls back to
        #: `tools` for — so the default exercises that path.
        self.server_info = SimpleNamespace(name=name) if name else None
        #: Every (tool, arguments) pair handed to `call_tool`, in order.
        self.sent: list[tuple[str, dict[str, Any]]] = []
        #: Every call's keyword options — the half that says a progress handler
        #: was supplied and the call is not on a clock (`MCPAgentClient.watch`).
        self.options: list[dict[str, Any]] = []
        #: What `subagents` answers with, as the server would.
        self.subagents_data: Any = {"subagents": []}
        #: What `model_list` answers with, as the server would.
        self.models_data: Any = {"models": []}
        #: What `agent_task_list` answers with, as the server would.
        self.tasks_data: Any = {"tasks": []}
        #: What `reset` answers with, as the server would.
        self.reset_data: Any = {"reset": True}
        #: Watch frames the fake's `watch` call reports, already encoded.
        self.watch_items: list[str] = []
        #: What `async_tasks` answers with, as the server would.
        self.async_tasks_data: Any = {"tasks": []}
        #: What `cancel_async_task` answers with; None echoes a cancelled task.
        self.cancel_async_data: Any = None
        #: What `agent_task_cancel` answers with; None echoes a cancelled task.
        self.task_cancel_data: Any = None
        #: What `servers` answers with, as the hub would.
        self.servers_data: Any = {"catalogue": "", "servers": []}
        #: What `tool_catalogue` answers with.  A dict answers every page; a
        #: list answers one page per call, in order.
        self.catalogue_data: Any = {"tools": [], "total": 0, "limit": 0, "offset": 0}
        #: What the hub's load/unload management calls answer with.
        self.load_data: Any = {"loaded": [], "refused": [], "unloaded": []}
        self.unload_data: Any = {
            "unloaded": [],
            "refused": [],
            "no_load_state": [],
            "unknown": [],
            "not_loaded": [],
        }
        #: What a family's enable switch answers with; None echoes the switch.
        self.switch_data: Any = None
        #: What the schedule calls answer with.
        self.schedule_tasks_data: Any = {"tasks": []}
        self.schedule_runs_data: Any = {"runs": []}
        self.schedule_run_data: Any = None
        #: What the peer network's roster answers with.
        self.roster_data: Any = {
            "agent_name": "jack",
            "status": "online",
            "agents": [],
            "error": "",
        }

    async def __aenter__(self) -> FakeTransport:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def list_tools(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in self.tools]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], **kwargs: Any
    ) -> SimpleNamespace:
        # Copied, because a real transport serialises the payload and a fake
        # that kept the reference would let a later mutation show up in a
        # recorded call.
        self.sent.append((name, copy.deepcopy(arguments)))
        self.options.append(kwargs)
        if name == "model_switch":
            # The facts the tool returns, which FastMCP hands back wrapped in
            # `data` — the shape the client reads, and the shape it refuses when
            # it cannot (`switch_model`).
            return SimpleNamespace(
                data={"default": arguments["ref"], "previous": "local/big", "moved": 0}
            )
        if name == "subagents":
            return SimpleNamespace(data=copy.deepcopy(self.subagents_data))
        if name == "model_list":
            return SimpleNamespace(data=copy.deepcopy(self.models_data))
        if name == "agent_task_list":
            return SimpleNamespace(data=copy.deepcopy(self.tasks_data))
        if name == "agent_task_cancel":
            if self.task_cancel_data is not None:
                return SimpleNamespace(data=copy.deepcopy(self.task_cancel_data))
            return SimpleNamespace(
                data={
                    "task_id": "t",
                    "name": arguments["name"],
                    "status": "cancelled",
                    "started_at": "",
                    "finished_at": "",
                }
            )
        if name == "async_tasks":
            return SimpleNamespace(data=copy.deepcopy(self.async_tasks_data))
        if name == "cancel_async_task":
            if self.cancel_async_data is not None:
                return SimpleNamespace(data=copy.deepcopy(self.cancel_async_data))
            return SimpleNamespace(
                data={
                    "task_id": arguments["task_id"],
                    "status": "cancelled",
                    "tool": "slow",
                    "call_id": "c1",
                }
            )
        if name == "servers":
            return SimpleNamespace(data=copy.deepcopy(self.servers_data))
        if name == "tool_catalogue":
            if isinstance(self.catalogue_data, list):
                return SimpleNamespace(data=copy.deepcopy(self.catalogue_data.pop(0)))
            return SimpleNamespace(data=copy.deepcopy(self.catalogue_data))
        if name == "tool_load":
            return SimpleNamespace(data=copy.deepcopy(self.load_data))
        if name == "tool_unload":
            return SimpleNamespace(data=copy.deepcopy(self.unload_data))
        if name in ("mcp_set_enabled", "rest_api_set_enabled"):
            if self.switch_data is not None:
                return SimpleNamespace(data=copy.deepcopy(self.switch_data))
            return SimpleNamespace(
                data={
                    "name": arguments["name"],
                    "enabled": arguments["enabled"],
                    "state": "ready" if arguments["enabled"] else "off",
                }
            )
        if name == "schedule_list":
            return SimpleNamespace(data=copy.deepcopy(self.schedule_tasks_data))
        if name == "schedule_runs":
            return SimpleNamespace(data=copy.deepcopy(self.schedule_runs_data))
        if name in ("schedule_run_now", "schedule_run_skip"):
            if self.schedule_run_data is not None:
                return SimpleNamespace(data=copy.deepcopy(self.schedule_run_data))
            return SimpleNamespace(
                data={
                    "name": arguments["name"],
                    "due_at": arguments.get("due_at", ""),
                    "status": "pending",
                    "ran_at": "",
                    "note": "",
                    "error": "",
                    "agent_task_id": "task-1",
                }
            )
        if name == "peer_agent_list":
            return SimpleNamespace(data=copy.deepcopy(self.roster_data))
        if name == "reset":
            return SimpleNamespace(data=copy.deepcopy(self.reset_data))
        if name == "watch":
            # What a held-open call's stream does: report, then return when the
            # server closes the conversation.
            handler = kwargs.get("progress_handler")
            if handler is not None:
                for message in self.watch_items:
                    await handler(1, None, message)
            return SimpleNamespace(data={"closed": True})
        return SimpleNamespace(
            data={"text": "ok", "model": "fake/model", "injected": False}
        )


def install(monkeypatch, transport: FakeTransport | FakeWindowTransport) -> None:
    """Point the client at a stubbed transport instead of a URL.

    Patched in `slife.libs.plugin.protocol` rather than here: the client does
    not build its own `Client` — `open_server` does, for every plugin in this
    system — so that module is where the construction happens and therefore where
    a test has to stand in for it.  The name is `Peer` because that is what
    `open_server` builds: a `Client` that says which home each call is for.
    """
    monkeypatch.setattr(protocol_module, "Peer", lambda *a, **k: transport)


def sent(transport: FakeTransport, tool: str) -> list[dict[str, Any]]:
    return [arguments for name, arguments in transport.sent if name == tool]


@pytest.mark.asyncio
async def test_a_turn_names_the_client_it_speaks_for(monkeypatch) -> None:
    """The conversation id *is* the conversation, so it goes out with every message.

    There is no second call to make first: the server starts a conversation
    under a key it has not seen, so naming the key is the whole of addressing
    one.  That is what makes a handle unnecessary — and with it the "your
    conversation is gone" path callers would otherwise need.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient(
        "http://test/mcp", agent="jack", model="deepseek/deepseek-flash"
    )

    await client.connect()
    await client.run_message(
        "hi", lambda event: None, images=["data:image/png;base64,AA"]
    )

    (arguments,) = sent(transport, "send_message")
    assert arguments == {
        "agent": "jack",
        "subagent": "",
        "prompt": "hi",
        "channel": "tui",
        "model": "deepseek/deepseek-flash",
        "images": ["data:image/png;base64,AA"],
        # And that this caller can be asked a question mid-run: a window with a
        # person at it draws the `_approve` prompt and answers it, so its runs
        # wait for a person rather than running unasked (`slife.tui.app`,
        # SDD §7.7).
        "watched": True,
    }
    assert client.conversation_id == ("jack", "")


@pytest.mark.asyncio
async def test_a_headless_window_declares_its_turns_unwatched(monkeypatch) -> None:
    """**Nobody at a headless window can answer a prompt.**

    `watched` is "this caller can be asked a question mid-run and will answer
    it": a terminal presses `y`, a `--headless` window draws nothing and reads
    no key.  It declares False, so its runs follow §7.7's no-person rule —
    `_approve` runs unasked (or is refused on an unattended org post) and a
    blocking surface is refused at once — the same as a subagent's run.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack", watched=False)

    await client.connect()
    await client.run_message("hi", lambda event: None)

    (arguments,) = sent(transport, "send_message")
    assert arguments["watched"] is False


@pytest.mark.asyncio
async def test_a_payload_says_nothing_it_does_not_have_to(monkeypatch) -> None:
    """An absent key and an empty one mean the same thing to the server — it
    chooses — so the payload sends neither rather than both spellings."""
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")

    await client.connect()
    await client.run_message("hi", lambda event: None)

    (arguments,) = sent(transport, "send_message")
    assert "model" not in arguments
    assert "images" not in arguments
    # The channel is not optional: this client exists to serve one window, and
    # that is a fact about the caller rather than something it may lack.
    assert arguments["channel"] == "tui"


@pytest.mark.asyncio
async def test_a_turn_streams_with_no_deadline(monkeypatch) -> None:
    """A run's events arrive as progress, and its length is its own business.

    Passing a handler is what makes the SDK attach a progress token; without
    one the server's `report_progress` is a silent no-op and the window shows
    nothing until the answer lands.  And the call has no clock, because a run
    lasts as long as the model takes — not as long as a management ask is
    allowed to (`_stream_call`).
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")

    await client.connect()
    await client.run_message("hi", lambda event: None)

    (options,) = transport.options
    assert options["progress_handler"] is not None
    assert options["timeout"] is None


@pytest.mark.asyncio
async def test_a_subagent_name_is_carried_as_part_of_the_id(monkeypatch) -> None:
    """The second half of the id is what makes a worker a separate conversation.

    A TUI is never a worker, so it does not pass one — but the id it sends has
    the same shape either way, which is what lets every server key on one thing.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack", subagent="helper")

    await client.connect()
    await client.run_message("hi", lambda event: None)

    assert client.conversation_id == ("jack", "helper")
    assert sent(transport, "send_message")[0]["subagent"] == "helper"


@pytest.mark.asyncio
async def test_switching_names_the_model_and_adopts_it(monkeypatch) -> None:
    """The tool the model calls, and the reference every later run carries.

    **Adopting it is what makes a switch outlive the conversation it was made
    in.**  The model goes out with every message and the server reads it when a
    conversation *starts*, so a client that kept the model it was built with
    would bring the old one back the moment that conversation was started again
    — after the server let an idle one go, or in the next window.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack", model="local/big")
    await client.connect()

    answer = await client.switch_model("local/small")

    assert sent(transport, "model_switch") == [{"ref": "local/small"}]
    assert answer["default"] == "local/small", "the server's own facts"
    await client.run_message("hi", lambda event: None)
    assert sent(transport, "send_message")[-1]["model"] == "local/small"


@pytest.mark.asyncio
async def test_a_refused_switch_is_not_adopted(monkeypatch) -> None:
    """**The absence of a failure is the adoption**, not a text prefix.

    `model_switch` refuses by raising (`ToolError`), which `_call_tool`
    re-raises untouched because the server answered and the connection is fine.
    So the reference is carried when the call returns at all — not read off a
    `[refused]` prefix in the text — and carrying it anyway on a refusal would
    pin the *next* conversation to a model this client has just been told does
    not exist.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack", model="local/big")
    await client.connect()

    async def refuse(name, arguments, **kwargs):
        if name == "model_switch":
            raise ToolError("`local/nope` is not a model this config defines.")
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", refuse)

    with pytest.raises(ToolError):
        await client.switch_model("local/nope")

    await client.run_message("hi", lambda event: None)
    assert sent(transport, "send_message")[-1]["model"] == "local/big"


@pytest.mark.asyncio
async def test_reset_names_the_conversation_and_reads_its_answer(monkeypatch) -> None:
    """`Ctrl+N`'s wire: the tool, the conversation id, and a bool answer."""
    transport = FakeTransport(tools=("send_message", "reset"))
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack", subagent="worker")
    await client.connect()

    answer = await client.reset()

    assert answer == {"reset": True}
    assert sent(transport, "reset") == [{"agent": "jack", "subagent": "worker"}]


@pytest.mark.asyncio
async def test_an_unreadable_reset_answer_is_not_a_cleared_conversation(
    monkeypatch,
) -> None:
    """A payload without a bool `reset` is another build, not a clear (SDD App. C)."""
    transport = FakeTransport(tools=("send_message", "reset"))
    transport.reset_data = {"reset": "yes"}
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    with pytest.raises(ConnectionError, match="answer the reset"):
        await client.reset()


@pytest.mark.asyncio
async def test_a_failed_turn_keeps_the_connection(monkeypatch) -> None:
    """A `ToolError` is the server answering, not the transport dying.

    Dropping the connection here would turn a bad API key into a reconnect storm
    on every retry.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    async def explode(name, arguments, **kwargs):
        if name == "send_message":
            raise ToolError("the API key did not resolve")
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", explode)

    with pytest.raises(ToolError, match="API key"):
        await client.run_message("hi", lambda event: None)
    assert client.conversation_id == ("jack", "")


@pytest.mark.asyncio
async def test_an_answer_without_text_is_refused_rather_than_drawn_empty(
    monkeypatch,
) -> None:
    """A run whose answer is not `text` is a failure, not a finished one.

    `send_message`'s answer is a contract — the window draws `text` as the
    answer — and a payload without it was read as `""`: a question with no answer
    and no error, which the window presents as a completed run (SDD
    SDD Appendix C: a value that cannot be read is not a value that is absent).  The
    shape fails loudly, quoting what did come back, and the connection stays
    because the server answered.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)

    async def no_text(name, arguments, **kwargs):
        if name == "send_message":
            return SimpleNamespace(data={"model": "fake/model"})
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", no_text)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    with pytest.raises(ConnectionError) as raised:
        await client.run_message("hi", lambda event: None)

    assert "fake/model" in str(raised.value), "the answer is quoted, not summarised"
    assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_an_answer_without_a_bool_injected_is_refused(monkeypatch) -> None:
    """**The flag is part of the reply contract.**

    The agent server's one reply literal always writes `injected`; a missing or
    non-bool flag is an answer this build cannot read.  Defaulting it to False
    would draw a folded reply as its own run — the opposite of what the flag
    exists to say.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)

    async def no_flag(name, arguments, **kwargs):
        if name == "send_message":
            return SimpleNamespace(data={"text": "hi", "injected": "yes"})
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", no_flag)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    with pytest.raises(ConnectionError) as raised:
        await client.run_message("hi", lambda event: None)

    assert "injected" in str(raised.value), "the answer is quoted"
    assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_a_transcript_without_messages_is_not_an_empty_history(
    monkeypatch,
) -> None:
    """A blank history and a conversation that never ran are different answers.

    A name with no history is answered with a real, empty `messages`; a reply
    whose `messages` cannot be read is damage, and reading it as `[]` would
    leave the window blank with `_restore` marked done for the rest of the
    conversation.  It raises instead, so the retry path runs (SDD Appendix C: a
    failure is not a verdict).
    """
    transport = FakeTransport()
    install(monkeypatch, transport)

    async def no_messages(name, arguments, **kwargs):
        if name == "transcript":
            return SimpleNamespace(data={"plan": []})
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", no_messages)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    with pytest.raises(ConnectionError) as raised:
        await client.transcript()

    assert "message list" in str(raised.value), "the answer is quoted, not summarised"
    assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_a_transcript_carries_the_plan_with_the_turns(monkeypatch) -> None:
    """One opening read, two fields: the window draws the history and the plan.

    The plan is validated through its own module, so a list this build would not
    have written is refused rather than drawn as a plan it did.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)

    async def with_plan(name, arguments, **kwargs):
        if name == "transcript":
            return SimpleNamespace(
                data={
                    "messages": [],
                    "plan": [{"text": "read the config", "status": "active"}],
                }
            )
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", with_plan)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    conversation = await client.transcript()

    assert conversation.messages == []
    assert conversation.plan == [{"text": "read the config", "status": "active"}]


@pytest.mark.asyncio
async def test_a_transcript_without_a_plan_is_not_an_empty_plan(monkeypatch) -> None:
    """A missing `plan` is damage: the server writes one even when it is empty."""
    transport = FakeTransport()
    install(monkeypatch, transport)

    async def no_plan(name, arguments, **kwargs):
        if name == "transcript":
            return SimpleNamespace(data={"messages": []})
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", no_plan)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    with pytest.raises(ConnectionError) as raised:
        await client.transcript()

    assert "plan" in str(raised.value)
    assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_a_plan_the_build_would_not_have_written_is_refused(monkeypatch) -> None:
    """A status outside the four is a plan this client will not draw."""
    transport = FakeTransport()
    install(monkeypatch, transport)

    async def odd_plan(name, arguments, **kwargs):
        if name == "transcript":
            return SimpleNamespace(
                data={
                    "messages": [],
                    "plan": [{"text": "one", "status": "doing"}],
                }
            )
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", odd_plan)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    with pytest.raises(ConnectionError, match="plan"):
        await client.transcript()
    assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_an_unreadable_switch_answer_is_not_a_successful_switch(
    monkeypatch,
) -> None:
    """`""` is not a refusal, so a shape this build cannot read is raised.

    `switch_model` adopts the reference unless the answer starts with the
    refusal prefix — so an unreadable answer read as `""` read as a *successful*
    switch: the client moved its ref and the bar described a model that is not
    the one answering.  The unknown shape fails, and the model in hand is kept
    (SDD Appendix C: a failure is not a verdict).
    """
    transport = FakeTransport()
    install(monkeypatch, transport)

    async def odd_shape(name, arguments, **kwargs):
        if name == "model_switch":
            return SimpleNamespace(data={"switched": True})
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", odd_shape)
    client = MCPAgentClient("http://test/mcp", agent="jack", model="local/big")
    await client.connect()

    with pytest.raises(ConnectionError):
        await client.switch_model("local/small")

    await client.run_message("hi", lambda event: None)
    assert sent(transport, "send_message")[-1]["model"] == "local/big", (
        "a ref was adopted from an answer nobody could read"
    )


@pytest.mark.asyncio
async def test_an_unreadable_approval_answer_is_not_a_taken_answer(monkeypatch) -> None:
    """The empty sentence is a real answer, so an unreadable shape is refused.

    `""` means a waiting run took the answer — a race, not an error.  A
    payload without a readable `text` read as that empty would present a
    different build's answer as "the run moved on", and a non-dict raised
    `AttributeError` on the way there, reported as a delivery failure.  Both
    refuse instead, quoting the payload, and the connection stays: the server
    answered, and it is the answer this build cannot read (SDD Appendix C,
    invariant 11).
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    for payload in ({"answered": True}, ["text"], None):

        async def odd_shape(name, arguments, _payload=payload, **kwargs):
            if name == "answer_approval":
                return SimpleNamespace(data=_payload)
            return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

        monkeypatch.setattr(transport, "call_tool", odd_shape)
        with pytest.raises(ConnectionError) as raised:
            await client.answer_approval("call-1", True)
        assert "answer the approval" in str(raised.value)
        assert repr(payload) in str(raised.value), (
            "the answer is quoted, not summarised"
        )
        assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_the_approval_answer_keeps_the_servers_sentence(monkeypatch) -> None:
    """Both outcomes are the server's own: the empty when a run took it, the
    sentence when nothing was waiting — read verbatim, not coerced."""
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    async def taken(name, arguments, **kwargs):
        if name == "answer_approval":
            return SimpleNamespace(data={"answered": True, "text": ""})
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", taken)
    assert await client.answer_approval("call-1", True) == ""

    async def overtaken(name, arguments, **kwargs):
        if name == "answer_approval":
            return SimpleNamespace(
                data={"answered": False, "text": "Nothing is waiting for an answer"}
            )
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", overtaken)
    assert (
        await client.answer_approval("call-1", False)
        == "Nothing is waiting for an answer"
    )


@pytest.mark.asyncio
async def test_a_management_call_drops_the_link_only_when_the_transport_does(
    monkeypatch,
) -> None:
    """One statement of the rule `model_switch`, `transcript` and `answer_approval` share.

    All three are ordinary asks of our own daemon, and spelling the same
    `try`/`except` out for each would make three copies of one rule, each a
    place the next caller could get it subtly wrong.  So the rule is pinned
    through one of them (`_call`): a `ToolError` is the server *answering* and
    the link stays; anything else is the transport itself, and dropping the
    client is what lets the app's lazy retry reconnect instead of believing it is
    connected to a server nothing is talking to.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    async def refuse(name, arguments, **kwargs):
        if name == "transcript":
            raise ToolError("the store is busy")
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", refuse)
    with pytest.raises(ToolError, match="busy"):
        await client.transcript()
    assert client.connected, "the server answered; the connection stays"

    async def die(name, arguments, **kwargs):
        raise ConnectionError("the socket went away")

    monkeypatch.setattr(transport, "call_tool", die)
    with pytest.raises(ConnectionError, match="socket"):
        await client.transcript()
    assert not client.connected, "the transport is gone; so is the client"


@pytest.mark.asyncio
async def test_a_streaming_call_drops_the_link_only_when_the_transport_does(
    monkeypatch,
) -> None:
    """The same rule on a held-open call.

    A stream has no answer to keep the link for, but a `ToolError` is still the
    server refusing *on a live connection* — reconnecting would only repeat the
    refusal — while anything else means the stream's own transport is gone.
    Pinned through the agent's watch, which is the shape every streaming caller
    shares (`_stream_call` → `_call`).
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")
    await client.connect()

    async def refuse(name, arguments, **kwargs):
        if name == "watch":
            raise ToolError("that conversation is not watchable")
        return await FakeTransport.call_tool(transport, name, arguments, **kwargs)

    monkeypatch.setattr(transport, "call_tool", refuse)
    with pytest.raises(ToolError, match="not watchable"):
        await client.watch(lambda item: None)
    assert client.connected, "the server answered; the connection stays"

    async def die(name, arguments, **kwargs):
        raise ConnectionError("the socket went away")

    monkeypatch.setattr(transport, "call_tool", die)
    with pytest.raises(ConnectionError, match="socket"):
        await client.watch(lambda item: None)
    assert not client.connected, "the transport is gone; so is the client"


@pytest.mark.asyncio
async def test_a_server_that_is_not_ours_is_refused(monkeypatch) -> None:
    """The URL may point at some other MCP server, and saying so beats a run
    that fails later with a message about an unknown tool.

    This transport reports no name, so the check falls back to the tool list —
    which is the weaker check, and the one that has to keep working.
    """
    install(monkeypatch, FakeTransport(tools=("stream_chat",)))
    client = MCPAgentClient("http://test/mcp")

    with pytest.raises(ConnectionError, match="not slife-agent"):
        await client.connect()


@pytest.mark.asyncio
async def test_a_server_that_says_it_is_something_else_is_refused(monkeypatch) -> None:
    """The name the handshake reports decides on its own.

    It is not a hint to combine with the tool list: a server that calls itself
    something else is not ours even if it happens to expose a tool by that name,
    which is exactly what a *stale* build of one of our own servers looks like.
    """
    install(monkeypatch, FakeTransport(name="someone-elses-server"))
    client = MCPAgentClient("http://test/mcp")

    with pytest.raises(ConnectionError, match="not slife-agent"):
        await client.connect()


@pytest.mark.asyncio
async def test_a_named_server_is_accepted_without_listing_tools(monkeypatch) -> None:
    """The common case: the handshake already answered, so nothing more is asked.

    `tools` is deliberately wrong here — if the name matches, the tool list is
    never consulted, and asserting that is how the round trip stays saved.
    """
    transport = FakeTransport(tools=("nothing_like_it",), name="slife-agent")
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp")

    await client.connect()
    await client.run_message("hi", lambda event: None)
    assert sent(transport, "send_message")[0]["prompt"] == "hi"


@pytest.mark.asyncio
async def test_the_subagent_list_is_read_for_the_window_s_own_agent(
    monkeypatch,
) -> None:
    """The picker's rows are the agent server's, one call with the agent's name."""
    transport = FakeTransport()
    install(monkeypatch, transport)
    transport.subagents_data = {
        "subagents": [
            {"name": "scout", "model": "", "role": "subagent"},
        ]
    }
    client = MCPAgentClient("http://test/mcp", agent="jack")

    await client.connect()
    found = await client.subagents()

    assert sent(transport, "subagents") == [{"agent": "jack"}]
    assert found == [{"name": "scout", "model": "", "role": "subagent"}]


@pytest.mark.asyncio
async def test_the_model_list_is_read_from_the_server(monkeypatch) -> None:
    """The picker's rows are `model_list`'s answer, read at the key.

    The payload is empty: which config the server reads is the transport's to
    say (the home on the connection), not the window's to name.  A row list
    this build cannot read raises rather than answering empty — a config with
    no models is a real, empty list (SDD Appendix C), and the connection stays
    because the server answered.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    rows = [
        {
            "ref": "local/big",
            "provider": "local",
            "model": "big",
            "name": "Big",
            "marks": ["default", "reasoning"],
            "context_window": 100_000,
            "max_tokens": 0,
        },
    ]
    transport.models_data = {"models": rows}
    client = MCPAgentClient("http://test/mcp", agent="jack")

    await client.connect()
    assert await client.models() == rows
    assert sent(transport, "model_list") == [{}]

    transport.models_data = {"models": [{"provider": "local"}]}
    with pytest.raises(ConnectionError):
        await client.models()
    assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_a_subagent_list_without_names_is_not_an_empty_list(monkeypatch) -> None:
    """A shape this build cannot read is refused, not drawn as "none".

    An agent with no subagents is a real, empty list; a payload whose rows have
    no names is damage, and reading it as empty is a picker that offers nothing
    and says nothing (SDD Appendix C).
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    transport.subagents_data = {"subagents": [{"role": "subagent"}]}
    client = MCPAgentClient("http://test/mcp", agent="jack")

    await client.connect()
    with pytest.raises(ConnectionError):
        await client.subagents()


@pytest.mark.asyncio
async def test_watching_names_the_conversation_and_asks_for_the_stream(
    monkeypatch,
) -> None:
    """A watch is a held-open call for one subagent, and it decodes its frames.

    Three things go out and each is load-bearing: the `(agent, subagent)` pair,
    because that is the conversation; the progress handler, because the server's
    report is a silent no-op without one; and no timeout, because the call lasts
    as long as the view does.
    """
    transport = FakeTransport()
    install(monkeypatch, transport)
    transport.watch_items = [
        encode_watch(Snapshot([])),
        encode_watch(RunStarted("hello", "subagent:jack")),
    ]
    client = MCPAgentClient("http://test/mcp", agent="jack", subagent="scout")
    seen: list[Any] = []

    await client.connect()
    await client.watch(seen.append)

    assert transport.sent == [
        ("watch", {"agent": "jack", "subagent": "scout"}),
    ]
    (options,) = transport.options
    assert options["progress_handler"] is not None
    assert options["timeout"] is None
    assert seen == [
        Snapshot([]),
        RunStarted("hello", "subagent:jack"),
    ]


# --- and the other direction: the window's own inbox --------------------------


class FakeWindowTransport:
    """The MCP client `MCPWindowClient` would have built, with the wire stubbed.

    It keeps the *options* as well as the payload, because the two facts that
    matter down here are not in the arguments at all: that a progress handler was
    supplied, and that the call is not on a clock.
    """

    def __init__(
        self, tools: tuple[str, ...] = (ATTACH,), *, name: str | None = None
    ) -> None:
        self.tools = tools
        self.server_info = SimpleNamespace(name=name) if name else None
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.options: list[dict[str, Any]] = []

    async def __aenter__(self) -> FakeWindowTransport:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def list_tools(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in self.tools]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], **kwargs: Any
    ) -> SimpleNamespace:
        self.sent.append((name, copy.deepcopy(arguments)))
        self.options.append(kwargs)
        return SimpleNamespace(data=None)

    async def push(self, handover: Handover) -> None:
        """What the plugin does to a window: one progress notification."""
        handler = self.options[-1]["progress_handler"]
        await handler(handover.ticket, None, encode(handover))


@pytest.mark.asyncio
async def test_attaching_names_the_agent_and_asks_for_the_stream(monkeypatch) -> None:
    """Three things go out, and each is load-bearing.

    The **agent**, because that is what picks the conversation — the address is one
    for every window.  The **progress handler**, because the plugin's push is
    a silent no-op without one: a window that omitted it would be handed nothing
    while every `submit` still succeeded.  And **no timeout**, because the call
    lasts as long as the window does, so the default would detach a terminal that
    had merely been open a while.
    """
    transport = FakeWindowTransport()
    install(monkeypatch, transport)
    client = MCPWindowClient("http://test/mcp", agent="jack")

    await client.connect()
    await client.attach(lambda handover: None)

    assert transport.sent == [(ATTACH, {"agent": "jack"})]
    (options,) = transport.options
    assert options["progress_handler"] is not None
    assert options["timeout"] is None


@pytest.mark.asyncio
async def test_a_pushed_message_arrives_as_a_handover(monkeypatch) -> None:
    """The words and their channel, decoded once and handed straight on."""
    transport = FakeWindowTransport()
    install(monkeypatch, transport)
    client = MCPWindowClient("http://test/mcp", agent="jack")
    seen: list[Handover] = []

    await client.connect()
    await client.attach(seen.append)
    await transport.push(Handover(ticket=4, text="hi", channel="wechat"))

    assert seen == [Handover(ticket=4, text="hi", channel="wechat")]


@pytest.mark.asyncio
async def test_a_line_that_is_not_a_handover_is_dropped(monkeypatch) -> None:
    """The stream is somebody else's too, in principle.

    A notification this build has no word for is a line not shown rather than a
    window that dies on it — `slife.libs.agent.events.decode`'s rule, for its reason.
    """
    transport = FakeWindowTransport()
    install(monkeypatch, transport)
    client = MCPWindowClient("http://test/mcp", agent="jack")
    seen: list[Handover] = []

    await client.connect()
    await client.attach(seen.append)
    handler = transport.options[-1]["progress_handler"]
    await handler(1, None, '{"t":"text","d":"someone elses"}')
    await handler(2, None, None)

    assert seen == []


@pytest.mark.asyncio
async def test_an_inbox_that_is_not_ours_is_refused(monkeypatch) -> None:
    """A `tui` address pointed at anything else fails here, by name."""
    install(monkeypatch, FakeWindowTransport(tools=("stream_chat",)))
    client = MCPWindowClient("http://test/mcp", agent="jack")

    with pytest.raises(ConnectionError, match="not slife-tui"):
        await client.connect()


@pytest.mark.asyncio
async def test_the_task_list_is_read_from_the_task_server(monkeypatch) -> None:
    """The picker's list is the agent-task server's, with the caller's identity.

    The server cannot guess whose tasks a shared process is being asked about,
    so the conversation id rides in `_meta`; the list itself is the server's
    rows, passed through to the picker.
    """
    transport = FakeTransport(tools=("agent_task_list",))
    transport.tasks_data = {"tasks": [{"name": "research", "status": "running"}]}
    install(monkeypatch, transport)
    client = MCPAgentTaskClient("http://test/mcp", agent="jack")

    await client.connect()
    rows = await client.tasks()

    assert rows == [{"name": "research", "status": "running"}]
    (arguments,) = sent(transport, "agent_task_list")
    assert arguments == {}
    assert transport.options[-1]["meta"]["slife/client"]["agent"] == "jack"
    await client.close()


@pytest.mark.asyncio
async def test_a_task_watch_streams_its_brief_and_has_no_deadline(monkeypatch) -> None:
    """The watch call is the screen's lifetime, so it is the one with no clock.

    The progress handler is what makes the SDK attach a token; without one the
    server's `report_progress` is a silent no-op and the screen would be handed
    nothing.
    """
    transport = FakeTransport(tools=("agent_task_list", "watch"))
    transport.watch_items = [
        encode_watch(Snapshot([])),
        encode_watch(TaskBrief("research", "find it", "running")),
        encode_watch(Closed("the task finished")),
    ]
    install(monkeypatch, transport)
    client = MCPAgentTaskClient("http://test/mcp", agent="jack", name="research")
    seen: list[Any] = []

    await client.connect()
    await client.watch(seen.append)

    assert seen == [
        Snapshot([]),
        TaskBrief("research", "find it", "running"),
        Closed("the task finished"),
    ]
    (arguments,) = sent(transport, "watch")
    assert arguments == {"name": "research"}
    options = transport.options[-1]
    assert options["timeout"] is None
    assert callable(options["progress_handler"])
    await client.close()


@pytest.mark.asyncio
async def test_a_task_list_this_build_cannot_read_raises(monkeypatch) -> None:
    """A row with no name is damage, not an empty list."""
    transport = FakeTransport(tools=("agent_task_list",))
    transport.tasks_data = {"tasks": [{"status": "running"}]}
    install(monkeypatch, transport)
    client = MCPAgentTaskClient("http://test/mcp", agent="jack")

    await client.connect()
    with pytest.raises(ConnectionError, match="agent-task server did not return"):
        await client.tasks()


class FakeAnswerTransport:
    """The window's answer connection, as a client a test can fail on demand."""

    def __init__(self, *, data: Any = None, error: Exception | None = None) -> None:
        self.tools = (ANSWER_SIGN,)
        self.server_info = None
        self.data = data
        self.error = error
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> FakeAnswerTransport:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def list_tools(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in self.tools]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], **kwargs: Any
    ) -> SimpleNamespace:
        self.sent.append((name, copy.deepcopy(arguments)))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(data=self.data)


@pytest.mark.asyncio
async def test_a_signature_answer_without_its_sentence_is_refused(monkeypatch) -> None:
    """**A damaged answer is not the empty one.**  `""` is the app's "a row took
    it"; a payload without `text` is another build, and reading it as that empty
    loses the person's yes/no with nothing anywhere saying so.
    """
    install(monkeypatch, FakeAnswerTransport(data={"answered": True}))
    client = MCPWindowClient("http://test/mcp", agent="jack")

    with pytest.raises(ConnectionError, match="answer the signature"):
        await client.answer_sign(7, True)


@pytest.mark.asyncio
async def test_a_signature_answer_keeps_its_sentence(monkeypatch) -> None:
    install(
        monkeypatch,
        FakeAnswerTransport(data={"answered": False, "text": "nothing is waiting"}),
    )
    client = MCPWindowClient("http://test/mcp", agent="jack")

    assert await client.answer_sign(7, True) == "nothing is waiting"


@pytest.mark.asyncio
async def test_a_dead_answer_connection_is_dropped(monkeypatch) -> None:
    """The transport rule the other calls keep: a failed link is not reused.

    Without it every later signature on that connection would fail the same way, and
    the peer's `sign` call would wait out its deadline each time.
    """
    install(monkeypatch, FakeAnswerTransport(error=ConnectionError("dropped")))
    client = MCPWindowClient("http://test/mcp", agent="jack")

    with pytest.raises(ConnectionError, match="dropped"):
        await client.answer_sign(7, True)

    assert client._answer_client is None


@pytest.mark.asyncio
async def test_the_async_task_table_is_read_for_the_window_s_agent(monkeypatch) -> None:
    """The dashboard's table is the agent server's, one call with the agent's name."""
    transport = FakeTransport()
    install(monkeypatch, transport)
    rows = [
        {
            "task_id": "a1",
            "tool": "slow",
            "call_id": "c1",
            "status": "running",
            "subagent": "",
            "delivered": False,
        }
    ]
    transport.async_tasks_data = {"tasks": rows}
    client = MCPAgentClient("http://test/mcp", agent="jack")

    await client.connect()
    assert await client.async_tasks() == rows
    assert sent(transport, "async_tasks") == [{"agent": "jack"}]

    transport.async_tasks_data = {"tasks": [{"tool": "slow"}]}
    with pytest.raises(ConnectionError, match="async task list"):
        await client.async_tasks()
    assert client.connected, "the server answered; the connection stays"


@pytest.mark.asyncio
async def test_cancelling_an_async_task_names_the_agent_and_the_task(
    monkeypatch,
) -> None:
    """A cancel names the agent and the id, and refuses an answer without a status."""
    transport = FakeTransport()
    install(monkeypatch, transport)
    client = MCPAgentClient("http://test/mcp", agent="jack")

    await client.connect()
    answer = await client.cancel_async_task("a1")

    assert sent(transport, "cancel_async_task") == [{"agent": "jack", "task_id": "a1"}]
    assert answer["status"] == "cancelled"

    transport.cancel_async_data = {"task_id": "a1"}
    with pytest.raises(ConnectionError, match="async task cancel"):
        await client.cancel_async_task("a1")


@pytest.mark.asyncio
async def test_the_task_cancel_carries_the_conversation_identity(monkeypatch) -> None:
    """The cancel is one management call with the agent's identity in `_meta`."""
    transport = FakeTransport(tools=("agent_task_list", "agent_task_cancel"))
    install(monkeypatch, transport)
    client = MCPAgentTaskClient("http://test/mcp", agent="jack")

    await client.connect()
    answer = await client.cancel("research")

    assert sent(transport, "agent_task_cancel") == [{"name": "research"}]
    assert transport.options[-1]["meta"]["slife/client"]["agent"] == "jack"
    assert answer["status"] == "cancelled"

    transport.task_cancel_data = {"name": "research"}
    with pytest.raises(ConnectionError, match="agent-task server did not answer"):
        await client.cancel("research")
    await client.close()


@pytest.mark.asyncio
async def test_the_hub_states_keep_the_rows_and_the_catalogue_health(
    monkeypatch,
) -> None:
    """The dashboard's server rows are the hub's answer, and the bar reduces them."""
    transport = FakeTransport(tools=("list_tools",))
    transport.servers_data = {
        "catalogue": "",
        "servers": [
            {"name": "desk", "kind": "mcp", "state": "ready", "tools": 2, "loaded": 1},
            {
                "name": "plug",
                "kind": "plugin",
                "state": "ready",
                "tools": 1,
                "loaded": 1,
            },
        ],
    }
    install(monkeypatch, transport)
    client = MCPServersClient("http://test/mcp")

    await client.connect()
    states = await client.states()

    assert sent(transport, "servers") == [{"fresh": False}]
    assert states.catalogue == ""
    assert [row["name"] for row in states.servers] == ["desk", "plug"]
    assert await client.counts() == ServerCounts(
        ready=1, total=1, failed=0, connecting=0, off=0
    )
    await client.states(fresh=True)
    assert sent(transport, "servers")[-1] == {"fresh": True}

    transport.servers_data = {"catalogue": 5, "servers": []}
    with pytest.raises(ConnectionError, match="catalogue's health"):
        await client.states()


@pytest.mark.asyncio
async def test_the_catalogue_is_walked_page_by_page(monkeypatch) -> None:
    """The whole catalogue is pages of `tool_catalogue`, ended by its `total`."""
    transport = FakeTransport(tools=("list_tools",))
    transport.catalogue_data = [
        {"tools": [{"name": "a"}], "total": 2, "limit": 200, "offset": 0},
        {"tools": [{"name": "b"}], "total": 2, "limit": 200, "offset": 1},
    ]
    install(monkeypatch, transport)
    client = MCPServersClient("http://test/mcp")

    await client.connect()
    page = await client.catalogue()

    assert [row["name"] for row in page.tools] == ["a", "b"]
    assert page.total == 2
    assert sent(transport, "tool_catalogue") == [
        {"limit": 200, "offset": 0},
        {"limit": 200, "offset": 1},
    ]

    transport.catalogue_data = {"tools": "not a list", "total": 2}
    with pytest.raises(ConnectionError, match="catalogue page"):
        await client.catalogue()


@pytest.mark.asyncio
async def test_loading_and_unloading_a_tool_use_the_hub_s_verdicts(monkeypatch) -> None:
    """Load and unload are the hub's two management calls, verdicts passed through."""
    transport = FakeTransport(tools=("list_tools",))
    transport.load_data = {"loaded": ["calc"], "refused": [], "unloaded": []}
    transport.unload_data = {
        "unloaded": ["calc"],
        "refused": [],
        "no_load_state": [],
        "unknown": [],
        "not_loaded": [],
    }
    install(monkeypatch, transport)
    client = MCPServersClient("http://test/mcp")

    await client.connect()
    assert (await client.load_tool("calc"))["loaded"] == ["calc"]
    assert (await client.unload_tool("calc"))["unloaded"] == ["calc"]
    assert sent(transport, "tool_load") == [{"name": "calc"}]
    assert sent(transport, "tool_unload") == [{"name": "calc"}]

    transport.load_data = {"loaded": "calc"}
    with pytest.raises(ConnectionError, match="answer the load"):
        await client.load_tool("calc")
    transport.unload_data = {"unloaded": []}
    with pytest.raises(ConnectionError, match="answer the unload"):
        await client.unload_tool("calc")


@pytest.mark.asyncio
async def test_a_family_switch_names_the_entry_and_its_new_state(monkeypatch) -> None:
    """One class serves both families: the switch is one call and its own report."""
    transport = FakeTransport(tools=("mcp_set_enabled",))
    install(monkeypatch, transport)
    client = MCPFamilyClient(
        "http://test/mcp", server_name="slife-mcp-tools", enable_tool="mcp_set_enabled"
    )

    await client.connect()
    answer = await client.set_enabled("desk", False)

    assert sent(transport, "mcp_set_enabled") == [{"name": "desk", "enabled": False}]
    assert answer == {"name": "desk", "enabled": False, "state": "off"}

    transport.switch_data = {"name": "desk"}
    with pytest.raises(
        ConnectionError, match="slife-mcp-tools did not answer the switch"
    ):
        await client.set_enabled("desk", True)


@pytest.mark.asyncio
async def test_the_schedule_ledger_is_read_and_run_with_the_agents_identity(
    monkeypatch,
) -> None:
    """Every schedule call carries the agent's identity; reads and actions are the
    schedule server's own tools."""
    transport = FakeTransport(tools=("schedule_list",))
    transport.schedule_tasks_data = {
        "tasks": [{"name": "daily", "cron": "0 9 * * *", "next_run": "2027-01-03"}]
    }
    transport.schedule_runs_data = {
        "runs": [{"name": "daily", "due_at": "2027-01-02", "status": "missed"}]
    }
    install(monkeypatch, transport)
    client = MCPScheduleClient("http://test/mcp", agent="jack")

    await client.connect()
    tasks = await client.tasks()
    runs = await client.runs(limit=5)
    started = await client.run_now("daily")
    backfill = await client.run_now("daily", due_at="2027-01-02")
    skipped = await client.skip(
        "daily", "2027-01-02", note="skipped from the dashboard"
    )

    assert tasks[0]["name"] == "daily" and runs[0]["status"] == "missed"
    assert sent(transport, "schedule_list") == [{"limit": 200}]
    assert sent(transport, "schedule_runs") == [{"limit": 5}]
    assert sent(transport, "schedule_run_now") == [
        {"name": "daily"},
        {"name": "daily", "due_at": "2027-01-02"},
    ]
    assert sent(transport, "schedule_run_skip") == [
        {"name": "daily", "due_at": "2027-01-02", "note": "skipped from the dashboard"}
    ]
    for options in transport.options:
        assert options["meta"]["slife/client"]["agent"] == "jack"
    assert started["status"] == "pending" and backfill["status"] == "pending"
    assert skipped["status"] == "pending"

    transport.schedule_tasks_data = {"tasks": [{"cron": "* * * * *"}]}
    with pytest.raises(ConnectionError, match="schedule server did not return"):
        await client.tasks()


@pytest.mark.asyncio
async def test_the_peer_roster_is_read_without_joining_the_mesh(monkeypatch) -> None:
    """A roster read is one management call with the agent's identity in `_meta`."""
    transport = FakeTransport(tools=("peer_agent_list",))
    transport.roster_data = {
        "agent_name": "jack",
        "status": "online",
        "agents": [
            {"agent_name": "jack", "status": "online"},
            {"agent_name": "jill", "status": "online", "post": "coder.dev"},
        ],
        "error": "",
    }
    install(monkeypatch, transport)
    client = MCPPeerClient("http://test/mcp", agent="jack")

    await client.connect()
    roster = await client.roster()

    assert roster["agents"][1]["agent_name"] == "jill"
    assert sent(transport, "peer_agent_list") == [{}]
    assert transport.options[-1]["meta"]["slife/client"]["agent"] == "jack"
    assert transport.options[-1]["timeout"] is not None, "a roster read is on a clock"
    assert sent(transport, "join") == [], "a read must not put the agent on the mesh"

    transport.roster_data = {"agent_name": "jack", "status": "online"}
    with pytest.raises(ConnectionError, match="peer network did not return the roster"):
        await client.roster()
