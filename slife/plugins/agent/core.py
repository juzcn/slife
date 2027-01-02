"""The agent server's core: the conversations, and the resident loop on one.

`AgentCore` is the state and machinery `slife.plugins.agent.server` builds and
serves: the loops table (one conversation per key, created on first use), the
resident loop task and inbox that make one run at a time a fact rather than a
rule, and the run machinery around them — `send_message`, `_drive_run`, and
the watch/transcript reads, with `reset` clearing a conversation's context.

**One loop, many runs.**  A conversation is one continuous message stream in
one loop task.  Each submission to `send_message` joins the inbox, streams the
resident loop's events for its run, and returns that run's answer: under the
`as_tool_pairs` input policy the run begins with the input delivered as the
`_check_new_input` pair and closes with the answer recorded as the
`_check_new_answer` pair (`basic` writes a plain `user` message and a plain
assistant answer instead).  Between runs the loop waits on `Loop.ready`.

**Three subsystems sit beside it, and they take this module's narrow surface**
(`loops`, `current()`, `this_home()`) rather than a share of one closure:
`model_tools` edits the config a conversation resolves from, `recording` writes
a run's messages and keeps the live list in step, and `membership` makes and
unmakes a subagent.

**The removal claim is the loops table's, not each tool's.**  A name whose
directory is being deleted must not start a conversation — its first run would
save into the directory the removal then deletes — so `Conversations` holds the
claim and refuses it on the path that creates a loop (`start`) and on `reset`,
which asks the same object.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import (
    Awaitable,
    Callable,
    Coroutine,
    ItemsView,
    Iterator,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, cast

from fastmcp import Client, Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import FunctionTool

import slife.helpers.logcontext as logcontext
import slife.helpers.timeouts as _T
from slife.clients.toolclient import (
    ToolListing,
    acquire_tool,
    remote_catalogue,
    tool_lookup,
)
from slife.helpers.clock import now
from slife.helpers.threads import off_loop
from slife.libs.agent import attachments, plan
from slife.libs.agent.context import (
    CONTEXT_USAGE_SCHEMA,
    CONTEXT_USAGE_TEXT,
    context_usage_report,
    failure_text,
    run_failed_note,
    run_interrupted_note,
    run_prompt_lead,
    without_lead,
)
from slife.libs.agent.events import (
    ApprovalDelegated,
    RunEvent,
    RunObserver,
    SurfaceRequested,
    ToolApprovalRequested,
    ToolsCounted,
    coalesce_run_events,
    emit,
    encode,
)
from slife.libs.agent.loop import AgentLoop, AutoCall, AutoInput, RunResult
from slife.libs.agent.messages import Message, ToolCall, Usage
from slife.libs.agent.prompt import (
    opening_messages,
    organization_domain,
)
from slife.libs.agent.runtime import (
    ModelRef,
    RunRuntime,
)
from slife.libs.agent.tools import (
    ATTACH_IMAGE,
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    CONTEXT_USAGE,
    META_PROPERTIES,
    META_PROPERTIES_ORG,
    ApprovalRequest,
    ApprovalVerdict,
    CatalogueAnswer,
    Tool,
    ToolFailed,
    ToolRegistry,
)
from slife.libs.agent.watch import (
    Closed,
    RunStarted,
    Snapshot,
    WatchItem,
)
from slife.libs.agent.watch import (
    encode as encode_watch,
)
from slife.libs.agent.watchhub import Tap, WatchHub
from slife.libs.harness.approvals import request_approval
from slife.libs.harness.async_tasks import (
    CANCEL_ASYNC,
    CHECK_ASYNC,
    Deliver,
    cancel_async,
    check_async,
)
from slife.libs.harness.async_tasks import listing as async_task_listing
from slife.libs.harness.dumps import Compress
from slife.libs.harness.handover import DeliveryFailed, hand_over
from slife.libs.host import organization_doc
from slife.libs.host.config import Config
from slife.libs.host.paths import home, subagent_file
from slife.libs.host.runtime import STAFFING_ATTENDED, post_of, staffing_of
from slife.libs.host.subagents import SubagentSpec, subagent_spec
from slife.libs.input.contract import InputPolicy, adapt_saved
from slife.libs.live_context.contract import (
    AgentContext,
    ToolRefusal,
    measured_tokens,
    tool_for,
)
from slife.libs.live_context.registry import kind_runtime
from slife.libs.plugin.audience import (
    FOR_THE_MODEL,
    ConversationId,
    ConversationKey,
    conversation_key,
    conversation_meta,
    request_conversation,
    request_meta,
    run_of,
)
from slife.libs.plugin.protocol import (
    conversation_reader,
    describe,
    tool_payload,
    unreadable,
)
from slife.libs.plugin.vocabulary import (
    ASYNC_TASKS,
    CANCEL_ASYNC_TASK,
    NOTHING_WAITING,
    RESET,
    TRANSCRIPT,
    provider_refused,
)

from .recording import Recorder
from .state import ErrorReply, Loop, Outcome, Pending, Reply, RunModel

logger = logging.getLogger(__name__)

#: How many messages one loop may have waiting.  The client's per-call timeout
#: starts when the call is made, not when its run starts, so an unbounded queue
#: is an unbounded wait — and a wait longer than the timeout closes the stream
#: and cancels the run, which is the very way a message gets lost.  A bound is
#: what keeps "queued" from meaning "eventually dropped".
MAX_QUEUED = 32

#: How a conversation's results get fitted into it: whose conversation it is,
#: in return for the callback the loop asks.  A *builder* rather than the
#: callback, because the dump is written into that conversation's cabinet and
#: the key is what names which one.
Compressor = Callable[[ConversationId], Compress]

# The call the subagent network answers for a member that no longer exists is
# `slife.libs.plugin.vocabulary.FORGET`, imported by `membership`: it is not a
# tool the model has, and its only caller is `subagent_remove`.

#: The two tools that make and unmake a subagent — the whole of what this adds to
#: the mesh's vocabulary, and two verbs rather than four (SDD §3.5): a subagent
#: is *made* and *unmade*, and everything else it can do, it does with the tools
#: an agent has.
#:
#: **`_create` rather than `_set` or `_add`**, because the act is the thing
#: itself: the call takes a free name, writes `subagent.yaml` under it, and that
#: directory is what makes the name a member.  `_set` names what a second call
#: does to one already there — its model and role — which is the smaller half of
#: the tool; `_add` names the maker's list rather than the subagent, and the list
#: is only how the directory is found.
SUBAGENT_CREATE = "subagent_create"
SUBAGENT_REMOVE = "subagent_remove"


class RunObserverImpl:
    """Reports a run's events to the conversation's tap and the owner's outbox.

    **Two readers, one stream.**  The tap is the conversation's own record for
    watchers (synchronous, never blocks the run); the owner Pending's outbox is
    drained by `send_message` in the caller's task and forwarded as MCP
    progress notifications.  `publish` stays synchronous by contract.

    **Consecutive text and thinking deltas are coalesced**
    (`slife.libs.coalesce.DeltaCoalescer`, window `pacing.delta_coalesce`).
    `close()` ends the window when the run is over.
    """

    def __init__(
        self,
        item: Pending,
        *,
        publish: Callable[[RunEvent], None] | None = None,
    ) -> None:
        self._item = item
        self._publish = publish
        self._coalescer = coalesce_run_events(self._deliver)

    async def _deliver(self, event: RunEvent) -> None:
        if self._publish is not None:
            self._publish(event)
        if self._item.listening:
            self._item.outbox.put_nowait(event)

    async def on_event(self, event: RunEvent) -> None:
        await self._coalescer.on_event(event)

    def close(self) -> None:
        """Stop the coalescer's timer; the run this observer reported is over."""
        self._coalescer.close()


class _SilentProgress:
    """The progress sink of a run nobody is streaming.

    A subagent's background-call result is delivered by running a run of the
    subagent's own conversation (`deliver`): no window exists to hand it to, and
    nobody holds a progress token for a run they did not call, so every report
    is a no-op.  The object is only ever handed to `send_message`, where the
    tool's own `ctx` is a FastMCP `Context`; this one answers the one method
    the observer asks for.
    """

    async def report_progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        return None


def log_run(
    loop: Loop,
    outcome: Outcome,
    message_ids: Sequence[int],
    failure: BaseException | None,
    token: str = "",
) -> None:
    """One line per run: what it ran on, what it cost, and how it ended.

    It is written on every ending, and the ending is in `stop=`: a model's own
    reason, `cancelled` for a run that was interrupted, or `failed` with the
    exception's own words.  `last_message` is the id of the run's final saved
    message row, or `-` when the record did not land.

    **The whole bill, on one line.**  Prompt and completion are the two halves,
    and `cache_read`/`cache_creation` are their breakdown.  A cancelled run
    reports the calls that completed before the cut; zero means no call came
    back, not that the run was free.  **No prompt or answer text.**
    """
    if not outcome.started_at:
        return
    result = outcome.result
    if failure is not None:
        ending = (
            "cancelled" if isinstance(failure, asyncio.CancelledError) else "failed"
        )
    elif result is not None:
        ending = result.stop_reason or "stop"
    else:
        ending = "failed"
    usage = outcome.usage
    logger.info(
        "run_done agent=%s subagent=%s last_message=%s token=%s model=%s stop=%s "
        "iterations=%d prompt_tokens=%d completion_tokens=%d cache_read=%d "
        "cache_creation=%d messages=%d elapsed=%.1fs%s",
        loop.agent,
        loop.subagent or "-",
        message_ids[-1] if message_ids else "-",
        token or "-",
        outcome.model or loop.model or "-",
        ending,
        result.iterations if result is not None else 0,
        usage.prompt_tokens,
        usage.completion_tokens,
        usage.cache_read,
        usage.cache_creation,
        len(outcome.messages),
        outcome.elapsed,
        f" error={failure_text(failure)}" if failure is not None else "",
    )


@dataclass(frozen=True)
class StoredConversation:
    """What a window or a watcher opens with: the kept messages, and the plan.

    **Answered together because the two readers need one frame.**  The runs
    are the context store's and the plan is the conversation's own file
    (`slife.libs.agent.plan`); `transcript` and `watch`'s snapshot must agree
    about both, or a window and a watcher opened beside it would draw one
    conversation two ways.
    """

    messages: list[dict[str, Any]]
    plan: list[plan.PlanItem]


class Conversations:
    """The loops this server holds, and the names whose directory is going.

    **The two are one table because they are one rule**: a name being removed
    must not start a conversation, or its first run saves into the directory
    the removal is about to delete and recreates it without a record.  The
    claim is taken synchronously before a removal's first await, and it is
    refused here — on the path that creates a loop — so no tool has to
    remember it.
    """

    def __init__(self) -> None:
        self.loops: dict[ConversationKey, Loop] = {}
        self._removing: set[ConversationKey] = set()

    def get(self, key: ConversationKey) -> Loop | None:
        """The conversation under *key*, or None if nothing has used it."""
        return self.loops.get(key)

    def items(self) -> ItemsView[ConversationKey, Loop]:
        """Every held conversation, by key."""
        return self.loops.items()

    def pop(self, key: ConversationKey) -> Loop | None:
        """Drop a conversation from the table and answer what was there."""
        return self.loops.pop(key, None)

    def start(
        self,
        key: ConversationKey,
        *,
        subject: str,
        factory: Callable[[], Loop],
    ) -> Loop:
        """The conversation for *key*, created by *factory* if none is held.

        **A name being removed is not a conversation that can start.**  The
        check is on the synchronous path that creates the loop, and the
        removal's claim is taken synchronously before its first await, so the
        two cannot interleave into a run whose save recreates the directory
        the removal just deleted.
        """
        self.refuse_removal(key, subject=subject, remake=True)
        loop = self.loops.get(key)
        if loop is None:
            loop = factory()
            self.loops[key] = loop
        return loop

    def refuse_removal(
        self, key: ConversationKey, *, subject: str, remake: bool = False
    ) -> None:
        """Refuse *key* if its directory is being deleted.

        One reader for every path that must not touch a name mid-removal: a
        message starting a conversation, a reset clearing one, and a
        `subagent_create` making it again.  `remake` adds the way back — a
        removed subagent can be made again — which only a caller that is
        *creating* one has a use for.
        """
        if key not in self._removing:
            return
        if remake:
            raise ToolError(
                f"{subject} is being removed; wait for the removal to finish, "
                f"or make it again with {SUBAGENT_CREATE}."
            )
        raise ToolError(f"{subject} is being removed; wait for the removal to finish.")

    @contextmanager
    def removal(self, key: ConversationKey, *, subject: str) -> Iterator[None]:
        """Claim *key* for a removal, and release it whatever the outcome.

        **Synchronous, before the first await.**  A message that arrives while
        the network notification or the delete is in flight checks this claim
        on the loop-creating path, so it cannot start a run whose save
        recreates the directory.  One removal at a time per name: a second
        concurrent removal would walk a tree the first is deleting and report
        its vanished files as held open, and the first's `finally` would release
        the claim while the second still deletes.
        """
        if key in self._removing:
            raise ToolError(
                f"{subject} is already being removed; wait for that removal to finish."
            )
        self._removing.add(key)
        try:
            yield
        finally:
            self._removing.discard(key)


class AgentCore:
    """One agent server's conversations, and everything a run of one needs.

    The surface the sibling modules take is deliberately narrow: `loops` (the
    table, by key), `current()` (the config the call in front of us is served
    from) and `this_home()` (the first half of a key).  The rest of this class
    is the run machinery those three make possible.
    """

    def __init__(
        self,
        runtime: RunRuntime,
        *,
        window_client: Client | None = None,
        backend_name: str | None = None,
    ) -> None:
        #: **The middle of a run**, shared with the agent-task server: the model
        #: clients, the context and hub connections, the restore, the rebuild and
        #: the trim.  What is this server's own is the store (`loops`), the inbox,
        #: the record and the delivery policy.
        self.runtime = runtime
        #: The peer a background result is *handed* to rather than asked of — the
        #: window (`slife.libs.harness.handover`).  Injected only by a test: in
        #: production it is opened per hand-over, because that is once per finished
        #: call rather than once per run.
        self.window_client = window_client
        self.conversations = Conversations()
        #: The run in flight and every open `watch` call, keyed by conversation.
        #: **The mechanism is `slife.libs.agent.watchhub`'s**, shared with the
        #: agent-task server: the key is this server's `(home, agent, subagent)`
        #: triple, and the table itself holds at most one run per conversation,
        #: replaced at the next run's start.
        self.watching: WatchHub[ConversationKey] = WatchHub()
        #: Writes detached from a cancelled run.  Kept so they are not collected
        #: mid-flight, and drained on the way out.
        self.background: set[asyncio.Task[Any]] = set()
        self._plan_conversation = conversation_reader("plan to write", "the plan")
        self.recorder = Recorder(
            memory=runtime.memory,
            cabinet=runtime.cabinet,
            backend_name=backend_name,
        )

    @property
    def loops(self) -> dict[ConversationKey, Loop]:
        """Every conversation, by key — the surface the sibling modules read."""
        return self.conversations.loops

    def current(self) -> Config:
        """The config a *new* conversation is built from.

        **Live in production, frozen in tests.**  `main` passes `load_cached`,
        so a model config edit — or a hand edit of `slife.yaml` — is picked up
        when the next conversation starts, with no restart.  A server built with
        a config injected (every test in `test_server.py`) has no source and
        simply keeps it, which is what lets those tests run with no file on
        disk.

        **Only what a conversation *starts* from is read here**, which is
        deliberate: a conversation's model, its prompt and the backend it talks
        to are properties of the conversation, so an edit of the file does not
        reach one already running.  `model_switch` is the one edit that does,
        and it does not come through here — it moves the loops it is holding,
        because a reference is not a prompt and a conversation can be pointed at
        another model without being rebuilt.

        `for_the_call` is the rule itself, and the half of it that matters here
        is `source()`: `load_cached` answers per home, so a process serving two
        data directories reads the file of whichever one the call came from.
        The runtime owns the rule; this is the name the server's own code uses.
        """
        return self.runtime.current()

    def this_home(self) -> str:
        """The home the call in front of us is for: the first half of a loop key.

        **Read inside a call, which is the only place it is the caller's.**
        `ServeTheCallersHome` (`slife.libs.plugin.protocol`) has put the caller's
        directory around the whole message, so `conversation_key` answers with *their*
        home rather than this daemon's — and this process serves every home on the
        machine, so the difference decides whether an edit reaches a conversation
        somebody else is having.

        The empty identity beside it is deliberate: all that is wanted here is the
        home, and it is read from the one function that defines what a loop is
        filed under rather than from `paths.home` beside it — so a key and a
        filter can never disagree about where a conversation belongs.
        """
        return conversation_key("")[0]

    async def close(self) -> None:
        """Release what this server opened, and drain the writes it detached.

        The lifespan's teardown.  `runtime.close` is what lets its peers open
        again.  A run in flight and its resident loop are not cancelled here:
        over the in-memory transport the lifespan is tied to the client
        connection that opened it, while the conversation belongs to the server
        and may be serving another caller.  Process exit is what ends it.
        """
        if self.background:
            await asyncio.wait(list(self.background), timeout=_T.timeouts.grace.drain)
        await self.runtime.close()

        # `conversations` is deliberately **not** cleared here.  It is state the
        # process owns, and this hook is not the process's lifetime: over the
        # in-memory transport FastMCP opens and closes the lifespan with a
        # client connection, so clearing here would empty the registry every
        # time a caller disconnected — which is precisely what a loop is
        # supposed to survive.  The dictionary goes away with the process,
        # which is the only lifetime it has.

    async def attach_sources(
        self, conversation_id: ConversationId, wanted: list[str]
    ) -> tuple[list[tuple[str, str]], list[str]]:
        """Resolve what a model named into `(source, url)` pairs, keys included.

        **A `[Image:…]` reference names a cabinet key, and a key is not a path.**
        A source the attachment encoder refuses as a file is asked of the
        cabinet (`image_source`), which answers a `data:` URL for stored bytes
        or the original URL for a remote image.  If the cabinet does not know it
        either, the encoder's own sentence is the refusal — a path that is not
        there still says "no such file" rather than "no such image".  One bad
        source costs only itself; the rest of the batch attaches.

        This is the one place the two routes meet: a person's natural-language
        path goes through the encoder, and a marker's key goes through the
        cabinet, and both end as the same `image_url` part.  The policy is the
        library's (`slife.libs.agent.attachments.resolve_sources`); what is this
        server's is the connection it asks through.
        """

        async def lookup(
            keys: list[tuple[str, str]],
        ) -> tuple[list[tuple[str, str]], list[str]]:
            try:
                client = await self.runtime.cabinet()
            except Exception as exc:  # noqa: BLE001 - an unreachable cabinet is each key's refusal
                return [], [
                    attachments.cabinet_unreachable(refusal, exc)
                    for _key, refusal in keys
                ]

            async def fetch(key: str) -> str | None:
                answer = await client.call_tool(
                    "image_source",
                    {"key": key},
                    meta=conversation_meta(*conversation_id),
                    timeout=_T.timeouts.work.hub,
                )
                payload = tool_payload(answer)
                if "url" not in payload:
                    raise unreadable("the cabinet", "return an image source", payload)
                url = payload.get("url")
                return url if isinstance(url, str) and url else None

            return await attachments.from_keys(keys, fetch)

        # A model's path is relative to its data directory — the working
        # directory its own tools run in — so a path a tool printed is one
        # `attach_image` can open.
        return await attachments.resolve_sources(wanted, base=home(), lookup=lookup)

    async def run_tools(self, conversation_id: ConversationId) -> ToolListing:
        """What the model may call, and how big the catalogue is, asked of the hub.

        Asked **before every model call**, not once per run: the run's tool
        list goes out with each request to the model, so each request asks
        afresh.  One loopback round trip on a path that already exists, and what
        it buys is a list that is live — a tool server that finished starting,
        or grew a tool, is in the next *call*'s list, and nothing here had to
        notice that it happened.

        The answer can be at most one call old, and nothing has to be kept in
        step to make that true: no `tools/list_changed` subscription, no shared
        catalog and no reconcile pass.

        It is also asked once when the loop is built, before the user's message
        is appended: a hub that is not there is a system that has come apart, and
        the moment to find that out is before the conversation has been touched.

        **The tools come back bound to `conversation_id`**, so a tool that reads the db
        reads *this* conversation's.  That is the one thing this process knows
        and the model does not, and it is why the binding happens here rather
        than in an argument — see `slife.clients.toolclient`.

        The answer carries the catalogue's size as well as the list, because the
        start-up ask is the one that refreshes the declarations and therefore the
        only moment the two numbers are both current.  A run's ask reads what
        that build produced and starts a background refresh; it must not wait for
        one, because a declarations refresh can outlast `work.hub` while external
        sources are connecting.  See `registry`, which is where the size is
        reported to a display.
        """
        return await remote_catalogue(
            await self.runtime.hub(), conversation_id, wait=False
        )

    async def registry(
        self, conversation_id: ConversationId, observer: RunObserver | None = None
    ) -> ToolRegistry:
        """What the model may call: the hub's list, bound to this conversation.

        **One source.**  Every model tool — `check_async` and `cancel_async`
        included — is a catalogue row the hub advertises.  The two background
        tools are *served* here because the task table is this process's memory
        (`slife.libs.harness.async_tasks`), but the hub catalogues them and
        `tool_schema.tool_load.autoload` keeps them loaded like any other model tool; there
        is no second list beside `found.tools`.

        **`observer` is where the catalogue's size goes**, and it is optional
        because this is also called to build a loop before a run exists
        (`loop_for`) — there is no display to tell yet, and the window already
        has a count from the start-up ask (`slife._open_catalogue`).  When the
        loop re-reads the list before a model call it passes its own observer,
        so the bar follows the hub rather than a snapshot from boot.

        **The count is the request's list, and the hub is its only source.**
        `loaded` is the hub's loaded set and `total` the catalogue it was chosen
        from: a clean pair (events.py says why).
        """

        async def catalogue_has(name: str) -> CatalogueAnswer:
            """What the catalogue says about a name outside this request's list.

            The registry's error path asks, so a name the budget unloaded is
            told to load, a name the machine does not have is told to search,
            and a name the catalogue is still being written for is told to retry
            — the three sentences `ToolRegistry._unknown` keeps apart.
            """
            return (
                await tool_lookup(await self.runtime.hub(), name, conversation_id)
            ).answer

        async def catalogue_acquire(name: str) -> Tool | None:
            """The same name, made runnable when the catalogue holds it.

            `acquire_tool` loads it — the tool is in the next request's list —
            and the call runs in this run, where the tool's own server is the
            judge of its arguments.  `None` hands the name back to the three
            sentences, which is where a name the hub will not load, or a row it
            cannot serve, belongs.
            """
            return await acquire_tool(await self.runtime.hub(), name, conversation_id)

        found = await self.run_tools(conversation_id)
        if observer is not None:
            await emit(
                observer,
                ToolsCounted(total=found.total, loaded=len(found.tools)),
            )
        # **The meta-parameter set is the conversation's profile.**  A classic
        # profile advertises the boolean `_approve`; an `org` profile
        # advertises the union that names a post and a class.  Read from the
        # conversation's own mode, not the live config: the registry is rebuilt
        # per run, and a profile edit must not change the terms of a
        # conversation whose prompt was rendered under the profile it started
        # with.
        key = conversation_key(conversation_id[0], conversation_id[1])
        conversation = self.conversations.get(key)
        meta = (
            META_PROPERTIES_ORG
            if conversation is not None and conversation.org_mode == "org"
            else META_PROPERTIES
        )
        return ToolRegistry(
            found.tools,
            exists=catalogue_has,
            acquire=catalogue_acquire,
            meta_properties=meta,
        )

    async def loop_for(
        self,
        loop: Loop,
        conversation_id: ConversationId,
        approve: Callable[[ToolCall, ApprovalRequest], Awaitable[ApprovalVerdict]]
        | None = None,
        deliver: Deliver | None = None,
        compressor: Compressor | None = None,
        observer: RunObserver | None = None,
        surface: Callable[[ToolCall, dict[str, Any]], Awaitable[tuple[str, bool]]]
        | None = None,
    ) -> AgentLoop:
        """The agent loop for a conversation, bound to that conversation.

        **The middle is the run runtime's** (`slife.libs.agent.runtime`): the
        model backend, its per-server connection cache, and the key that names
        this conversation on every call.  What is this server's is the two
        registry builds — the first without the observer, because there is no
        display to tell yet, and the refresh with it, so the catalogue's size
        follows the hub rather than a snapshot from boot (`registry`).
        """

        async def attach_media(
            call: ToolCall, media: Sequence[dict[str, Any]], messages: list[Message]
        ) -> str:
            """Make a tool result's non-text blocks attachments on this run.

            The loop knows a result carried media; only this process knows which
            model the run started on and which message list is the live
            conversation, so the gate and the injection both live here.
            """
            return attachments.attach_media(
                messages,
                media,
                accepted={
                    "image": loop.run_accepts_images,
                    "audio": loop.run_accepts_audio,
                    "document": loop.run_accepts_documents,
                },
                model=loop.run_model,
                opening=kind_runtime(loop.policy).opening(loop.live_state),
            )

        # **The snapshot, not the live fields.**  `model_switch` may have run
        # while this run awaited something before reaching here; the run
        # keeps the backend it started on, and only the next run reads the
        # loop's current reference.
        runtime = kind_runtime(loop.policy)

        def present(messages: list[Message]) -> list[Message]:
            """The model's projection: the live view with saved rows adapted.

            The live list keeps the stored rows exactly as `messages.db` holds
            them; the selected `input` policy puts the saved (id-carrying)
            rows into its own shape here — at the one boundary every model
            call crosses — so a conversation written under the other strategy
            restores and continues under this one.
            """
            return adapt_saved(
                loop.input_policy, runtime.present(messages, loop.live_state)
            )

        return await self.runtime.make_loop(
            conversation_id,
            ModelRef(
                loop.run.reference,
                loop.run.provider,
                loop.run.api,
                loop.run.model_id,
            ),
            partial(self.registry, conversation_id),
            refresh=partial(self.registry, conversation_id, observer),
            approve=approve,
            surface=surface,
            deliver=deliver,
            # Built here rather than handed in, because the conversation's key
            # is what names the cabinet the dump goes into.  None when the
            # caller did not ask for one, and a result then goes in as it came —
            # see `AgentLoop._fit`.
            compress=None if compressor is None else compressor(conversation_id),
            media=attach_media,
            # **The projection and the state are both this loop's.**  A run's
            # compaction hides messages from the kind's live state; the list the
            # loop advances, the record and the store never see that view.  The
            # selected kind's runtime renders the view.
            present=present,
            live_id=lambda messages, index: runtime.live_id(
                messages, index, loop.live_state
            ),
            input_policy=loop.input_policy,
        )

    def reap(self) -> None:
        """Drop conversations nothing has asked anything of for a while.

        In-process state only.  Nothing a caller can observe depends on this — a
        key is recreated on the next message that uses it and restores what it
        had — which is the whole reason the sweep is allowed to be this casual.

        A conversation with a run in flight is never idle, whatever its
        timestamp says: its own run refreshes `last_used` when it finishes.
        """
        cutoff = time.monotonic() - _T.timeouts.pacing.loop_idle
        # The key is a `conversation_key` triple, so it is *not* unpacked: the words
        # that name a conversation come from the loop (`agent`, `subagent`),
        # which is also what keeps the home out of a log line.
        for key, loop in list(self.conversations.items()):
            if loop.active is not None or loop.inbox:
                continue
            if loop.last_used < cutoff:
                logger.info(
                    "reaping idle conversation %s",
                    describe((loop.agent, loop.subagent)),
                )
                self.conversations.pop(key)
                resident = loop.resident
                if resident is not None and not resident.done():
                    resident.cancel()
                self.watching.drop(key)

    def conversation(self, agent: str, subagent: str, model: str) -> Loop:
        """The conversation for this key, created on demand.

        Created on demand rather than opened by a separate call, because a key
        that cannot go stale is worth more than the round trip it costs: there is
        no handle to carry, no lifetime to observe, and no "not found" for a
        caller to handle.  The idle sweep may have dropped the state; the caller
        cannot tell, and does not have to.

        **A pair is not answered here.**  Whether to restore is a fact about the
        *loop*, not about *this call*: two callers arriving on one brand-new key
        are one starter and one not, and a per-call flag would leave the second
        running a run on the empty list the restore was about to replace.
        `Loop.restored` is the claim, and it is made under the lock.
        """
        client = conversation_key(agent, subagent)
        loop = self.conversations.start(
            client,
            subject=describe((agent, subagent)),
            factory=lambda: self._start(agent, subagent, model),
        )
        loop.last_used = time.monotonic()
        return loop

    def _start(self, agent: str, subagent: str, model: str) -> Loop:
        """Build one new conversation's loop, from the config as it is now."""
        # **The record is the membership, and a message does not make one.**
        # A subagent is created with `subagent_create` (§4.5), which writes
        # `subagent.yaml`; a name with no record is a subagent that was
        # never made or one that was removed.  Starting its conversation
        # here would create `subagents/<name>/` — and the run's save would
        # create `messages.db` inside it — with no record, which is the state
        # `subagent_create` refuses as "already a directory that is not a
        # subagent" and `subagent_remove` refuses as not one of yours: the
        # name is blocked for both until somebody cleans the filesystem by
        # hand.  The read path holds to the same rule
        # (`slife.libs.store.db.read_store_for`); this is the write half.
        if subagent and not subagent_file(agent, subagent).is_file():
            raise ToolError(
                f"there is no subagent {subagent!r} of {agent}'s: it was "
                f"never made, or it was removed. Make it with {SUBAGENT_CREATE} "
                f"before messaging it."
            )
        live = self.current()
        # What this subagent's own file says it is — its model and its role
        # — read *here*, when its conversation starts, which is what makes a
        # `model_switch` in between reach it the way it reaches the maker's
        # own next run.  An agent's own conversation has no such file and is
        # the defaults.  **Strictly**: a record this build cannot read must fail
        # the run rather than silently run the subagent on the maker's model
        # and the plain role.
        spec = subagent_spec(agent, subagent, strict=True)
        name, provider, settings = live.resolve(model or spec.model)
        # **The role is the claim's, and the prompt is rendered from it now.**
        # A subagent is never a post, so its pair is empty.
        post_name, post_profile = ("", "") if subagent else post_of(agent)
        # **The prompt's staffing sentence is a snapshot**, and its stamp is
        # how the next run knows a peer has taken or left a post.  The
        # namespace is kept on the loop so an unchanged run re-reads no
        # config: only the snapshot's stat is taken.
        staffing_mesh = (
            organization_domain(live, post_profile)
            if not subagent and post_profile
            else None
        )
        roster_stamp = (
            organization_doc.roster_stamp(*staffing_mesh, post_profile)
            if staffing_mesh is not None
            else None
        )
        messages = opening_messages(agent, subagent, live, spec)
        loop = Loop(
            agent=agent,
            subagent=subagent,
            model=f"{name}/{settings.model}",
            provider=name,
            api=provider.api,
            model_id=settings.model,
            accepts_images=settings.accepts_images,
            accepts_documents=settings.accepts_documents,
            accepts_audio=settings.accepts_audio,
            prompt_window=settings.prompt_window,
            # A direct read before the first run sees the model this
            # conversation was built on; `_drive_run` refreshes the whole
            # snapshot at every run start.
            run=RunModel(
                reference=f"{name}/{settings.model}",
                provider=name,
                api=provider.api,
                model_id=settings.model,
                prompt_window=settings.prompt_window,
                accepts_images=settings.accepts_images,
                accepts_documents=settings.accepts_documents,
                accepts_audio=settings.accepts_audio,
            ),
            # The compaction threshold belongs to the live_context surface, not
            # to a policy definition; it is a term of the conversation in the
            # same sense as the model: an edit reaches the next conversation,
            # not a run already running under the old number.
            policy=live.messages_policy,
            compact_at=live.messages_compact_at,
            # The input-folding strategy this conversation was opened under:
            # the opening head was rendered with it, and every run of this
            # conversation writes its inputs and answers the same way.
            input_policy=live.input_policy,
            # The selected kind's live state: the saved selection and the
            # run-scoped working fields (`Loop.live_state`), owned by the kind
            # whose runtime encodes and decodes it.
            live_state=kind_runtime(live.messages_policy).fresh_state(),
            # **A run is an organization run when it took a post.**  The claim
            # records the role (`--post coder.dev`), so this is the same moment
            # the prompt's charter is read and the same fact: the tool schema and
            # the approval route must not change under a conversation whose
            # prompt was rendered classic, and a subagent is never a post.
            post=post_name,
            post_profile=post_profile,
            roster_stamp=roster_stamp,
            staffing_mesh=staffing_mesh,
            org_mode="classic" if subagent else ("org" if post_name else "classic"),
            messages=messages,
            last_used=time.monotonic(),
        )
        logger.debug(
            "started %s on %s",
            describe((agent, subagent)),
            model or spec.model or "the default model",
        )
        return loop

    def detach(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Run a write that must outlive the cancellation that prompted it.

        Measured against the real Streamable HTTP transport: from a cancelled
        handler a plain `await` is cancelled again at its next checkpoint, so a
        record written that way is simply lost.  A task created here is outside
        the cancelled scope and does land.  We cannot wait for it, so its
        failures are logged rather than dropped on the floor.

        **Handed back rather than dropped**, so a caller that *can* wait for it
        later has something to wait on.
        """
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self.background.add(task)

        def done(finished: asyncio.Task[Any]) -> None:
            self.background.discard(finished)
            if not finished.cancelled() and (exc := finished.exception()):
                logger.warning(
                    "recording a cancelled run failed: %s", exc, exc_info=exc
                )

        task.add_done_callback(done)
        return task

    async def forget_context(self, agent: str, subagent: str) -> None:
        """Clear a conversation's stored live context.

        **A store that is gone fails the reset**, which is this system's rule
        and not an exception made for tidiness: a reset that quietly did not
        happen is a conversation that comes back on the next message, which is
        the one outcome the caller was trying to prevent.  The answer's shape is
        read strictly for the same reason — a context plugin from another build
        is unreadable, not a clear.
        """
        payload = tool_payload(
            await (await self.runtime.memory()).call_tool(
                "forget", {"agent": agent, "subagent": subagent}
            )
        )
        if not isinstance(payload.get("forgotten"), bool):
            raise unreadable("the context store", "answer the forget", payload)

    async def reset(self, agent: str, subagent: str = "") -> dict[str, Any]:
        """Clear a conversation's context, and retire its loop.

        **The way out of a conversation that outgrew its context window**: a
        provider answers 400 and every later run would resend the same
        overflowing list.  What is cleared is the context, not the log — the
        runs stay in the store and `message_list` still finds them; the
        conversation simply stops being made of them.

        **The stored live state goes with the loop.**  A key that has just been
        dropped is a key whose next message *restores*, so dropping the
        in-memory loop alone would bring the conversation back on the next
        prompt.  The context plugin's `forget` replaces the stored state with the
        selected kind's fresh state, and `plan.yaml` is removed with it: a plan
        is conversation state, not part of the log a reset keeps.

        **An idle loop is retired under the lock, after its interrupted run
        finishes recording.**  A cancelled run's detached write can still be
        on its way to the store; clearing the stored context before it lands
        lets the save append the run back and resurrect the conversation the
        reset was meant to end.  The loop is marked removed before it leaves
        the table, so a message that queued behind the lock does not run on it.

        Idempotent: a caller that had nothing to forget is already in the state
        it asked for, and the stored context is cleared either way.  A name with
        no subagent record is not a conversation; a name being removed is
        refused by the loops table's claim.

        Args:
            agent: Whose conversation.
            subagent: Which of that agent's conversations; empty for its own.

        Returns:
            `reset`: whether there was a live conversation there to retire.
        """
        if subagent and not subagent_file(agent, subagent).is_file():
            return {"reset": False}
        key = conversation_key(agent, subagent)
        self.conversations.refuse_removal(key, subject=describe((agent, subagent)))
        loop = self.conversations.get(key)
        if loop is None:
            await self.forget_context(agent, subagent)
            plan.write(agent, subagent, [])
            self.watching.drop(key)
            logger.debug("reset: %s was not running", describe((agent, subagent)))
            return {"reset": False}
        if not await loop.wait_idle(timeout=_T.timeouts.grace.run):
            raise ToolError(
                f"{describe((agent, subagent))} is still running; wait for it, "
                f"then reset the conversation."
            )
        if self.conversations.get(key) is not loop:
            raise ToolError(
                f"{describe((agent, subagent))} changed while it was being "
                f"reset; try again."
            )
        await self.forget_context(agent, subagent)
        plan.write(agent, subagent, [])
        loop.removed = True
        self.conversations.pop(key)
        self._refuse_inbox(
            loop,
            f"{describe((agent, subagent))} was reset; this message was not delivered.",
        )
        resident = loop.resident
        if resident is not None and not resident.done():
            resident.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await resident
        self.watching.drop(key)
        logger.debug("reset: %s forgotten", describe((agent, subagent)))
        return {"reset": True}

    async def restore_into(self, loop: Loop) -> None:
        """Put a conversation back on the context it had when it last stopped.

        Called when a loop is *built* — a process that restarted, a conversation
        the idle sweep let go — and the stored list is what the conversation had
        when it stopped.

        **The store's answer is the run runtime's** (`restore`), and adopting
        it is this server's step: a `Loop` is this server's conversation, and a
        context half the runtime's and half the loop's would not be either's.
        """
        restored = await self.runtime.restore(
            (loop.agent, loop.subagent), loop.messages, policy=loop.policy
        )
        loop.messages = restored.messages
        loop.live_state = restored.state
        # **The status bar's figure, taken from the run it restored.**  A window
        # that has only restored has run no run of its own, so `context_tokens`
        # would otherwise be 0 while the bar (which reads the same column,
        # `tui.app.context_of`) shows the last stored run's size.  A size nobody
        # measured reads 0, the bar's own rule.
        loop.context_tokens = restored.context_tokens
        messages = kind_runtime(loop.policy).state_messages(loop.live_state)
        if messages:
            logger.info(
                "restored %d message(s) for %s",
                len(messages),
                describe((loop.agent, loop.subagent)),
            )

    def take_waiting(
        self, conversation_id: ConversationId, run: str = ""
    ) -> str | None:
        """The first message waiting for one conversation, taken for delivery.

        **The delivery itself, and the reason `_check_new_input` is a real tool
        rather than a stub beside a fabricated pair.**  What the harness writes
        into the conversation is this call's answer — so the tool does the work,
        and the pair cannot say something the tool would not say.

        **The model can reach this too, and that is not the design's intent —
        only its constraint.**  The tool has to be declared (a pair names it),
        being declared puts it in the model's list, and a call from there cannot
        be refused: a provider hands us the call and the only answer available is
        this one.  So the same function serves both, and what makes that
        acceptable is that the model calling it is the boundary's own move made
        early rather than something new — the message would have arrived at the
        next iteration regardless.  A tool that could not say that could not be a
        harness tool at all (`slife.libs.agent.tools`).

        **`run` is what keeps the two callers' runs apart.**  An agent task
        addresses this conversation's id too — it stands in for the same agent
        or subagent — so a call that names a run other than the one running
        here is answered "nothing waiting" and the queue is left for the run it
        belongs to (SDD §9.3).  A call that names no run is the direct read
        (`run_of` says why that is the caller's to omit).

        **The entry is claimed before it is returned**, into `loop.injected`, so
        that the run this arrives in is the run that answers for it: the
        caller parked on the lock reads its own entry's `result` and stops
        waiting — or, when the run ends without one, reads `delivered` and is
        still answered as a cut-in rather than running the prompt again.  Taken
        in arrival order — the queue's first is the message that has waited
        longest.

        **`delivered` is not set here**, because being taken is not yet being in
        the conversation: the loop writes the pair after its own `_fit`, and an
        interruption or a failed fit in that window leaves this message in no
        record at all.  It is `folded_message` that marks the entry, at the
        point the pair is about to be appended with nothing awaited in between
        — so a take whose pair never lands still owes itself a run.

        Returns `None` for nothing to deliver: no such conversation, an empty
        queue, or a cut-in that carries images.  That last one is the single
        refusal — a tool result carries text, so delivering a cut-in's images
        through it would drop what somebody attached; the message keeps its
        place and its own run instead.  The run's own input is not refused: it
        is delivered by the harness with its images attached after the pair.
        An empty string is a delivered message whose words are empty (an
        image-only submission), distinct from nothing having been taken.
        """
        loop = self.conversations.get(conversation_key(*conversation_id))
        if loop is None or not loop.inbox:
            return None
        if run and run != loop.run_token:
            # Another run on the same id — an agent task of this conversation is
            # the live case — is not this loop's.
            return None
        waiting = loop.inbox[0]
        if waiting.images and waiting is not loop.active:
            return None
        loop.inbox.popleft()
        loop.injected.append(waiting)
        return waiting.prompt

    def _ensure_resident(self, loop: Loop) -> None:
        """Start the conversation's resident loop task if it is not running."""
        if loop.resident is None or loop.resident.done():
            loop.resident = asyncio.create_task(self._converse(loop))

    def _refuse_inbox(self, loop: Loop, message: str) -> None:
        """Answer every queued submission on a removed/reset loop with an error."""
        while loop.inbox:
            pending = loop.inbox.popleft()
            pending.cancelled = True
            if pending.listening:
                pending.outbox.put_nowait(ErrorReply(message))

    def _cancel_submission(self, loop: Loop, item: Pending) -> None:
        """A caller went away: drop its queued message or interrupt its run."""
        if item in loop.inbox:
            loop.inbox.remove(item)
            return
        if loop.active is item:
            item.cancelled = True
            task = loop.run_task
            if task is not None and not task.done():
                task.cancel()

    async def _converse(self, loop: Loop) -> None:
        """The conversation's resident loop: one run per waiting submission."""
        try:
            while not loop.removed:
                await loop.ready.wait()
                loop.ready.clear()
                while loop.inbox and not loop.removed:
                    head = loop.inbox[0]
                    if head.cancelled or not head.listening:
                        loop.inbox.popleft()
                        continue
                    await self._drive_run(loop, head)
        except asyncio.CancelledError:
            raise
        finally:
            if loop.resident is asyncio.current_task():
                loop.resident = None

    async def _drive_run(self, loop: Loop, item: Pending) -> None:
        """One run of the resident loop: input, model, answer, record, replies."""
        loop.active = item
        loop.idle.clear()
        loop.injected.clear()
        token, handle = logcontext.begin_run()
        loop.run_token = token
        started_mono = time.monotonic()
        key = conversation_key(loop.agent, loop.subagent)
        outcome = Outcome()
        agent_loop: AgentLoop | None = None
        observer: RunObserverImpl | None = None
        tap: Tap | None = None
        failure: BaseException | None = None
        message_ids: list[int] = []
        opening = len(loop.messages)
        lead = ""
        try:
            try:
                if not loop.restored:
                    await self.restore_into(loop)
                    loop.restored = True
                opening = len(loop.messages)
                rt = kind_runtime(loop.policy)
                rt.set_opening(loop.live_state, opening)
                loop.run = RunModel(
                    reference=loop.model,
                    provider=loop.provider,
                    api=loop.api,
                    model_id=loop.model_id,
                    prompt_window=loop.prompt_window,
                    accepts_images=loop.accepts_images,
                    accepts_documents=loop.accepts_documents,
                    accepts_audio=loop.accepts_audio,
                )
                rt.new_run(loop.live_state)
                outcome.started_at = now()
                outcome.model = loop.run.reference
                pairs, refusals = await off_loop(
                    attachments.resolve, item.images, base=home()
                )
                if pairs and not loop.run_accepts_images:
                    refusals.extend(
                        f"{source}: {loop.run_model} cannot read images"
                        for source, _url in pairs
                    )
                    pairs = []
                outcome.refused = refusals
                for refusal in refusals:
                    logger.warning("attachment not attached: %s", refusal)
                item.media = tuple(
                    attachments.media_parts([url for _source, url in pairs])
                )
                lead = run_prompt_lead(plan.read(loop.agent, loop.subagent))
                if not loop.subagent:
                    post_name, post_profile = post_of(loop.agent)
                    changed = (post_name, post_profile) != (
                        loop.post,
                        loop.post_profile,
                    )
                    stamp = loop.roster_stamp
                    if not changed and loop.staffing_mesh is not None:
                        stamp = organization_doc.roster_stamp(
                            *loop.staffing_mesh, loop.post_profile
                        )
                    if changed or stamp != loop.roster_stamp:
                        live = self.current()
                        loop.post, loop.post_profile = post_name, post_profile
                        loop.staffing_mesh = (
                            organization_domain(live, post_profile)
                            if post_profile
                            else None
                        )
                        loop.roster_stamp = (
                            organization_doc.roster_stamp(
                                *loop.staffing_mesh, post_profile
                            )
                            if loop.staffing_mesh is not None
                            else None
                        )
                        loop.org_mode = "org" if post_name else "classic"
                        refreshed = opening_messages(
                            loop.agent, "", live, SubagentSpec()
                        )
                        if refreshed:
                            if loop.messages and loop.messages[0].role == "system":
                                loop.messages[0] = refreshed[0]
                            else:
                                loop.messages.insert(0, refreshed[0])
                                _rt = kind_runtime(loop.policy)
                                _rt.set_opening(
                                    loop.live_state,
                                    _rt.opening(loop.live_state) + 1,
                                )
                tap = self.watching.start_tap(
                    key, RunStarted(item.prompt, item.channel)
                )
                observer = RunObserverImpl(
                    item, publish=partial(self.watching.publish, key)
                )

                async def ask_local(call: ToolCall) -> ApprovalVerdict:
                    """Hand one `_approve` request to the window, and wait."""
                    future: asyncio.Future[bool] = (
                        asyncio.get_running_loop().create_future()
                    )
                    request_id = uuid.uuid4().hex
                    loop.approvals[request_id] = future
                    try:
                        if not await emit(
                            observer,
                            ToolApprovalRequested(
                                call.id, call.name, call.arguments, request_id
                            ),
                        ):
                            return ApprovalVerdict(False)
                        approved = await asyncio.wait_for(
                            future, timeout=_T.timeouts.deliver.approval
                        )
                        return ApprovalVerdict(bool(approved))
                    except TimeoutError:
                        return ApprovalVerdict(False)
                    finally:
                        loop.approvals.pop(request_id, None)

                async def ask(
                    call: ToolCall, request: ApprovalRequest
                ) -> ApprovalVerdict:
                    """Answer one `_approve` request: the local window, or a post."""
                    org = not loop.subagent and loop.org_mode == "org"
                    if not org:
                        if not request.local:
                            return ApprovalVerdict(
                                False,
                                "Error: this conversation's profile has no posts; "
                                "`_approve` takes true.",
                            )
                        if not item.watched:
                            return ApprovalVerdict(True)
                        return await ask_local(call)
                    if request.local:
                        if staffing_of(loop.agent) != STAFFING_ATTENDED:
                            return ApprovalVerdict(
                                False,
                                f"Error: {loop.agent!r} is unattended, so there is no "
                                f'one to ask; delegate with `_approve: "<post>"`.',
                            )
                        if not item.watched:
                            return ApprovalVerdict(True)
                        return await ask_local(call)
                    own_post, _ = post_of(loop.agent)
                    if own_post and request.post == own_post:
                        return ApprovalVerdict(
                            False,
                            "Error: a post cannot approve its own call; name "
                            "another post.",
                        )
                    if observer is not None:
                        await emit(
                            observer,
                            ApprovalDelegated(
                                call.id,
                                call.name,
                                request.post,
                                request.action_class,
                                dict(call.arguments),
                            ),
                        )
                    return await request_approval(
                        self.runtime,
                        (loop.agent, loop.subagent),
                        call,
                        request,
                        home=self.this_home(),
                    )

                async def ask_surface(
                    call: ToolCall, surface: dict[str, Any]
                ) -> tuple[str, bool]:
                    """Show one blocking surface on the run's stream, and wait."""
                    future: asyncio.Future[dict[str, Any] | None] = (
                        asyncio.get_running_loop().create_future()
                    )
                    request_id = uuid.uuid4().hex
                    loop.surfaces[request_id] = future
                    try:
                        if not await emit(
                            observer,
                            SurfaceRequested(call.id, call.name, surface, request_id),
                        ):
                            return (
                                "Error: the surface could not be shown; no window "
                                "received it.",
                                False,
                            )
                        action = await asyncio.wait_for(
                            future, timeout=_T.timeouts.deliver.surface
                        )
                    except TimeoutError:
                        return (
                            f"Error: the surface was not answered in "
                            f"{_T.timeouts.deliver.surface:.0f} seconds.",
                            False,
                        )
                    finally:
                        loop.surfaces.pop(request_id, None)
                    if action is None:
                        return "The user cancelled the surface.", True
                    return (
                        json.dumps(
                            {"action": action},
                            ensure_ascii=True,
                            separators=(",", ":"),
                        ),
                        True,
                    )

                async def deliver(text: str, channel: str) -> bool:
                    """Hand a finished background call's result back to this conversation."""
                    try:
                        if loop.subagent:
                            await self.send_message(
                                loop.agent,
                                text,
                                cast(Context, _SilentProgress()),
                                subagent=loop.subagent,
                                channel=channel,
                            )
                            return True
                        await hand_over(
                            self.current(),
                            loop.agent,
                            text,
                            channel,
                            what=(
                                f"the result of a background call in "
                                f"{describe((loop.agent, loop.subagent))}"
                            ),
                            window_client=self.window_client,
                        )
                    except DeliveryFailed as exc:
                        logger.warning(
                            "a background call's result was not delivered to %s: %s",
                            describe((loop.agent, loop.subagent)),
                            exc,
                        )
                        return False
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "a background call's result was not delivered to %s: %s",
                            describe((loop.agent, loop.subagent)),
                            exc,
                        )
                        return False
                    return True

                agent_loop = await self.loop_for(
                    loop,
                    (loop.agent, loop.subagent),
                    ask,
                    deliver,
                    self.runtime.compress_for,
                    observer,
                    surface=ask_surface if item.watched else None,
                )
                loop.live = agent_loop

                #: Submissions already offered to `_check_new_input` this run:
                #: a take that delivered nothing (a broken tool, a refusal) is
                #: not offered again, so the auto drain always terminates.
                offered: set[int] = set()
                #: How many submissions the last boundary decision accounted for.
                delivered_seen = 0

                async def auto_invoke() -> AutoCall | AutoInput | None:
                    """The next harness action at this iteration boundary, or None.

                    The order is the run's: a deliverable waiting message goes
                    first as `_check_new_input`; after every delivery (and at
                    the run's first boundary) the selected policy's selection
                    runs; then the compaction when due.  The loop drains this
                    until it answers None, so the input pair is written before
                    the decision reads the list.
                    """
                    nonlocal delivered_seen
                    if agent_loop is None:
                        return None
                    if len(loop.injected) > delivered_seen:
                        delivered = loop.injected[delivered_seen:]
                        delivered_seen = len(loop.injected)
                        for entry in delivered:
                            rt.input_delivered(
                                loop.live_state,
                                channel=entry.channel,
                                text=entry.prompt,
                            )
                        # **The selection follows each delivery the policy
                        # treats as new input**, before another waiting message
                        # is taken: the decision reads the document with the
                        # delivered input, not a batch of later inputs that
                        # happened to be queued behind it.
                        if call := await rt.boundary_call(
                            self._context_ctx(loop, agent_loop)
                        ):
                            return call
                    input_tool = loop.input_policy.input_tool()
                    if loop.inbox:
                        head = loop.inbox[0]
                        deliverable = (
                            (head is item or not head.images)
                            and head.listening
                            and not head.cancelled
                            and id(head) not in offered
                        )
                        if deliverable and input_tool is None:
                            # **The unfolded input**: the input policy writes it
                            # as a message of its own, so the harness takes the
                            # waiting submission here rather than through a tool.
                            offered.add(id(head))
                            taken = self.take_waiting(
                                (loop.agent, loop.subagent), loop.run_token
                            )
                            if taken is not None:
                                entry = loop.injected[-1]
                                owner = entry is item
                                return AutoInput(
                                    text=taken,
                                    channel=entry.channel,
                                    receipt=entry.receipt,
                                    lead=lead if owner else "",
                                    announce=not owner,
                                    attach=item.media if owner else (),
                                )
                        elif (
                            deliverable
                            and input_tool is not None
                            and agent_loop.declares(input_tool)
                        ):
                            offered.add(id(head))
                            owner = head is item
                            return AutoCall(
                                input_tool,
                                channel=head.channel,
                                receipt=head.receipt,
                                lead=lead if owner else "",
                                announce=not owner,
                                attach=item.media if owner else (),
                            )
                    if call := await rt.boundary_call(
                        self._context_ctx(loop, agent_loop)
                    ):
                        return call
                    return await rt.trim_call(self._context_ctx(loop, agent_loop))

                def injected_count() -> int:
                    return len(loop.injected)

                def folded_message() -> tuple[str, str] | None:
                    if not loop.injected:
                        return None
                    folded = loop.injected[-1]
                    return folded.channel, folded.receipt

                def folded_commit(written: int) -> None:
                    for folded in loop.injected[:written]:
                        folded.delivered = True

                run_task = asyncio.create_task(
                    agent_loop.run(
                        loop.messages,
                        observer,
                        auto=auto_invoke,
                        folded=folded_message,
                        folded_commit=folded_commit,
                        injected=injected_count,
                    )
                )
                loop.run_task = run_task
                try:
                    outcome.result = await run_task
                except asyncio.CancelledError:
                    failure = asyncio.CancelledError()
                except Exception as exc:  # noqa: BLE001 — the run's failure is its ending
                    failure = exc
            except asyncio.CancelledError:
                failure = asyncio.CancelledError()
            except Exception as exc:  # noqa: BLE001 — a run that died before the loop
                failure = exc

            # ── the ending: repair, settle, record ──────────────────────
            # **The run's opening may have moved.**  A durable rebuild re-renders
            # the prefix (keeping fewer saved messages) and re-addresses the
            # run's rows from a new index; the runtime's state holds the current
            # one.  A run that never reached its state keeps the local start.
            try:
                moved = kind_runtime(loop.policy).opening(loop.live_state)
            except Exception:  # noqa: BLE001 — no state to ask: the local start
                moved = opening
            if 0 < moved <= len(loop.messages):
                opening = moved
            if failure is None and not item.delivered:
                # The run never wrote the `_check_new_input` pair: its input
                # was not delivered, so it cannot answer for this submission.
                failure = RuntimeError("the run ended before its input was delivered")
            if failure is not None:
                if len(loop.messages) <= opening:
                    # The run died before its input was written; write it now
                    # so the failure note has a question it answers.  The
                    # selected input policy shapes both messages.
                    loop.messages.extend(
                        loop.input_policy.input_messages(
                            text=item.prompt,
                            channel=item.channel,
                            attach=item.media,
                            at=now(),
                        )
                    )
                note = (
                    run_interrupted_note("cancelled")
                    if isinstance(failure, asyncio.CancelledError)
                    else run_failed_note(failure_text(failure))
                )
                loop.messages.extend(loop.input_policy.note_messages(note, at=now()))
            repaired = (
                self.repaired_error(loop, failure) if failure is not None else failure
            )
            if repaired is not failure:
                failure = repaired
            outcome.messages = list(loop.messages[opening:])
            _strip_lead(outcome.messages, lead, loop.input_policy)
            outcome.completed_at = now()
            outcome.elapsed = time.monotonic() - started_mono
            if agent_loop is not None:
                outcome.usage = agent_loop.usage
                outcome.last_usage = agent_loop.last_usage
                if agent_loop.last_usage.total_tokens:
                    loop.context_tokens = agent_loop.last_usage.total_tokens
            answered = (
                outcome.result
                if outcome.result is not None
                else (agent_loop.result if agent_loop is not None else None)
            )
            outcome.folded = list(loop.injected)
            if answered is not None:
                for folded in loop.injected:
                    if not folded.delivered:
                        continue
                    folded.result = answered
                    folded.model = outcome.model
            loop.injected.clear()

            async def write_record() -> list[int]:
                ids = await self.recorder.record(loop, item, outcome)
                self.recorder.address_run(loop, outcome, ids)
                if tap is not None and ids:
                    tap.recorded_message = ids[-1]
                return ids

            # **The write is published on the tap while it runs.**  A watcher
            # reading a snapshot in the window between the store commit and the
            # saved id would see the run in both the snapshot and the replay;
            # `Tap.writing` is the task it waits for, and it carries the id
            # assignment so that the task being done means the tap agrees with
            # the store.
            write_task = (
                asyncio.create_task(write_record()) if tap is not None else None
            )
            if tap is not None:
                tap.writing = write_task
            try:
                message_ids = (
                    await write_task if write_task is not None else await write_record()
                )
            except Exception as refusal:  # noqa: BLE001 — a refused write is a hard failure
                failure = refusal
                logger.warning(
                    "the run of %s was not recorded (%s); rolling it back",
                    describe((loop.agent, loop.subagent)),
                    refusal,
                    exc_info=refusal,
                )
                self.recorder.roll_back(loop, outcome)
                if tap is not None:
                    self.watching.drop_if(key, tap)
            finally:
                if write_task is not None:
                    if not write_task.done():
                        write_task.cancel()
                    if tap is not None:
                        tap.writing = None
        finally:
            if observer is not None:
                observer.close()
            if item in loop.inbox:
                # An input that was never taken leaves the queue, so the
                # resident loop does not run it again.
                loop.inbox.remove(item)
            if item.listening:
                if failure is None and outcome.result is not None and item.delivered:
                    item.outbox.put_nowait(
                        Reply(
                            _reply(
                                outcome.result,
                                model=outcome.model or loop.model,
                                injected=False,
                                refused=outcome.refused,
                            )
                        )
                    )
                else:
                    item.outbox.put_nowait(
                        ErrorReply(
                            failure_text(failure)
                            if failure is not None
                            else "the run ended without an answer"
                        )
                    )
            # **A take whose pair never landed owes itself a run.**  The
            # message left the inbox when `_check_new_input` took it, but the
            # run ended before its pair was written (a failed fit, a cut before
            # the write), so it was never in the conversation: it goes back to
            # the front of the inbox, in arrival order, to be the input of its
            # own run instead of being answered as if it had been folded in.
            requeued = [
                folded
                for folded in outcome.folded
                if folded is not item and not folded.delivered and not folded.cancelled
            ]
            if requeued:
                loop.inbox.extendleft(reversed(requeued))
            for folded in outcome.folded:
                if folded is item or not folded.delivered:
                    continue
                if folded.listening:
                    folded.outbox.put_nowait(Reply(_injected_reply(folded)))
            loop.active = None
            loop.run_task = None
            loop.live = None
            loop.last_used = time.monotonic()
            loop.idle.set()
            try:
                log_run(loop, outcome, message_ids, failure, token=token)
            finally:
                if token and loop.run_token == token:
                    loop.run_token = ""
                logcontext.end_run(handle)

    def repaired_error(self, loop: Loop, exc: BaseException) -> BaseException:
        """What a run that died at the provider leaves behind, and what it says.

        **A failed run stays in the conversation.**  An attached image the
        provider refuses is dropped from the live list (its `[Image:…]`
        reference or note stays), because the same request would be refused
        again by every later run.  Only a provider's refusal drops.
        """
        if not isinstance(exc, Exception):
            return exc
        if not provider_refused(exc):
            return exc
        dropped = attachments.drop(loop.messages, kept=loop.kept_images)
        if not dropped:
            return exc
        logger.warning(
            "run failed and %d attached image(s) were dropped for %s: %s",
            dropped,
            loop.agent,
            exc,
        )
        return ToolError(f"{exc}\n{attachments.DROPPED_IMAGES}")

    async def send_message(
        self,
        agent: str,
        prompt: str,
        ctx: Context,
        channel: str,
        subagent: str = "",
        model: str = "",
        images: list[str] | None = None,
        watched: bool = False,
        receipt: str = "",
    ) -> dict[str, Any]:
        """Say something to a conversation, stream its run, and get the answer.

        The conversation is addressed by `(agent, subagent)` and starts on the
        first message sent to a key.  The submission joins the conversation's
        inbox; its resident loop runs it (or folds it into the run already in
        flight) and this call drains the owner's event queue into the caller's
        progress stream until the terminal reply arrives.

        `channel` names where the message came from — `tui` for the window's
        own input, `wechat`, `subagent:<name>`, `peer_agent:<name>`,
        `agent-task:<name>`, `async-tool:<tool>`, … — and is required: an
        empty channel is refused so every input row and every boundary
        decision knows its source.
        """
        if not prompt.strip() and not images:
            raise ToolError(
                "a message needs some words or an image; this one carries "
                "neither, so there is nothing to send."
            )
        if not channel.strip():
            raise ToolError(
                "a message needs a channel naming where it came from: `tui` "
                "for the window's own input, or the channel that handed it "
                "over — an empty channel is refused."
            )
        await self.runtime.memory()
        self.reap()
        loop = self.conversation(agent, subagent, model)
        if len(loop.inbox) >= MAX_QUEUED:
            raise ToolError(
                f"{describe((agent, subagent))} already has {len(loop.inbox)} "
                f"messages waiting, which is the limit.  Wait for them, then send "
                f"this one."
            )
        item = Pending(
            prompt=prompt,
            images=list(images or []),
            channel=channel,
            watched=watched,
            receipt=receipt,
        )
        loop.inbox.append(item)
        self._ensure_resident(loop)
        loop.signal_input()
        count = 0
        try:
            while True:
                entry = await item.outbox.get()
                if isinstance(entry, Reply):
                    return entry.payload
                if isinstance(entry, ErrorReply):
                    raise ToolError(entry.text)
                count += 1
                await ctx.report_progress(count, None, encode(entry))
        except asyncio.CancelledError:
            item.listening = False
            self._cancel_submission(loop, item)
            raise

    async def stored_conversation(
        self, agent: str, subagent: str
    ) -> StoredConversation:
        """The kept message rows a conversation's store holds, and its plan.

        **One read, two readers**: `transcript` gives it to a window that has
        just opened, and `watch` gives it to a watcher as its first frame.  They
        must agree about where history ends — a watcher that read a different
        list from the window would start its live stream at a different run —
        so the read lives here rather than being written out twice.  The plan
        rides the same frame for the same reason: a window and a watcher opened
        beside it must draw the same plan, and the plan is the conversation's
        own file rather than the store's.

        The opening prompt is what a conversation that has never run would head
        with, so it is handed over rather than an empty list; the returned
        `messages` half is the loop's business and is not read here.
        """
        payload = tool_payload(
            await (await self.runtime.memory()).call_tool(
                "restore",
                {
                    "agent": agent,
                    "subagent": subagent,
                    "messages": [
                        m.to_wire()
                        for m in opening_messages(
                            agent,
                            subagent,
                            self.current(),
                            # The transcript is a read, but its opening is the
                            # conversation's prompt: a damaged record must not
                            # render the maker's model and the plain role as
                            # this subagent's.  The run path is strict for the
                            # same reason; the list path flags the damage.
                            subagent_spec(agent, subagent, strict=True),
                        )
                    ],
                },
            )
        )
        rows = payload.get("rows")
        if not isinstance(rows, list):
            raise unreadable("the context store", "return a message list", payload)
        return StoredConversation(rows, plan.read(agent, subagent))

    async def transcript(self, agent: str, subagent: str = "") -> dict[str, Any]:
        """What a conversation is made of, for a screen that has just opened.

        The restoring read's second reader.  `restore` exists because a
        conversation that has just been *built* has to be put back on its
        context before it can run; a terminal that has just been opened asks the
        opposite question — the context is fine, and what it needs is to show
        the conversation the previous terminal was showing.  One read answers
        both, and this is it: the same list, answered with the runs it was
        built from rather than with the message list.

        **A read, deliberately.**  Opening a window must not start, end or
        rebuild anything, so this touches neither the loops nor the list — which
        is also why it is the *stored* list rather than the in-memory one: a
        window opened against a server that has been up for a week still shows
        the conversation, and so does one opened against a server that has just
        started.

        **A `runs` this build cannot read is refused, not drawn as none.**  A
        context plugin answering with a shape this build does not know — the
        same damage the runtime's `restore` refuses — would become `[]`, and a
        screen would
        show an empty conversation and say nothing (SDD Appendix C: a failure is
        not a verdict).

        Args:
            agent: Whose conversation.
            subagent: Which of that agent's conversations; empty for its own.

        Returns:
            `messages`: the stored message rows this conversation's context is
                made of, in the list's own order, oldest first.  Empty for a
                conversation that has never run — the honest answer for a
                genuinely new name, and not an error.  `plan`: the
                conversation's current plan, empty when it has none.
        """
        stored = await self.stored_conversation(agent, subagent)
        return {"messages": stored.messages, "plan": stored.plan}

    async def async_tasks(self, agent: str) -> dict[str, Any]:
        """The background tool calls this process holds for one agent.

        **The dashboard's read, not the model's.**  The model polls and cancels
        one id at a time inside one conversation (`check_async`/`cancel_async`);
        a person looking at the window wants the table — the calls still
        running and the ones that ended a moment ago, across the agent's own
        conversation and its subagents'.  The table is this process's memory
        (`slife.libs.harness.async_tasks`), so the answer lists only what is
        held now and nothing survives a restart.

        Args:
            agent: Whose background calls.

        Returns:
            `tasks`: one row per call — `task_id`, `tool`, `call_id`, `status`,
                `subagent` (empty for the agent's own conversation) and
                `delivered` — running first, then in the order they were
                started.
        """
        return {"tasks": async_task_listing(agent)}

    async def cancel_async_task(self, agent: str, task_id: str) -> dict[str, Any]:
        """Stop one background call this agent holds, and answer where it stands.

        **The dashboard's cancel, over the model's own implementation.**  The
        row is looked up in the agent's table first — the same listing
        `async_tasks` answers — so the scope handed to `cancel_async` is the
        one the task was really scheduled under, including a subagent's
        conversation.  Everything after that is `cancel_async` itself: a
        running call is cancelled and its cancellation handed back to its
        conversation; a call that already ended is answered with its state and
        its undelivered result is kept.

        Args:
            agent: Whose background call.
            task_id: The id the backgrounded call answered with.

        Returns:
            The same answer `cancel_async` gives the model: `task_id`,
                `status`, `tool`, `call_id`, and `result` only when a finished
                call's result has not been handed to its conversation yet.
        """
        rows = async_task_listing(agent)
        found = next((row for row in rows if row["task_id"] == task_id), None)
        if found is None:
            raise ToolError(
                f"no async task {task_id!r} is held for {agent!r}: it was never "
                "started, it finished and has been forgotten, or it belongs to "
                "another agent."
            )
        scope = conversation_key(agent, str(found.get("subagent") or ""))
        try:
            return await cancel_async({"task_id": task_id}, scope=scope)
        except ToolFailed as exc:
            raise ToolError(str(exc)) from exc

    async def watch(self, agent: str, subagent: str, ctx: Context) -> dict[str, Any]:
        """Watch a conversation's runs as they happen — read-only, until closed.

        **Hold this call open for as long as the view is up.**  It does not
        return: the first progress notification is a `Snapshot` of the runs the
        store already holds, and every notification after it is a run event
        (`slife.libs.agent.watch` is the vocabulary).  A cancelled call is the
        detach, and there is no `unwatch` to send — the same lifetime the
        window's own inbox (`slife.plugins.tui.server`) and an agent's place on
        the mesh (`slife.plugins.a2a.server`) have.

        **Watching is not running.**  Nothing here builds a loop, chooses a
        context or spends a model call: a subagent still runs when something
        sends it a message, and this is a second reader of the events that run
        already produces.  That is also why a watched run is still
        `watched=False` in the loop's sense — a tool call it puts up for approval
        is granted rather than handed to the person watching, because the person
        is not the one the run is answering.

        **A run already in flight is replayed from its start.**  The store only
        has a run once it ends, so the run in flight is kept in the
        conversation's tap (`Tap`) and handed over before the live stream; a
        watcher that joined mid-run would otherwise see an answer to a question
        it never saw.  A tap whose record is already in the snapshot is skipped,
        which is the one way the same run could be drawn twice — and a record
        that is still being written is waited out before that decision, because
        the snapshot can hold the row before the tap has its id.

        The person watching never slows the run: the observer appends to the
        tap and `put_nowait`s for each watcher, and the reporting happens on this
        call's own task (see the hub's `Watcher` for why it must).

        Args:
            agent: Whose conversation.
            subagent: Which of that agent's conversations; empty for its own.
                Anything else is one of its subagents.

        Returns:
            `closed`: true, when the conversation stopped being watchable (its
                subagent was removed) and the last frame, `Closed`, has been
                sent.  A cancellation returns nothing — it is a detach.
        """
        key = conversation_key(agent, subagent)
        # **The history is read before the watcher is registered, and the tap
        # is taken in the same synchronous step as the registration.**  That
        # order is the whole race: an event during the read is kept by the tap
        # (it is not replaced until the next run starts), and an event after
        # the step is queued for this watcher.
        #
        # **A run *starting* during the read is the one thing the tap cannot
        # cover**, because starting a run replaces the tap and the run it
        # replaced may not have reached the store yet.  The tap's identity is
        # therefore re-checked after each read, and a read a run boundary
        # crossed is taken again — the run that ended is in the store by the
        # next one (its record is awaited before its lock is released), so the
        # retry is a snapshot that is whole.  A run that merely *ends* leaves
        # the tap in place; `recorded_message` decides whether the snapshot already
        # has it, which is the same check the replay makes.
        while True:
            before = self.watching.tap(key)
            stored = await self.stored_conversation(agent, subagent)
            if self.watching.tap(key) is not before:
                continue
            if (
                before is not None
                and before.writing is not None
                and not before.writing.done()
            ):
                # **The row can be in the store before the tap has its id.**
                # `writing` is that write; a snapshot read in this window
                # already contains the run while `recorded_message` still says
                # None, and replaying the tap would draw it twice.  Waiting for
                # the write and then reading the store again is what makes the
                # two facts agree — and if the write fails, the field stays None
                # and the replay is the half the store is missing.
                await asyncio.wait({before.writing})
                continue
            break
        watcher = self.watching.watch(key)
        replay = self.watching.replay(key)
        if subagent and not subagent_file(agent, subagent).is_file():
            # **A watcher registered after the removal's `close` was never
            # told.**  The removal reads the store, closes every watcher and
            # drops the key; a watcher that joins after that synchronous block
            # waits on a queue nothing will ever write.  The record is the
            # membership, so its absence here is the answer the removal would
            # have given — and it is checked *after* registration, which is the
            # order that cannot be raced: a removal either closed us, or the
            # record is gone by this read.
            self.watching.close(
                key,
                f"{subagent} is not a subagent of {agent}'s — it was never made "
                f"or has been removed",
            )
            self.watching.drop(key)
        known = {
            row["message_id"]
            for row in stored.messages
            if isinstance(row, dict) and isinstance(row.get("message_id"), int)
        }
        count = 0

        async def send(item: WatchItem) -> None:
            nonlocal count
            count += 1
            # **Reported from this handler's own task**, which is what makes the
            # progress token this call's: see the hub's `Watcher`.
            await ctx.report_progress(count, None, encode_watch(item))

        try:
            await send(Snapshot(stored.messages, stored.plan))
            if replay is not None:
                # **The tap is the run in flight, or the one that just ended.**
                # It is skipped only when the snapshot provably contains it —
                # the store answered with an id the snapshot has.  A run whose
                # write has not answered has no id, and the read above cannot
                # have included it either, so replaying it is the missing half
                # rather than a duplicate.
                if (
                    replay.recorded_message is None
                    or replay.recorded_message not in known
                ):
                    await send(replay.started)
                    for event in replay.events:
                        await send(event)
            while True:
                item = await watcher.queue.get()
                await send(item)
                if isinstance(item, Closed):
                    # The conversation is gone; the last frame has been written
                    # and there is nothing after it to wait for.
                    return {"closed": True}
        finally:
            self.watching.unwatch(key, watcher)

    async def attach_image(self, ctx: Context, sources: list[str]) -> dict[str, Any]:
        """Add image URLs to the LLM call.

        Each source becomes an `image_url` content part on the last user
        message, so the next LLM call carries the image. Reserved to vision
        models; any other model is refused.

        Args:
            sources: A local path (absolute, or relative to your data
                directory), an `http(s)` URL that serves image bytes, a
                `data:` URI, or the `key` or `source` of an `[Image:…]`
                reference. Several in one call attach together.

        Returns:
            `attached` — the sources the model can now see, named exactly as
            this call named them — and `refused`, one entry per source that
            could not be read, each naming the source and the reason.
        """
        conversation_id = request_conversation(ctx)
        if (
            conversation_id is None
            or (loop := self.conversations.get(conversation_key(*conversation_id)))
            is None
        ):
            raise ToolError(
                "this call is not inside a running run, so there is no request "
                "to attach an image to."
            )
        # **The token is what tells this conversation's live run from another
        # one on the same id.**  An agent task stands in for the same agent or
        # subagent, so its calls carry that id too — but its list is its own and
        # this loop is not it.  Attaching to the maker's loop on the task's word
        # would tell the task it can see a picture its next call never carries.
        # A call that names no run is the direct read (`run_of` argues it).
        caller_run = run_of(request_meta(ctx))
        if caller_run and caller_run != loop.run_token:
            raise ToolError(
                "this call belongs to a run that is not this conversation's "
                "running one, so there is no request here to attach an image "
                "to; nothing was attached."
            )
        wanted = [str(source) for source in sources if str(source).strip()]
        if not wanted:
            raise ToolError(attachments.NO_SOURCE)

        if not loop.run_accepts_images:
            raise ToolError(attachments.cannot_read_images(loop.run_model))

        pairs, refusals = await self.attach_sources(conversation_id, wanted)
        opening = kind_runtime(loop.policy).opening(loop.live_state)
        if pairs and not attachments.inject(
            loop.messages, [url for _source, url in pairs], opening=opening
        ):
            raise ToolError(attachments.NO_MESSAGE)
        logger.info(
            "attach_image %s: %d attached, %d refused",
            conversation_id,
            len(pairs),
            len(refusals),
        )
        # **A refusal is about one source, and it is answered as a value.**  The
        # batch rule is the module's; this is the half that hands it to the
        # model.  One unreadable source among five still attaches the other
        # four, and a call where every source failed answers the shape a call
        # where none did answers — because the fault is the file's, and a
        # refusal about the *call* would throw away the sentence naming which
        # file it was.
        return {
            "attached": [source for source, _url in pairs],
            "refused": refusals,
        }

    async def write_plan(self, ctx: Context, items: plan.PlanInput) -> dict[str, Any]:
        """Write the whole plan for this conversation, replacing the one before.

        **Send every item every time.**  The list replaces the previous plan, so
        an omitted item is a dropped item; an empty list clears the plan.  The
        plan is replayed to you at the start of every run and drawn for the
        person watching, so keep it to the work in front of you.

        Args:
            items: Every step, in order.  Each is `{text, status}`; `status`
                is `pending` (not started), `active` (being worked on now),
                `done` (finished), or `blocked` (cannot proceed — put the
                reason in the text).

        Returns:
            `items` as written, `done` (how many are `done`), and `total`.
        """
        agent, subagent = self._plan_conversation(ctx)
        try:
            written = plan.write(agent, subagent, [item.model_dump() for item in items])
        except plan.PlanError as exc:
            raise ToolError(str(exc)) from exc
        done = sum(1 for item in written if item["status"] == plan.DONE)
        logger.info(
            "plan %s: %d item(s), %d done",
            describe((agent, subagent)),
            len(written),
            done,
        )
        return {"items": written, "done": done, "total": len(written)}

    async def check_new_input(self, ctx: Context) -> str:
        """The first message waiting for this conversation, verbatim.

        The harness calls this at an iteration boundary to deliver the run's
        input (and any message that arrived mid-run); the pair it writes is the
        call and this answer.  A message carrying images is not handed over
        here — a tool result carries text — and the answer says one is waiting.
        """
        conversation_id = request_conversation(ctx)
        if not conversation_id:
            return NOTHING_WAITING
        run = run_of(request_meta(ctx))
        taken = self.take_waiting(conversation_id, run)
        if taken is not None:
            return taken
        if self.waiting_images(conversation_id, run):
            return (
                "A message with an image is waiting. It cannot be delivered "
                "inside this run — a tool result carries text — so it will run "
                "as its own run when this one ends."
            )
        return NOTHING_WAITING

    async def check_new_answer(self) -> str:
        """Accepted, and nothing is done: the harness records the run's answer.

        The harness writes the `_check_new_answer` pair itself — the assistant
        call and its result, the run's final answer (or the harness's note when
        the run could not answer).  A model calling this tool directly gets this
        sentence and nothing else changes.
        """
        return (
            "The harness records the run's final answer as this call's result; "
            "nothing was changed."
        )

    def waiting_images(self, conversation_id: ConversationId, run: str = "") -> bool:
        """Whether the message this call could take is held back by its images.

        The same head `take_waiting` peeks at, without popping it, so the
        answer to a model's own call is "one is waiting" rather than the false
        "nothing has arrived".
        """
        loop = self.conversations.get(conversation_key(*conversation_id))
        if loop is None or not loop.inbox:
            return False
        if run and run != loop.run_token:
            return False
        return bool(loop.inbox[0].images)

    def _context_ctx(
        self, loop: Loop, agent_loop: AgentLoop | None = None
    ) -> AgentContext:
        """What the selected kind's agent-side runtime is handed for this run.

        One object carries every fact the runtime needs and no fact it owns: the
        live state and message list are the loop's (mutated in place), the
        transport is the run runtime's RPC seam, and the model/window figures
        are the run's snapshot.
        """
        return AgentContext(
            identity=(loop.agent, loop.subagent),
            policy=loop.policy,
            state=loop.live_state,
            messages=loop.messages,
            model=loop.run_model,
            prompt_window=loop.run_prompt_window,
            compact_at=loop.compact_at,
            context_tokens=measured_tokens(loop.live, loop.context_tokens),
            live=agent_loop if agent_loop is not None else loop.live,
            transport=self.runtime,
            logger=logger,
            subject=describe((loop.agent, loop.subagent)),
        )

    async def context_rebuild(
        self,
        ctx: Context,
        keep: Any = None,
        recall: Any = None,
    ) -> str:
        """Apply the selected kind's durable selection tool to this run's loop.

        **The kind owns the body.**  Its runtime's `apply_tool` parses the
        arguments (`keep`/`recall` or a parameterless trigger), runs the
        rebuild through the context plugin's RPC, adopts the new state and
        answers the model-facing report.  This handler owns only the live-loop
        lookup and the run-token check; a call from another run on the same
        conversation is answered as a sentence, not an error.

        **`keep` and `recall` are `Any` at the signature on purpose.**  The
        model's own call carries whatever the provider decoded, and the
        automatic call carries what the helper or the kind produced; a typed
        signature would reject a wrong shape at dispatch, before the body could
        run it into the tool error the agent reads.
        """
        conversation_id = request_conversation(ctx)
        if not conversation_id:
            return "No live conversation to rebuild."
        loop = self.conversations.get(conversation_key(*conversation_id))
        caller = run_of(request_meta(ctx))
        if loop is None or (caller and caller != loop.run_token):
            return "No live run to rebuild."
        runtime = kind_runtime(loop.policy)
        tool = tool_for(loop.policy, "select")
        try:
            return await runtime.apply_tool(
                self._context_ctx(loop), tool.name, {"keep": keep, "recall": recall}
            )
        except ToolRefusal as exc:
            raise ToolError(str(exc)) from None

    async def context_compact(self, ctx: Context, compact: Any = None) -> str:
        """Apply the selected kind's transient trim tool to this run's loop.

        **The kind owns the body.**  Its runtime's `apply_tool` checks the
        selection against the live view, hides what it names, updates the
        run-scoped state and answers the report.  This handler owns only the
        live-loop lookup and the run-token check.

        **The arguments are the selection, and a call must carry one** for a
        parameterized kind; a kind whose tool is parameterless ignores the
        argument and asks its decision inside the body.  The model's own call
        passes `compact`; the harness's automatic call carries what its helper
        or the kind returned.
        """
        conversation_id = request_conversation(ctx)
        if not conversation_id:
            return "No live conversation to compact."
        loop = self.conversations.get(conversation_key(*conversation_id))
        caller = run_of(request_meta(ctx))
        # **A token that is there has to be this run's; one that is not is a
        # direct read.**  The same rule `take_waiting` follows for the cut-in:
        # the task that stands in for this conversation serves its own body, so
        # an untokened call cannot be the other live run's.
        if loop is None or (caller and caller != loop.run_token):
            return "No live run to compact."
        runtime = kind_runtime(loop.policy)
        tool = tool_for(loop.policy, "trim")
        try:
            return await runtime.apply_tool(
                self._context_ctx(loop), tool.name, {"compact": compact}
            )
        except ToolRefusal as exc:
            raise ToolError(str(exc)) from None

    async def context_usage(self, ctx: Context) -> str:
        """How full this run's context is — the model's own read, on demand.

        **The bar's figure is the person's; this is the model's.**  The status
        bar shows the last measured call and the reports carry an estimate
        after a rebuild or compaction; between them the model has no way to
        know how close it is to the automatic threshold except by asking here,
        and the answer is the last completed call's own `total_tokens` — the
        same figure the bar shows and the policy's due check compares — plus
        the threshold it will be compacted at.  **Not an estimate**: a
        measurement is what the threshold acts on.

        **The same live-run rule as the other live tools.**  A call from
        another run on this conversation is not this run's, and a missing
        conversation has nothing to measure; both are answered as sentences
        rather than errors, because "there is no live run" is an answer to
        the question that was asked.  **The answer is the shared
        `context_usage_report`'s, not the policy's** — the tool is a fixed
        harness tool of this server, the same whatever `messages.live_context`
        kind is selected; only the threshold it names is the
        `messages.live_context` surface's shared `compact_at`.
        """
        conversation_id = request_conversation(ctx)
        if not conversation_id:
            return "No live conversation to measure."
        loop = self.conversations.get(conversation_key(*conversation_id))
        caller = run_of(request_meta(ctx))
        if loop is None or (caller and caller != loop.run_token):
            return "No live run to measure."
        last = loop.live.last_usage.total_tokens if loop.live is not None else 0
        return context_usage_report(
            last,
            loop.run_prompt_window,
            compact_at=loop.compact_at,
        )

    async def check_background_call(self, task_id: str, ctx: Context) -> dict[str, Any]:
        """Where one background call stands.

        `status` is `running`, `finished`, `failed` or `cancelled`; `tool` and
        `call_id` name the call, and `result` is the answer only when the
        conversation has not been handed it yet.  The result arrives on its own
        when the call ends; this asks where it stands, not what it said.

        `task_id` is the id the backgrounded call answered with.  A task that
        does not exist — or one started in another conversation — is refused.

        Args:
            task_id: The id the backgrounded call answered with.
        """
        try:
            return await check_async({"task_id": task_id}, scope=_background_scope(ctx))
        except ToolFailed as exc:
            raise ToolError(str(exc)) from exc

    async def cancel_background_call(
        self, task_id: str, ctx: Context
    ) -> dict[str, Any]:
        """Abandon a running background call, and answer where it stands.

        `status` is `cancelled` when this is what stopped it, and the call's own
        ending when it was already over — in which case its `result` is still
        handed over, not dropped.

        `task_id` is the id the backgrounded call answered with.  A task
        started in another conversation is refused, exactly as an unknown id.

        Args:
            task_id: The id the backgrounded call answered with.
        """
        try:
            return await cancel_async(
                {"task_id": task_id}, scope=_background_scope(ctx)
            )
        except ToolFailed as exc:
            raise ToolError(str(exc)) from exc

    async def answer_approval(
        self, agent: str, request_id: str, approved: bool, subagent: str = ""
    ) -> dict[str, Any]:
        """Answer one `_approve` request, and say whether anything was waiting.

        **This server's own surface, not a tool** — it sits beside
        `send_message` and `transcript`, and the model never reaches
        this process at all: a model reads a prompt and writes arguments, and
        the thing that answers a person's question is the person.  Whoever draws
        the prompt is therefore the one caller it has (`slife.tui.client`).

        **A separate call, because the run's channel runs one way.**  The run
        that is waiting already told whoever is watching *what* it is waiting for
        (`ToolApprovalRequested`, on the progress stream), and the answer cannot
        travel back up that stream — a progress notification is a report, not a
        question.  So it arrives here instead, on the same server and **not
        behind the conversation's lock**: that lock is held by the very run
        that is waiting, and a prompt whose answer had to wait for the run to
        end would be a prompt that could never be answered.

        **Nothing waiting is an answer and not an error.**  A prompt that was
        drawn and then overtaken — the run was cancelled, or somebody answered
        twice — leaves this call with no future to resolve.  That is a race
        rather than a broken client, so it is reported (`answered: false`) rather
        than raised, and the client that lost the race says so and stops.

        Args:
            agent: The conversation the waiting run belongs to.
            request_id: The `request_id` from the `ToolApprovalRequested` that
                was drawn — not the tool call's id, which a provider may reuse.
            approved: True to let the call run, False to refuse it.
            subagent: The other half of the conversation's key.

        Returns:
            `answered` — whether a waiting run took this answer — and `text`,
            which is what to tell the reader when it did not.
        """
        loop = self.conversations.get(conversation_key(agent, subagent))
        waiting = loop.approvals.get(request_id) if loop is not None else None
        if waiting is None or waiting.done():
            return {
                "answered": False,
                "text": (
                    f"Nothing is waiting for an answer about {request_id!r}: "
                    f"the request already ran, or that run has ended."
                ),
            }
        waiting.set_result(bool(approved))
        logger.info(
            "tool_approval answered=%s request=%s %s",
            bool(approved),
            request_id,
            describe((agent, subagent)),
        )
        return {"answered": True, "text": ""}

    async def answer_surface(
        self,
        agent: str,
        request_id: str,
        action: dict[str, Any] | None = None,
        cancelled: bool = False,
        subagent: str = "",
    ) -> dict[str, Any]:
        """Answer one blocking surface, and say whether anything was waiting.

        The exact shape of `answer_approval`, one layer up: a separate call
        because the run's progress channel runs one way, and **not behind the
        conversation lock** because the waiting run holds it.  `action` is the
        renderer's resolved action — this server does not read it — and
        `cancelled` is the user dismissing the surface, which the model reads as
        a cancellation rather than a failure.

        **Nothing waiting is an answer and not an error**, for `answer_approval`'s
        reason: a surface overtaken by a cancelled run or answered twice is a
        race, and the client that lost it should stop rather than see a failure.

        Args:
            agent: The conversation the waiting run belongs to.
            request_id: The `request_id` from the `SurfaceRequested` that was
                drawn — not the tool call's id, which a provider may reuse.
            action: The submitted action, as the renderer resolved it.
            cancelled: True when the user dismissed the surface.
            subagent: The other half of the conversation's key.

        Returns:
            `answered` — whether a waiting run took this answer — and `text`,
            which is what to tell the reader when it did not.
        """
        loop = self.conversations.get(conversation_key(agent, subagent))
        waiting = loop.surfaces.get(request_id) if loop is not None else None
        if waiting is None or waiting.done():
            return {
                "answered": False,
                "text": (
                    f"Nothing is waiting for a surface answer about "
                    f"{request_id!r}: the request already ran, or that run "
                    f"has ended."
                ),
            }
        waiting.set_result(None if cancelled else (action or {}))
        logger.info(
            "surface answered=%s request=%s %s",
            not cancelled,
            request_id,
            describe((agent, subagent)),
        )
        return {"answered": True, "text": ""}

    def register_tools(self, mcp: FastMCP, config: Config) -> None:
        """Serve the conversation surface and the tools an agent calls on it.

        `config` is the server's startup config: the selected policy's harness
        tools — their names, descriptions and schemas — are fixed when the
        server is built, so switching `live_context.policy` takes a restart.
        """
        # **The selected policy owns its harness tools.**  Names, descriptions
        # and schemas come from `MessagesPolicy.tools()`; the hosts dispatch on
        # the tool's role, not on a name.  The schema is the descriptor's, not
        # the method signature's, because the model's own call and the automatic
        # decision answer to one shape.  **`context_usage` is not one of
        # them**: it is the fixed usage read every kind gets, served here from
        # `slife.libs.agent.context`'s one description and schema.
        context_handlers = {
            "select": self.context_rebuild,
            "trim": self.context_compact,
        }
        policy_tools = [
            FunctionTool.from_function(
                context_handlers[tool.role],
                name=tool.name,
                description=tool.description,
                meta=FOR_THE_MODEL,
            ).model_copy(update={"parameters": dict(tool.schema)})
            for tool in config.messages_policy.tools()
            if tool.model_callable
        ]
        # **The selected `input` policy owns its harness tools.**  `as_tool_pairs`
        # serves `_check_new_input` and `_check_new_answer` because its pairs
        # name them; `basic` folds nothing and serves neither.
        input_tools = config.input_policy.required_tools()
        input_handlers = {
            CHECK_NEW_INPUT: self.check_new_input,
            CHECK_NEW_ANSWER: self.check_new_answer,
        }
        served_input_tools = [
            FunctionTool.from_function(
                input_handlers[name], name=name, meta=FOR_THE_MODEL
            )
            for name in input_tools
            if name in input_handlers
        ]
        for tool in (
            FunctionTool.from_function(
                self.attach_image, name=ATTACH_IMAGE, meta=FOR_THE_MODEL
            ),
            FunctionTool.from_function(
                self.write_plan, name=plan.PLAN_WRITE, meta=FOR_THE_MODEL
            ),
            *served_input_tools,
            FunctionTool.from_function(
                self.context_usage,
                name=CONTEXT_USAGE,
                description=CONTEXT_USAGE_TEXT,
                meta=FOR_THE_MODEL,
            ).model_copy(update={"parameters": dict(CONTEXT_USAGE_SCHEMA)}),
            *policy_tools,
            FunctionTool.from_function(
                self.check_background_call, name=CHECK_ASYNC, meta=FOR_THE_MODEL
            ),
            FunctionTool.from_function(
                self.cancel_background_call, name=CANCEL_ASYNC, meta=FOR_THE_MODEL
            ),
            FunctionTool.from_function(self.answer_approval),
            FunctionTool.from_function(self.answer_surface),
            FunctionTool.from_function(self.send_message),
            FunctionTool.from_function(self.transcript, name=TRANSCRIPT),
            FunctionTool.from_function(self.reset, name=RESET),
            FunctionTool.from_function(self.async_tasks, name=ASYNC_TASKS),
            FunctionTool.from_function(
                self.cancel_async_task, name=CANCEL_ASYNC_TASK
            ),
            FunctionTool.from_function(self.watch),
        ):
            mcp.add_tool(tool)


def _strip_lead(
    messages: Sequence[Message], lead: str, input_policy: InputPolicy
) -> None:
    """Remove the run's prompt lead from the delivered input messages."""
    if not lead:
        return
    for message in messages:
        if input_policy.is_input_message(message):
            message.content = without_lead(message.content, lead)


def _background_scope(ctx: Context) -> ConversationKey | None:
    """The conversation a `check_async`/`cancel_async` call is for.

    `None` when the call named none — the registry's own rule (`_may_read`)
    then decides, rather than this refusing a call that simply did not say.
    """
    conversation = request_conversation(ctx)
    return conversation_key(*conversation) if conversation else None


def _reply(
    result: RunResult,
    *,
    model: str,
    injected: bool,
    refused: list[str],
) -> dict[str, Any]:
    """One run's answer, in the one key set a caller is promised.

    **Built here rather than at each return.**  A stable key set is a promise,
    and one dict is the only way to keep it.

    `result` is never None, which is why there is no `if result else` anywhere
    below.  Every path that leaves a run without a result has already gone —
    `_injected_reply` for a folded message, and the re-raises in `send_message`
    for a cancellation and a failure — so no branch is needed.

    **`model` is passed in rather than read off the loop**, and that is the
    second thing this signature is for.  The loop's reference is *not* the model
    that answered: `model_switch` moves it under a run that is already running
    — that is the whole of what makes the tool the way out of a model that has
    stopped answering — so a reply built from `loop.model` here would name a
    model that never saw this message.  What is passed is the run's own record
    of it (`Outcome.model`, taken at the boundary `loop_for` resolves the
    backend at), which is the same fact the row is written with
    (`Recorder.recorded_model`) and for the same reason.

    `injected` and `refused` are the only two things that differ between the two
    callers, and both are facts about *the message being answered* rather than
    about the run that answered it: whether its own run ran or it rode
    another's, and which of its own sources could not be attached.  `refused` is
    empty on every ordinary run, and a source the caller passed that could not be
    read is named there because the alternative — an answer that silently had
    fewer pictures than the call asked for — is the one thing a caller cannot
    detect and a person cannot explain.
    """
    return _reply_fields(
        text=result.text,
        usage=result.usage,
        iterations=result.iterations,
        stop_reason=result.stop_reason,
        model=model,
        injected=injected,
        refused=refused,
    )


def _reply_fields(
    *,
    text: str,
    usage: Usage,
    iterations: int,
    stop_reason: str,
    model: str,
    injected: bool,
    refused: list[str],
) -> dict[str, Any]:
    """The one dict every reply is made of, whatever produced its values.

    **One literal, because the key set is the promise.**  `_reply` and
    `_injected_reply`'s no-answer case both build a reply, and a second
    literal would mean adding a key to one leaves a hole in the other.
    """
    return {
        "text": text,
        "usage": usage.to_wire(),
        "iterations": iterations,
        "stop_reason": stop_reason,
        "model": model,
        "injected": injected,
        "refused": refused,
    }


def _injected_reply(item: Pending) -> dict[str, Any]:
    """What a caller is told when a running run folded its message in.

    **The answer that run's own caller got, said the same way**, because there
    is only one answer to give: the model was handed both messages in one run,
    and what it said was said to both — so `item.model`, the absorbing run's own
    record of what answered, is the model this reply names too.  Reading the
    loop's reference here instead would let a `model_switch` during that run
    answer this caller as a model that never saw the message.

    `usage` and `iterations` are that whole run's, deliberately — they
    describe the work that answered this message, which is that run's work and
    nothing else.
    `injected` is the one thing added, and it is not decoration: without it a
    caller cannot tell "my message rode in another run" from "my run happened
    to say the same thing", and the two call for different things to be shown.

    **`refused` is empty, and empty for a reason rather than by omission.**  Only
    a message carrying **no images** is ever folded in — both `auto_invoke` here
    and `take_waiting` refuse an image-bearing head — so there is no source of
    this caller's that could have been refused.  The key is present all the same:
    `_reply` builds one dict, and a caller must not have to know which path
    handed it the answer in order to read a field of it.
    """
    # **A delivered cut-in with no answer has no answer to repeat, and still no
    # run to run.**  Its absorbing run was cancelled or failed after the fold,
    # and its row records the pair: the message is in the conversation already,
    # so an empty answer says the only thing that is true — it was delivered and
    # not answered.  A caller that ran it again would store it twice.
    if item.result is None:
        return _reply_fields(
            text="",
            usage=Usage(),
            iterations=0,
            stop_reason="",
            model=item.model,
            injected=True,
            refused=[],
        )
    # Written together with `result` and only by a run that produced one
    # (`Pending.model`), so by the time this caller is answered both are there.
    return _reply(item.result, model=item.model, injected=True, refused=[])
