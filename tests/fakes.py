"""Test doubles.

Six seams get faked, and each one exists because something real and slow sits
behind it: the model (an HTTP call to a provider), the embedding model (another
one), the agent server (a socket), the agent-task server's list (another
socket), the window's own inbox (another socket, and one the window *holds
open* rather than calls), and the observer (nothing — but a recorder is how a
test reads what happened).

Plus one that is not a seam but a *shape*: the set of plugins a toolhub will
ask for tools.  It is here because three test modules need it and none of them
owns it — see `plugin_transports`.
"""

from __future__ import annotations

import ast
import asyncio
import json
import operator
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool

from slife.libs.agent.events import RunEvent
from slife.libs.agent.messages import Message, StreamChatResult, ToolSpec
from slife.libs.agent.watch import WatchItem
from slife.libs.host.config import Config, plugin
from slife.libs.model.base import Chunk, Stream
from slife.libs.plugin.vocabulary import NOTE, Handover
from slife.libs.tool_load.kinds.autoload_unload import AutoloadUnloadPolicy
from slife.libs.tool_result import build_tool_result_policy
from slife.tui.client import Conversation, RunReply
from slife.tui.widgets import WINDOW_CHANNEL


@dataclass
class ListObserver:
    """Records every event it is handed, in order.

    The assertion surface for loop tests: the loop's contract is the sequence of
    events it emits, and comparing against a list is how that contract is stated
    without a mock library.
    """

    events: list[RunEvent] = field(default_factory=list)

    async def on_event(self, event: RunEvent) -> None:
        self.events.append(event)

    def kinds(self) -> list[str]:
        """Event type names, for asserting a shape without the payloads."""
        return [type(e).__name__ for e in self.events]


@dataclass
class RaisingObserver:
    """An observer that fails on every event.

    Exists to prove the loop survives a broken UI: a run that returns the right
    answer while nobody is watching is the behaviour under test.
    """

    async def on_event(self, event: RunEvent) -> None:
        raise RuntimeError("observer exploded")


@dataclass
class ScriptedTurn:
    """One scripted model response: what streams, and what the result is.

    `chunks` and `result` are separate because they are separate on the real
    wire — and keeping them separate in tests means a script *can* disagree with
    itself, which is how the "the result is authoritative" rule gets tested.
    """

    result: StreamChatResult
    chunks: list[Chunk] = field(default_factory=list)
    #: Seconds to sleep before yielding each chunk, for cancellation tests.
    delay: float = 0.0


class FakeBackend:
    """An :class:`~slife.libs.model.base.LLMBackend` that replays a script.

    Each call to :meth:`stream` consumes the next scripted run.  Running off
    the end raises rather than looping or returning empty: a test that makes
    more model calls than it scripted has a bug, and a silent empty response
    would turn that bug into a confusing assertion failure somewhere else.
    """

    def __init__(self, *turns: ScriptedTurn, name: str = "fake") -> None:
        self.name = name
        self._turns = list(turns)
        #: Every (messages, tools) pair the loop passed, for asserting what the
        #: loop actually sent — history handling is invisible otherwise.
        self.calls: list[tuple[list[Message], list[ToolSpec]]] = []

    def stream(self, messages: list[Message], tools: list[ToolSpec]) -> Stream:
        self.calls.append((list(messages), list(tools)))
        if not self._turns:
            raise AssertionError(
                f"FakeBackend ran out of scripted turns after {len(self.calls)} call(s)"
            )
        turn = self._turns.pop(0)
        return Stream(chunks=self._chunks(turn), result=self._result(turn))

    async def _chunks(self, turn: ScriptedTurn) -> AsyncIterator[Chunk]:
        for chunk in turn.chunks:
            if turn.delay:
                await asyncio.sleep(turn.delay)
            yield chunk

    async def _result(self, turn: ScriptedTurn) -> StreamChatResult:
        # Awaited after the chunk loop by the real caller; the sleep here is
        # what lets a cancellation test interrupt a run that is still going.
        if turn.delay:
            await asyncio.sleep(turn.delay)
        return turn.result


def text_turn(
    text: str,
    *,
    chunks: list[str] | None = None,
    delay: float = 0.0,  # timeouts: the value this test is built around, not a budget
):  # timeouts: the value this test is built around, not a budget
    """A scripted run that answers with text and calls no tools.

    `chunks` defaults to splitting the text one character at a time, which is
    the worst case for the streaming path and therefore the useful default.
    """
    pieces = chunks if chunks is not None else list(text)
    return ScriptedTurn(
        result=StreamChatResult(text=text, stop_reason="stop"),
        chunks=[Chunk(text=p) for p in pieces],
        delay=delay,
    )


class FakeAgentClient:
    """An :class:`~slife.tui.client.AgentClient` that replays run events.

    Takes a callable rather than a fixed list so a test can script a different
    response per prompt, and can raise to exercise the TUI's error path.
    """

    def __init__(
        self,
        respond: Callable[[str, Callable[[RunEvent], None]], str],
        *,
        connect_error: Exception | None = None,
    ) -> None:
        self._respond = respond
        self._connect_error = connect_error
        self.connected = False
        self.prompts: list[str] = []
        #: The channel each prompt was sent on, so a test can prove a message
        #: handed over by another channel kept its own.
        self.channels: list[str] = []
        #: The images sent with each prompt, so a test can assert the attachment
        #: reached the client rather than only that the file was read.
        self.images: list[list[str]] = []
        #: The receipt each prompt was sent with, so a test can prove a window
        #: that draws a cut-in asks the server to echo the id it will match.
        self.receipts: list[str] = []
        #: What `switch_model` was asked for, in order, so a test can prove the
        #: picker's choice reached the server rather than only that the picker
        #: closed.
        self.switches: list[str] = []
        #: What `switch_model` answers with — the agent server's facts, which is
        #: what the real tool returns (`default`, `previous`, `moved`).
        self.switch_answer: dict[str, Any] = {
            "default": "local/small",
            "previous": "local/big",
            "moved": 0,
        }
        #: What `switch_model` raises instead, when a test wants the other half.
        #: **A refusal is a raised `ToolError`**, which is the contract every
        #: tool in this system keeps, and the one path that must not move the
        #: bar.
        self.switch_error: Exception | None = None
        #: What `transcript` answers with — the previous conversation, as the
        #: window opened after a restart sees it.  Empty is the real answer for
        #: a name that has never run, and so is the default.
        self.messages: list[dict[str, Any]] = []
        #: And the plan that came with it.  Empty is a real answer — a
        #: conversation with no plan — so the strip is hidden by default.
        self.plan: list[dict[str, str]] = []
        #: How many times the history was read, so a test can prove a window
        #: reads it once rather than once per connection.
        self.reads = 0
        #: How many times `reset` was called, so a test can prove Ctrl+N reached
        #: the server rather than only emptying the window.
        self.resets = 0
        #: What `answer_approval` was called with, in order — the half of the
        #: `_approve` handshake that leaves the window (`slife.tui.app`).
        self.answers: list[tuple[str, bool]] = []
        #: What `answer_surface` was called with, in order — the blocking
        #: surface's half of the same handshake.
        self.surface_answers: list[tuple[str, dict[str, Any] | None, bool]] = []
        #: What `models` answers with — the rows `model_list` returns, as the
        #: agent server reads the config.  Empty is the real answer for a config
        #: that names no model.
        self.models_answer: list[dict[str, Any]] = []
        #: What `subagents` answers with — the directories the agent server
        #: would list.  Empty is the real answer for an agent that made none.
        self.subagents_answer: list[dict[str, Any]] = []
        #: What `async_tasks` answers with — the background-call table the
        #: agent server holds for this agent.
        self.async_tasks_answer: list[dict[str, Any]] = []
        #: What `cancel_async_task` was asked to cancel, in order.
        self.async_cancels: list[str] = []
        #: What `cancel_async_task` raises instead, when a test wants it to.
        self.async_cancel_error: Exception | None = None

    async def connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error
        self.connected = True

    async def transcript(self) -> Conversation:
        if not self.connected:
            raise ConnectionError("not connected")
        self.reads += 1
        return Conversation(list(self.messages), [dict(item) for item in self.plan])

    async def reset(self) -> dict[str, Any]:
        """Clear the conversation, as the real client asks the agent server."""
        if not self.connected:
            raise ConnectionError("not connected")
        self.resets += 1
        return {"reset": True}

    async def close(self) -> None:
        self.connected = False

    async def switch_model(self, ref: str) -> dict[str, Any]:
        """Answer the way the server does: the facts, or a raised refusal.

        It needs a connection for the same reason `run_message` does — the real one
        reaches for a client it may no longer have, and that is the failure the
        app's lazy retry is built on.
        """
        if not self.connected:
            raise ConnectionError("not connected")
        self.switches.append(ref)
        if self.switch_error is not None:
            raise self.switch_error
        return dict(self.switch_answer)

    async def answer_approval(self, request_id: str, approved: bool) -> str:
        """Answer the way the server does: the sentence is empty when taken.

        Empty means a waiting run took it; a sentence means nothing was
        waiting — the run ended first, which is a race and not an error.
        """
        if not self.connected:
            raise ConnectionError("not connected")
        self.answers.append((request_id, approved))
        return ""

    async def answer_surface(
        self,
        request_id: str,
        action: dict[str, Any] | None,
        cancelled: bool = False,
    ) -> str:
        """Answer the way the server does: empty when a waiting run took it."""
        if not self.connected:
            raise ConnectionError("not connected")
        self.surface_answers.append((request_id, action, cancelled))
        return ""

    async def models(self) -> list[dict[str, Any]]:
        """The list the agent server would answer with, scripted by the test.

        A test that changes it between two dashboard reads is the config moving
        under the window — the bug the read-at-open now sees through.
        """
        if not self.connected:
            raise ConnectionError("not connected")
        return [dict(one) for one in self.models_answer]

    async def subagents(self) -> list[dict[str, Any]]:
        """The list the agent server would answer with, scripted by the test."""
        if not self.connected:
            raise ConnectionError("not connected")
        return [dict(one) for one in self.subagents_answer]

    async def async_tasks(self) -> list[dict[str, Any]]:
        """The background-call table the agent server would answer with."""
        if not self.connected:
            raise ConnectionError("not connected")
        return [dict(one) for one in self.async_tasks_answer]

    async def cancel_async_task(self, task_id: str) -> dict[str, Any]:
        """Record one cancel and answer the way the server does."""
        if not self.connected:
            raise ConnectionError("not connected")
        self.async_cancels.append(task_id)
        if self.async_cancel_error is not None:
            raise self.async_cancel_error
        return {
            "task_id": task_id,
            "status": "cancelled",
            "tool": "slow",
            "call_id": "c1",
        }

    async def run_message(
        self,
        prompt: str,
        on_event: Callable[[RunEvent], None],
        *,
        channel: str = WINDOW_CHANNEL,
        images: list[str] | None = None,
        receipt: str = "",
    ) -> RunReply:
        """Run one scripted run, keeping the real client's contract.

        Two halves of that contract matter to the TUI and neither is obvious, so
        both are modelled here: a run needs a connection (the real one would
        reach for a client it no longer has), and a run that fails for any
        reason other than a refusal drops it — which is what `run_message`'s own
        `except` does, and what the app's retry is built on.

        The reply is a `RunReply`, because the app draws on whether a running
        run folded this message in.  A scripted run runs its own, so the flag
        is false; a test that wants the other half injects the cut-in event and
        returns `RunReply(answer, injected=True)`.
        """
        if not self.connected:
            raise ConnectionError("not connected")
        self.prompts.append(prompt)
        self.channels.append(channel)
        self.images.append(images or [])
        self.receipts.append(receipt)
        try:
            return RunReply(self._respond(prompt, on_event))
        except ToolError:
            # The server answered and refused *this* run; the link is fine.
            raise
        except Exception:
            self.connected = False
            raise


class FakeWatchClient:
    """A :class:`~slife.tui.client.WatchClient` that plays a scripted stream.

    `watch` hands every scripted item to the callback and then **holds the call
    open**, like the real one — a fake that returned would let the screen's
    worker finish while the view was still up and hide exactly the lifetime
    this class exists to exercise.  `finish` is for the other ending: a server
    that closed the conversation, whose call does return.  A test that wants to
    push something later calls `send`.
    """

    def __init__(
        self,
        items: tuple[WatchItem, ...] = (),
        *,
        finish: bool = False,
        connect_error: Exception | None = None,
    ) -> None:
        self.items = list(items)
        self.finish = finish
        self.connect_error = connect_error
        self.connected = False
        self.closed = False
        #: Set once `watch` has been entered, so a test can wait for the screen's
        #: worker rather than sleep on it.
        self.watching = asyncio.Event()
        #: The handler `watch` was handed, so a test can push live items.
        self.on_item: Callable[[WatchItem], None] | None = None

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def close(self) -> None:
        self.connected = False
        self.closed = True

    async def watch(self, on_item: Callable[[WatchItem], None]) -> None:
        if not self.connected:
            raise ConnectionError("not connected")
        self.on_item = on_item
        self.watching.set()
        for item in self.items:
            on_item(item)
        if self.finish:
            return
        # Held rather than returned, for `FakeWindowClient.attach`'s reason:
        # the real call is the view's lifetime.
        await asyncio.Event().wait()

    def send(self, item: WatchItem) -> None:
        """Push one item, as the server's progress stream does."""
        assert self.on_item is not None, "nothing has started watching"
        self.on_item(item)


class FakeAgentTaskClient:
    """An :class:`~slife.tui.client.AgentTaskClient` with a scripted list.

    The list is what the picker reads; the watch screen is handed a
    `FakeWatchClient` separately, because the app opens a connection of its own
    for the stream.  The two fakes are two lifetimes, which is the design the
    real clients have.
    """

    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self.connect_error = connect_error
        self.connected = False
        self.closed = False
        #: What `tasks` answers with — the rows `agent_task_list` returns.
        #: Empty is the real answer for an agent running nothing.
        self.tasks_answer: list[dict[str, Any]] = []
        #: What `cancel` was asked to cancel, in order.
        self.cancels: list[str] = []
        self.reads = 0

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def close(self) -> None:
        self.connected = False
        self.closed = True

    async def tasks(self) -> list[dict[str, Any]]:
        if not self.connected:
            raise ConnectionError("not connected")
        self.reads += 1
        return [dict(one) for one in self.tasks_answer]

    async def cancel(self, name: str) -> dict[str, Any]:
        """Record one cancel and answer the way the task server does."""
        if not self.connected:
            raise ConnectionError("not connected")
        self.cancels.append(name)
        return {
            "task_id": "t",
            "name": name,
            "status": "cancelled",
            "started_at": "",
            "finished_at": "",
        }


class FakeWindowClient:
    """A :class:`~slife.tui.client.WindowClient` that pushes on demand.

    The *other* direction from `FakeAgentClient`: this one is how a test plays
    the plugin, handing the window a message over the call it holds open.  What
    it records is what the window asked for, because "which agent am I" is the
    only thing a window says to its inbox.
    """

    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self._connect_error = connect_error
        self.connected = False
        #: The handler `attach` was handed, so a test can push a message — or
        #: several — down the session the way the plugin does.
        self.on_handover: Callable[[Handover], None] | None = None
        #: Set once `attach` has been entered, which is what a test waits on
        #: before pushing: the real call blocks, so "has it started" is a fact
        #: the fake has to say by hand.
        self.attaching = asyncio.Event()
        #: The signatures the window sent back, in order.
        self.sign_answers: list[tuple[int, bool, str]] = []

    async def connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error
        self.connected = True

    async def close(self) -> None:
        self.connected = False

    async def attach(self, on_handover: Callable[[Handover], None]) -> None:
        if not self.connected:
            raise ConnectionError("not connected")
        self.on_handover = on_handover
        self.attaching.set()
        # Held rather than returned, like the real one: a fake that came back
        # would let a test pass while the app's worker spun on a dead session.
        await asyncio.Event().wait()

    async def answer_sign(self, ticket: int, approved: bool, reason: str = "") -> str:
        self.sign_answers.append((ticket, approved, reason))
        return ""

    def push(self, text: str, channel: str = "wechat") -> None:
        """Hand the window one message, as the plugin's push does."""
        assert self.on_handover is not None, "nothing has attached"
        self.on_handover(Handover(ticket=1, text=text, channel=channel))

    def push_note(self, text: str) -> None:
        """Draw one harness line in the window, as the plugin's `note` does.

        The same road as `push` and no channel, which is what a note is: it is
        the harness talking, not somebody on a channel.
        """
        assert self.on_handover is not None, "nothing has attached"
        self.on_handover(Handover(ticket=2, text=text, channel="", kind=NOTE))


class FakeMeshClient:
    """A :class:`~slife.tui.client.MeshClient` that joins on demand.

    The third direction again: this one is how a test plays the A2A mesh, holding
    the window's agent online for as long as the window holds the call.  What it
    records is what went wrong, because a successful join is a call that does not
    come back — so `holding` is the whole of what a test can wait on.
    """

    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self._connect_error = connect_error
        self.connected = False
        #: Set once `hold` has been entered: the real call blocks until the
        #: window goes away, so "am I on the mesh" is a fact the fake says by
        #: hand, exactly as `FakeWindowClient.attaching` does for the inbox.
        self.holding = asyncio.Event()
        #: How many times the window tried, which is what says whether a refusal
        #: was retried rather than given up on.
        self.attempts = 0

    async def connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error
        self.connected = True

    async def close(self) -> None:
        self.connected = False

    async def hold(self) -> None:
        self.attempts += 1
        if not self.connected:
            raise ConnectionError("not connected")
        self.holding.set()
        # Held rather than returned, for the reason `attach` is: a fake that came
        # back would let a test pass while the app's worker spun on a dead mesh.
        await asyncio.Event().wait()


class RefusingMeshClient(FakeMeshClient):
    """A mesh that answers, and says no — a name another agent is holding.

    The one failure the window draws a line for, and the one it must not draw
    once per attempt: the reason does not change between them.
    """

    async def hold(self) -> None:
        self.attempts += 1
        raise ToolError("agent name 'jack' is already in use on default/default")


@dataclass
class StubEmbedder:
    """A deterministic stand-in for an embedding model.

    A bag of words over a fixed vocabulary — one slot per word, and one more
    slot for "none of them" — so that text sharing no word with the query is
    *orthogonal* to it rather than merely small.  That distinction is the whole
    point of the double: a nearly-zero vector points in almost the same
    direction as any single-word vector, so a stub that fell back to one ranks
    nonsense first and a test built on it passes for the wrong reason.

    `identity` and `dimension` are the two facts a store reads before it can
    build an index, and `calls` records every request so a test can prove a
    rebuild re-embedded rather than only re-recorded.
    """

    vocab: tuple[str, ...] = ("工具", "trump", "计算", "测试")
    identity: str = "stub:one"
    max_chars: int = 8000
    calls: list[list[str]] = field(default_factory=list)

    @property
    def dimension(self) -> int:
        """One slot per word, plus the one that means "none of them"."""
        return len(self.vocab) + 1

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        vectors: list[list[float]] = []
        for text in texts:
            lowered = text.lower()
            counts = [float(lowered.count(word)) for word in self.vocab]
            nowhere = not any(counts)
            counts.append(1.0 if nowhere else 0.0)
            vectors.append(counts)
        return vectors

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[tuple[int, float]] | None:
        """No cross-encoder: the contract's capability answer, not an error."""
        return None


async def keep_the_context(
    agent: str, subagent: str, model: str, messages: list[Any], *, usage: str = ""
) -> str:
    """A decision model that keeps every saved message in hand and recalls nothing.

    **The context plugin's other real seam, and the one that is easy to leave
    open.**  `build_server` takes `ask`, and an un-injected one is a *real model
    call*.  The document's message rows carry their ids as JSON (`"id": "..."`);
    the running run's rows (`cur.*`) always stay and are not listed.
    """
    ids: list[str] = []
    for message in messages:
        content = (
            message.get("content")
            if isinstance(message, dict)
            else getattr(message, "content", "")
        )
        if not isinstance(content, str):
            continue
        for match in re.finditer(r'"id":\s*"([^"]+)"', content):
            found = match.group(1)
            if found.startswith("cur.") or found in ids:
                continue
            ids.append(found)
    return json.dumps({"keep": ids})


@dataclass
class FailingEmbedder:
    """An embedding endpoint that is down.

    What it exists to prove is the save path's contract: a save that raises has
    to be a save that stored nothing.
    """

    identity: str = "stub:broken"
    dimension: int = 5
    max_chars: int = 8000
    message: str = "the embedding endpoint is down"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError(self.message)

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[tuple[int, float]] | None:
        raise RuntimeError(self.message)


def upstream_server() -> FastMCP:
    """A stand-in for somebody else's MCP server.

    **Here rather than in a test module.**  A double two modules need belongs
    where the other shared ones are, so every test can import it without
    depending on another test module's directory being on `sys.path`.
    """
    server = FastMCP("upstream")

    @server.tool
    def echo(text: str) -> str:
        """Echo it back."""
        return text

    @server.tool
    def boom() -> str:
        """Always fails, the way a real tool refuses a request."""
        raise ValueError("the peer said no")

    # A name a provider rejects, which is what the sanitiser exists for.  A real
    # one arrives this way: nothing in MCP stops an upstream from calling a tool
    # whatever it likes.
    server.add_tool(
        Tool.from_function(lambda: "ok", name="read.file", description="Dotted.")
    )
    return server


#: The `slife.yaml` every test home starts with.  **`providers:` and
#: `embeddings:` are the sections a file does not inherit** (SDD §4.1), so a
#: home needs at least these; everything else is left out and takes its built-in
#: default.  Both rows are `default_config()`'s, so a test that reads this file
#: gets the default configuration with those sections spelled out.
A_HOME_CONFIG = """\
providers:
  deepseek:
    api: openai-completions
    base_url: https://api.deepseek.com
    api_key: ${DEEPSEEK_API_KEY}
    models:
      - model: deepseek-flash
        name: DeepSeek Flash
        reasoning: true
        input: [text, image]
        context_window: 1000000
        max_tokens: 384000
        temperature: 0.7
        top_p: 1.0
embeddings:
  providers:
    local:
      base_url: http://127.0.0.1:17347/v1
      model: bge-m3
      api_key: local
"""


#: The `context.yaml` every test home starts with: the shipped `message_granularity`
#: definition, in the same shape the installer seeds.  A home without one is
#: refused at load (`slife.libs.host.context_config`), so a test that is about
#: that refusal removes the file.
A_HOME_CONTEXT = """\
version: 2
input:
  policy: as_tool_pairs
  policies:
    basic:
      kind: basic
    as_tool_pairs:
      kind: as_tool_pairs
tool_schema:
  tool_load:
    policy: default
    policies:
      default:
        kind: autoload_unload
messages:
  tool_result:
    policy: keep_head_tail_dump
    policies:
      keep_head_dump:
        kind: keep_head_dump
      keep_head_tail_dump:
        kind: keep_head_tail_dump
  live_context:
    compact_at: 0.9
    policy: message_granularity
    policies:
      message_granularity:
        kind: message_granularity
        ceiling: 0.8
        recall_page_limit: 80
        min_similarity: 0.52
        rerank_min_score: 0.3
trace:
  enabled: false
  path: runtime/context-trace
eval:
  policies: [message_granularity]
  ceiling_sweep: []
  out: runtime/eval-report.json
"""


def _select_surface(config: Config, path: str, policy: Any) -> Config:
    """*config* with surface *path* selecting *policy* (added if it is new)."""
    surface = config.context_config.surfaces[path]
    surfaces = {
        **config.context_config.surfaces,
        path: replace(
            surface,
            selected=policy.name,
            policies={**surface.policies, policy.name: policy},
        ),
    }
    return replace(
        config, context_config=replace(config.context_config, surfaces=surfaces)
    )


def with_tool_load(
    config: Config,
    *names: str,
    threshold: int | None = None,
    autoload: tuple[str, ...] | None = None,
) -> Config:
    """*config* with *names* added to the selected tool_load policy's autoload.

    `autoload` replaces the base list (an injected Config skips the loader's
    required-names check); default keeps the selected policy's own list.
    """
    policy = config.tool_load_policy
    base = policy.settings.autoload if autoload is None else autoload
    settings = replace(
        policy.settings,
        autoload=(*base, *names),
        threshold=threshold if threshold is not None else policy.settings.threshold,
    )
    updated = AutoloadUnloadPolicy(name=policy.name, settings=settings)
    return _select_surface(config, "tool_schema.tool_load", updated)


def with_tool_result(config: Config, *, bytes: int, kind: str | None = None) -> Config:
    """*config* with the selected tool_result policy's `bytes` replaced.

    *kind* switches the definition to another `messages.tool_result` kind
    (`keep_head_dump` or `keep_head_tail_dump`) under the same name.
    """
    policy = config.tool_result_policy
    settings = replace(policy.settings, bytes=bytes)
    chosen = policy.kind if kind is None else kind
    updated = build_tool_result_policy(policy.name, chosen, settings)
    return _select_surface(config, "messages.tool_result", updated)


def with_disabled_tools(config: Config, *names: str) -> Config:
    """*config* with the `tool_schema.tool_load` surface's `disable_tools` set."""
    surface = config.context_config.surfaces["tool_schema.tool_load"]
    settings = replace(surface.settings, disable_tools=tuple(names))
    return replace(
        config,
        context_config=replace(
            config.context_config,
            surfaces={
                **config.context_config.surfaces,
                "tool_schema.tool_load": replace(surface, settings=settings),
            },
        ),
    )


def with_input(config: Config, policy: Any) -> Config:
    """*config* with the `input` surface selecting *policy*.

    Uses `ContextConfig.selecting`, the same switch the loader's `selecting()`
    keeps: the selected policy's harness tools replace the previous policy's in
    `tool_schema.tool_load.autoload`.  A policy not yet defined on the surface
    is added under its name first.
    """
    context = config.context_config
    surface = context.surfaces["input"]
    if policy.name not in surface.policies:
        context = replace(
            context,
            surfaces={
                **context.surfaces,
                "input": replace(
                    surface, policies={**surface.policies, policy.name: policy}
                ),
            },
        )
    return replace(config, context_config=context.selecting("input", policy.name))


def with_compact_at(config: Config, compact_at: float) -> Config:
    """*config* with the live_context surface's shared `compact_at` replaced."""
    surface = config.context_config.surfaces["messages.live_context"]
    return replace(
        config,
        context_config=replace(
            config.context_config,
            surfaces={
                **config.context_config.surfaces,
                "messages.live_context": replace(
                    surface,
                    settings=replace(surface.settings, compact_at=compact_at),
                ),
            },
        ),
    )


def home_config(data_dir: Path) -> Path:
    """Write the files a home must have, and answer the config's path.

    **The required documents**, because a home without any of them is refused
    where it is used: `slife.yaml` and `context.yaml` at load.  A test that is
    about one of those refusals removes the file; every other test starts from
    the same home a running slife has.
    """
    return config_file(data_dir, A_HOME_CONFIG)


def a_home(directory: Path) -> Path:
    """Make *directory* a home a conversation can open in, and answer it."""
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def config_file(data_dir: Path, text: str) -> Path:
    """Write one config file where the loader will look for it, in a home.

    **One copy for every module that writes a home config.**  A test module
    writes a `slife.yaml` into the isolated data directory before building a
    server over it, and what it really owns is its own `CONFIG` text, so each
    keeps one line — a `partial` binding that default — and the writing happens
    here.
    """
    a_home(data_dir)
    path = data_dir / "slife.yaml"
    path.write_text(text, encoding="utf-8")
    context = data_dir / "context.yaml"
    if not context.exists():
        context.write_text(A_HOME_CONTEXT, encoding="utf-8")
    return path


def plugin_transports(
    config: Config,
    overrides: Mapping[str, Any] | None = None,
    client_factory: Any = None,
) -> dict[str, Any]:
    """What a toolhub built from `config` needs to reach its own plugins.

    **A hub with no plugins is a hub that lists nothing.**  It asks every
    server slife starts — that is where its tools come from, alongside the
    entries under `mcp:` — and it refuses to hand out a list when one of them
    does not answer, because a plugin that is not there is a system that has
    come apart rather than a model with fewer tools.

    So a test that builds a hub stands each one up, the way the launcher does.
    These are in-memory, and apart from the six below they offer the model
    nothing, which is what most plugins are: asking them is how "nothing for
    you" becomes a fact rather than an assumption.

    **Five are the real servers**, because the hub is not merely a client of
    them — each is the only process that knows something the hub has to ask
    for.  `context` holds the message log, on the deterministic `StubEmbedder`, so
    a test gets the real merge, the real search and the real budget with no
    embedding endpoint behind them.  `skills-server` and `cli-server` are where
    the rows in a default config come from, and `mcp-tools` and `restapi-tools`
    are where the entries under `mcp:` and `rest-api:` are reached and
    declared — a `blank_plugin` in any of their places would leave the model
    with an empty list and a search with nothing to find, which is a hub under
    test only if what is being tested is a hub with no plugins.

    `overrides` replaces or adds a transport by name — a plugin the test
    wants to misbehave, or an entry under `mcp:` it wants wired.
    """
    from slife.plugins.cli.server import build_server as build_cli
    from slife.plugins.context.server import build_server as build_context
    from slife.plugins.mcp_tools.server import build_server as build_mcp_tools
    from slife.plugins.restapi.server import build_server as build_restapi_tools
    from slife.plugins.skills.server import build_server as build_skills

    def for_plugin(name: str) -> Any:
        if name == "context":
            return lambda settings: build_context(
                config, embedder=StubEmbedder(), ask=keep_the_context
            )
        if name == "skills-server":
            return lambda settings: build_skills(config)
        if name == "cli-server":
            return lambda settings: build_cli(config)
        if name == "mcp-tools":
            # **The entries under `mcp:` are reached through this one now**,
            # so a test's fake upstreams are handed to it rather than to the hub
            # — which is why `overrides` is keyed by entry name and lands here.
            return lambda settings: build_mcp_tools(
                config, transports=overrides, client_factory=client_factory
            )
        if name == "restapi-tools":
            return lambda settings: build_restapi_tools(
                config, transports=overrides, client_factory=client_factory
            )
        return lambda settings: blank_plugin(plugin(name).name)

    transports: dict[str, Any] = {
        name: for_plugin(name) for name in config.plugins() if name != "toolhub"
    }
    transports.update(overrides or {})
    return transports


def answering(server: Any) -> Any:
    """A client factory that wires *every* entry to one in-memory server.

    **A transport a test did not wire still has to be reachable**, and that is
    the case the family plugins create: their management tools *add* entries,
    and an added entry names a command nothing in the test connected — so left
    to the real factory, `command: in-memory` would be spawned as a process and
    `uvx mcp-openapi-proxy` would be fetched.  Answering everything with the
    same in-memory server is what keeps those tests about the editing; the
    commands an entry names are never run.
    """

    def factory(_transport: Any, _handler: Any) -> Any:
        from fastmcp import Client

        return Client(server)

    return factory


async def poll_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 30.0,
    interval: float = 0.01,
) -> bool:
    """Wait for *predicate* to hold, polling; answers whether it held in time.

    A test's wait for an in-process event is patience, not a budget: a loaded
    CI runner stretches a few event-loop hops into seconds, so a fixed number
    of polls is a flake waiting for a slow machine.  The bound is wall-clock
    seconds and generous; a condition that holds answers at once.
    """
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(interval, remaining))


async def wait_until_settled(hub: Any, *, timeout: float = 60.0) -> None:
    """Wait until every source the hub *requires* is ready.

    **Both of the hub's answers bound their wait** (`ready.list_settle`), so a
    runner slow enough to exceed that bound answers with a source that is still
    connecting or has just failed an attempt — and a test that reads the
    catalogue there sees a half-written one, or is refused outright.  The bound
    is the design (a run must not wait for an `npx`), so a test that needs the
    whole catalogue waits for it explicitly rather than assuming the machine was
    fast.

    **`ready` and not "not connecting".**  A source whose attempt failed a
    moment ago is settled but not up, and the refusal `list_tools` makes is
    exactly about those sources.  A failed one is retried by the next ask
    below, which is how the wait ends rather than how it gives up.

    `servers` is the question, and asking it is also what keeps the wait honest:
    it starts the attempts that are not running and settles the ones that are.
    """
    deadline = time.monotonic() + timeout
    waiting: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        answer = await hub.call_tool("servers", {})
        rows = answer.data["servers"]
        waiting = [
            row for row in rows if row.get("required") and row.get("state") != "ready"
        ]
        if not waiting:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"a required source was not ready after {timeout}s — "
        + "; ".join(f"{row['name']}: {row['state']}" for row in waiting)
    )


def blank_plugin(name: str = "plugin") -> Any:
    """One of our own servers, answering, with nothing for the model.

    The ordinary case, and the one worth being able to state: a plugin whose
    tools belong to its own code is asked for a list like every other, and the
    answer is empty rather than absent.  Its advertised MCP name has to be the
    real plugin's, because a held upstream verifies identity exactly as a
    per-call `open_server` does.
    """
    from fastmcp import FastMCP

    return FastMCP(name)


_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


def evaluate(expression: str) -> int | float:
    """The four operations, for tests that want *a* tool and not a calculator.

    Tests use this evaluator to build a local tool whose result they can assert
    (`2+2` is `4`) and whose failure they can provoke (`1/0` raises
    `ZeroDivisionError`) — no security bounds, because the only expression it
    ever sees is a test's own.
    """

    def walk(node: ast.AST) -> int | float:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp):
            left, right = walk(node.left), walk(node.right)
            operate = _OPERATORS[type(node.op)]
            return operate(left, right)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -walk(node.operand)
        raise ValueError(f"unsupported expression: {ast.dump(node)}")

    return walk(ast.parse(expression, mode="eval"))
