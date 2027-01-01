"""The agent loop.

One run is: send the conversation to a model, stream whatever comes back,
run any tools it asked for, put the results back into the conversation, and
repeat until it stops asking for tools.

The loop is a pure function over a message list.  It does not own the
conversation, does not know what MCP is, does not know which provider answered,
and does not know whether anyone is watching — the observer is optional and its
failures cannot end a run.  Each of those is deliberately out of the loop,
which is what keeps it testable.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from slife.helpers.clock import now
from slife.libs.agent.context import with_lead
from slife.libs.agent.events import (
    NULL_OBSERVER,
    MessageCutIn,
    RunEvent,
    RunFinished,
    RunObserver,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    UsageReported,
    emit,
    preview,
)
from slife.libs.agent.messages import Message, ToolCall, Usage
from slife.libs.agent.tokens import estimate_tools_tokens
from slife.libs.agent.tools import (
    HARNESS_CALL_PREFIX,
    HARNESS_PREFIX,
    INTERRUPTED,
    ApprovalRequest,
    ApprovalVerdict,
    Meta,
    ToolAnswer,
    ToolRegistry,
    bind_timeout,
    is_harness,
    split_meta,
)
from slife.libs.harness.async_tasks import Deliver, schedule, started
from slife.libs.harness.dumps import Compress
from slife.libs.input.contract import InputPolicy
from slife.libs.input.registry import shipped_input_policy
from slife.libs.model.base import Chunk, LLMBackend
from slife.libs.plugin.audience import ConversationKey

logger = logging.getLogger(__name__)

#: What the model reads when its own request to be checked was refused.  It
#: starts with `Error` because that is what makes the call read as a failure in
#: the transcript rather than as a result that happens to be discouraging
#: (`slife.libs.agent.tools` states the same rule for a tool's own failures).
DENIED = "Error: Tool execution was denied by user."


def timed_out(name: str, bound: float) -> str:
    """What a call that ran past the bound somebody set is answered with.

    **One spelling, because two paths write it.**  A call runs under a clock
    only when the model asked for one, and the same bound firing has to read the
    same way whichever path the call took — the sentence names the tool and the
    bound, and both are what the model acts on (retry with a longer one, or
    without one at all).  A bare `TimeoutError` in the background path would say
    nothing: `slife.libs.harness.async_tasks._runner` renders whatever escapes a
    task as `Error: {type}: {exc}`, so the hand-back would read
    `Error: TimeoutError: ` with neither fact in it.
    """
    return f"Error: Tool '{name}' timed out ({bound}s)."


def harness_call(name: str, arguments: dict[str, Any] | None = None) -> ToolCall:
    """A call the harness makes on the model's behalf, marked as one.

    **One builder, because there are two writers of these pairs and an id is a
    detail they would otherwise each invent.**  the harness writes the cut-in's pair at an iteration
    boundary; two id formats would be two conventions for one thing, and two
    `time_ns`-suffixed ids built in two places are two chances to collide.

    The `HARNESS_CALL_PREFIX` with the tool's own mark stripped is what makes
    the pair recognisable as the machinery's rather than the model's — the
    transcript reads it (`slife.tui.draw`, `slife.tui.restore`), and so does
    anyone reading a record: a model calling the same tool keeps its own id.

    **And the shape is a wire constraint rather than only a label.**  A pair is
    written once and every later request carries it, so a provider that refuses
    the string refuses a *request* rather than a call — on the replay, far from
    here.  Messages states the rule, on both fields the id appears in
    (`tool_use.id`, `tool_result.tool_use_id`: `^[a-zA-Z0-9_-]+$`, and no length
    bound), and this shape sits inside it by construction.  The letters are the
    load-bearing part: a separator outside that class is one that would have to
    be sanitised on the way out, which is the thing a single builder exists to
    make unnecessary.  `SDD` §5.3 carries the measurement.
    """
    return ToolCall(
        id=f"{HARNESS_CALL_PREFIX}{name.removeprefix(HARNESS_PREFIX)}_{time.time_ns():x}",
        name=name,
        arguments=dict(arguments or {}),
    )


def interrupted_results(
    calls: Sequence[ToolCall], returned: str | None = None
) -> list[Message]:
    """The tool messages that complete a batch an interruption cut short.

    **One answer per call, because the wire requires it**: an assistant message
    whose tool calls are only partly answered is the one history state every
    provider rejects.  A call that had already returned keeps its own text —
    including the first of a cut-off tail, which is why `returned` exists: an
    interruption that lands in the fit after the call ran has the tool's answer
    in hand, and saying it was interrupted would be false.  It goes in
    **unfitted**, because a fit is an await and the interruption is in flight;
    the long result is the true one, and `_fit` is a size decision rather than a
    truth one.  Every call that produced nothing says `INTERRUPTED` — the one
    sentence the loop writes for a call that never answered.

    `returned` belongs to `calls[0]`, because the loop hands over the tail that
    starts at the call it was working on.

    Written by the loop synchronously on its way out: the interruption is in
    flight, and an await here would be cut at its next checkpoint before the
    cleanup finished (`slife.libs.harness.async_tasks` measured the same thing
    for detached writes).
    """
    answers: list[Message] = []
    for index, call in enumerate(calls):
        content = returned if index == 0 and returned is not None else INTERRUPTED
        answers.append(
            Message(role="tool", content=content, tool_call_id=call.id, at=now())
        )
    return answers


@dataclass(frozen=True)
class AutoCall:
    """A tool the harness wants called at an iteration boundary, and its receipt.

    **The one thing `auto` returns**, so that the caller decides *whether*
    something is due and what the call's arguments are, and the loop decides
    how it is written down.  `name` is the tool; the loop runs it out of the
    registry the last request advertised, so the answer in the pair is the
    tool's own.  `arguments` is the call's arguments.

    `channel` and `receipt` describe the *message* the call delivers rather than
    the tool: the loop writes the channel onto the pair's tool message (display
    metadata a record keeps, never a wire field) and echoes both on the
    `MessageCutIn` event.  `announce` false keeps the owner's own input off the
    cut-in stream (the window already draws its submission); folded arrivals
    announce.  `lead` is a prefix the pair's tool result carries before the
    message text (`[RUN-PROMPT:{…}]`), for the run's prompt.
    """

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    channel: str = ""
    receipt: str = ""
    lead: str = ""
    announce: bool = True
    #: Content parts for a media `user` message appended right after the
    #: pair (a submission that carried images: the tool result is text on
    #: every wire, so the words ride it and the pictures follow).
    attach: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class AutoInput:
    """An input the harness writes as a message of its own, not a tool pair.

    The `auto` callback returns this when the selected `input` policy delivers
    inputs as messages (`InputPolicy.input_tool()` is None).  The harness takes
    the message from the inbox itself before returning it, so `text`, `channel`,
    `receipt` and `attach` are the taken message's own; the loop shapes the
    written message with the policy's `input_messages`.
    """

    text: str
    channel: str = ""
    receipt: str = ""
    lead: str = ""
    announce: bool = True
    attach: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class RunResult:
    """What a run produced."""

    text: str
    usage: Usage
    iterations: int
    stop_reason: str
    #: The **last** model call's own usage: the conversation as that call saw
    #: it, which is the size the next request re-sends.  Not derivable from
    #: `usage`, which is a sum over calls and so cannot say how big any one of
    #: them was.  Last, and with no default, so a four-argument construction
    #: fails loudly rather than binding something else.
    last_usage: Usage


def _not_run(call: ToolCall, why: str) -> ToolCall:
    """The call, marked with the sentence its result will be.

    The tool's name is in the sentence because a run carries several calls and
    an opaque `tool_call_id` is not what the model recognises its own mistake
    by.  `ToolRegistry.execute` is what runs the mark into `Error: …` and
    stops the dispatch; this only says which call and why.
    """
    return replace(call, error=f"tool call {call.name!r} was not run: {why}")


class AgentLoop:
    """Runs runs against a backend and a tool registry."""

    def __init__(
        self,
        backend: LLMBackend,
        tools: ToolRegistry,
        *,
        refresh: Callable[[], Awaitable[ToolRegistry]] | None = None,
        approve: Callable[[ToolCall, ApprovalRequest], Awaitable[ApprovalVerdict]]
        | None = None,
        surface: Callable[[ToolCall, dict[str, Any]], Awaitable[tuple[str, bool]]]
        | None = None,
        deliver: Deliver | None = None,
        compress: Compress | None = None,
        media: Callable[
            [ToolCall, Sequence[dict[str, Any]], list[Message]], Awaitable[str]
        ]
        | None = None,
        present: Callable[[list[Message]], list[Message]] | None = None,
        live_id: Callable[[Sequence[Message], int], str] | None = None,
        background_scope: ConversationKey | None = None,
        background: bool = True,
        input: InputPolicy | None = None,
    ) -> None:
        self._backend = backend
        self._tools = tools
        #: How inputs and answers are folded into the message list — the
        #: selected `input` policy (`slife.libs.input`).  The loop asks it for
        #: the shape of a delivered input and of a run's answer; None uses the
        #: shipped `as_tool_pairs` definition, the loop's own default.
        self._input = input if input is not None else shipped_input_policy()
        #: Where the tool list comes from, asked again before every model call.
        #:
        #: Asked per call rather than once per run, and the difference shows
        #: up in a run that takes several iterations: a tool a server grew, or
        #: a server that finished starting, is in the *next* call's list rather
        #: than the next run's.  The loop still does not know what a tool server
        #: is — this is a coroutine that returns a registry, and it is the
        #: server that hands one over.
        self._refresh = refresh
        #: How the harness is asked to confirm one call, or None when nobody can
        #: be.  **The loop does not know whether anyone is watching** (the module
        #: docstring's third promise), so it cannot answer "is there an operator"
        #: itself — it asks the thing that does, and a caller that has nobody to
        #: ask passes None.  None means the model's `_approve` is granted rather
        #: than refused, which is the safe direction: refusing would run "nobody
        #: is here to say yes" into a tool the model can never use.  The request
        #: says *who* is asked (the local window, or a post) and its class; the
        #: verdict says granted, refused, or deferred, and carries the sentence
        #: the model reads when the call did not run.
        self._approve = approve
        #: How a blocking surface is shown and answered, or None when nobody
        #: can see one.  **The same shape as `approve`**: the loop is pure over
        #: the message list and does not know which conversation it runs or
        #: whether a window is showing it — the server does, and it passes None
        #: for an unattended run.  The callback emits the surface on the run's
        #: progress stream and returns the user's action (or a cancellation)
        #: as `(text, ok)`; the loop never reads the surface's `kind`.
        self._surface = surface
        #: Where a background call's result goes when it is ready, or None for a
        #: loop nobody's conversation is behind.  **It is handed in for the same
        #: reason `approve` is**: the loop is a pure function over a message list
        #: and does not know which conversation it is running — the *server*
        #: does, and only the server can put a message back into one
        #: (`slife.libs.harness.handover`).  A background call that nobody is behind keeps its
        #: result in the registry instead, for `check_async` to hand over.
        self._deliver = deliver
        #: The conversation a background call belongs to, as its `(home, agent,
        #: subagent)` key — `check_async`/`cancel_async` answer only inside it.
        #: The loop is still pure over the message list: this is an opaque key
        #: the server bound it with, like `deliver`, and the loop never reads
        #: it except to stamp a task.
        self._background_scope = background_scope
        #: Whether a call may run in the background.  **A one-run loop cannot
        #: carry one**: its result is handed back after the run that asked, and
        #: a task records no later run to receive it.  False refuses the mode
        #: as the call's answer rather than letting it strand work in a registry
        #: no reader reaches (SDD §7.7).
        self._runs_background = background
        #: How a tool result that does not fit is fitted, or None for one that
        #: goes in as it came.  **Handed in for the third time and the same
        #: reason**: the loop does not know which cabinet holds a
        #: conversation's files, and the callback that writes one does
        #: (`slife.libs.harness.dumps`).  None means the result is passed
        #: through, which is the loop's answer to "nobody said otherwise" — and
        #: the cost of that answer is a run that carries whatever the tool
        #: returned, which is a fact about the tool and not about this decision.
        self._compress = compress
        #: How non-text media a tool returned becomes conversation attachments,
        #: or None for a loop with no conversation behind it.  **Handed in for
        #: the same reason `compress` is**: the loop does not know which
        #: conversation's message list it is advancing or which model that
        #: conversation's run runs on — the server does, and it injects the
        #: part into the last user message and answers the note the tool result
        #: keeps.  None leaves the content-block description in the result text
        #: alone, which is the plain result path.
        self._media = media
        #: How the list the model is sent is projected from the list the
        #: conversation holds, or None for the two being one list.  **Handed in
        #: for the fourth time and the same reason**: the loop is handed a list
        #: and advances it, and what a *run* has chosen to hide from its own
        #: later calls is the server's state (`slife.libs.agent.compact`).  None
        #: means nothing was hidden, which is the ordinary run.
        self._present = present
        #: The live message-id scheme the loop's events name messages with, or
        #: None for a loop with none.  **Handed in for `present`'s reason and
        #: one further**: the view a compaction hides is the selected policy's
        #: (`messages.live_context`), and an event's `mid` must be the id that
        #: view annotates and a selection names.  The servers pass their
        #: conversation policy's `live_id`; a bare loop (a test) names none and
        #: its events carry no mid.
        self._live_id = live_id
        #: The bill for the run in flight, and the last completed call's own.
        #: Kept on the loop because **a cancellation has no return value to
        #: carry them**: `run` updates these after each model call and
        #: resets them when a run begins, so the owner of a cancelled run can
        #: still say what it spent (`slife.plugins.agent.state.Outcome.usage`).
        #: On the loop rather than in a callback because the loop is the party
        #: that saw the calls, and a second accounting path would be a second
        #: place to forget one.
        self.usage = Usage()
        self.last_usage = Usage()
        #: **The answer this run completed, even if its last reports were
        #: interrupted.**  Set the moment the final message is in the list and
        #: before the closing events are emitted: a cancellation in those awaits
        #: is a caller who stopped waiting, not a run without an answer, and
        #: the callers folded into it are owed the words the conversation now
        #: holds (`slife.plugins.agent.core` settles them from here).
        self.result: RunResult | None = None
        #: Live-view changes tool bodies queued for this run's observer.  A tool
        #: runs in the server's own request task, not the caller's progress
        #: task, so its event rides this list and the loop emits it in the task
        #: that holds the observer (`view_changed`).
        self._view_events: list[RunEvent] = []

    def _mid(self, messages: Sequence[Message], index: int) -> str:
        """The live id the policy gives the message at *index*, or `""`."""
        if self._live_id is None:
            return ""
        return self._live_id(messages, index)

    def view_changed(self, event: RunEvent) -> None:
        """Queue a live-view change for this run's observer.

        **The loop emits it, not the tool body.**  A tool call crosses the hub
        into this server's request task, whose FastMCP context is not the
        caller's progress stream; the loop is the one task holding the
        observer, and it drains this queue right after the call returns.
        """
        self._view_events.append(event)

    async def _emit_view_changes(self, observer: RunObserver) -> None:
        """Deliver the view changes tool bodies queued since the last call."""
        while self._view_events:
            await emit(observer, self._view_events.pop(0))

    async def _retool(self) -> None:
        """Ask where the tools come from, before a model call.

        A refresh that fails is deliberately *not* swallowed: the tool list is
        what the call is made with, and calling a model with the last
        iteration's list because the hub is unreachable would be a silently
        wrong request rather than a failed run.
        `slife.libs.plugin.protocol.open_server` is where that rule is argued.
        """
        if self._refresh is not None:
            self._tools = await self._refresh()

    def tools_tokens(self) -> int:
        """Estimated tokens the advertised tool list adds to this request.

        The schemas ride every model call (`self._tools.specs`) and the
        provider counts them in `prompt_tokens`; a policy that bounds the
        request against the window charges them beside the messages.
        """
        return estimate_tools_tokens([spec.to_wire() for spec in self._tools.specs])

    def declares(self, name: str) -> bool:
        """Whether this run's tool list carries *name*.

        The harness asks before auto-invoking a tool whose body it would
        otherwise write a pair for: a hub whose build does not carry the tool
        does not advertise it, and the run runs on what it has rather than
        writing an error pair at every boundary.  Where the name is in
        `REQUIRED_AUTOLOAD`, this answers True.
        """
        return self._tools.spec_of(name) is not None

    async def run(
        self,
        messages: list[Message],
        observer: RunObserver = NULL_OBSERVER,
        *,
        auto: Callable[[], Awaitable[AutoCall | AutoInput | None]] | None = None,
        folded: Callable[[], tuple[str, str] | None] | None = None,
        folded_commit: Callable[[int], None] | None = None,
        injected: Callable[[], int] | None = None,
    ) -> RunResult:
        """Run one run against *messages*, appending as it goes, and return its answer.

        `messages` is mutated in place: the loop appends the auto-call pairs,
        every assistant message and every tool result.  Whoever owns the list
        owns the conversation's lifetime and bounds — the agent server's
        resident loop.  How the run's input and answer are written is the
        selected `input` policy's: under `as_tool_pairs` the input arrives
        through the `_check_new_input` auto call and the run closes with the
        `_check_new_answer` pair; under `basic` the input is a `user` message
        the harness writes from an `AutoInput`, and the run closes with the
        plain assistant answer.

        **The auto-invoke drains.**  `auto` is awaited at the top of every
        iteration until it answers `None`; each `AutoCall` becomes a harness
        tool pair (the call made the way the model's own calls are made, through
        `self._tools`), and each `AutoInput` becomes the messages the selected
        `input` policy writes for it.  The first boundary is therefore the
        input delivery → `_context_select` → `_context_trim`, in that order:
        the input enters the list before the rebuild decision reads it.
        """
        # **A new bill, before anything can be spent on it.**  Left over from
        # the previous run, these would bill this one for a cancellation that
        # lands before its first call returns — the exact case they exist for.
        self.usage = Usage()
        self.last_usage = Usage()
        self.result = None
        self._view_events.clear()

        total_usage = Usage()
        last_usage = Usage()

        # The run ends when the model stops asking for tools; the counter only
        # numbers the calls for the events and the result.
        iteration = 0
        while True:
            iteration += 1
            # **The call is made before either half is written**, because the
            # pair's text *is* the tool's answer — there is nothing to write
            # until it has answered.  Putting the one `await` in front of both
            # appends rather than between them is what keeps the pair
            # unsplittable: an interruption in the gap would leave an assistant
            # message whose call is never answered, the one history state every
            # provider rejects.  This way a cancellation during the call leaves
            # no pair at all, and whatever the call consumed is still in hand to
            # be run as its own run.
            #
            # The registry returns a failure as text (`ToolRegistry.execute`
            # never raises), so there is no case where a failure has to be
            # *recorded* with the call it was written for: everything that can
            # come back is an answer.
            while auto is not None and (wanted := await auto()) is not None:
                if isinstance(wanted, AutoInput):
                    # **An input the policy writes as a message of its own**, not
                    # a tool pair: the harness has already taken it from the
                    # inbox, so it is delivered once the policy's messages are in
                    # the list.
                    first = len(messages)
                    messages.extend(
                        self._input.input_messages(
                            text=wanted.text,
                            channel=wanted.channel,
                            lead=wanted.lead,
                            attach=wanted.attach,
                            at=now(),
                        )
                    )
                    mids = tuple(
                        self._mid(messages, index)
                        for index in range(first, len(messages))
                    )
                    if folded_commit is not None:
                        folded_commit(injected() if injected is not None else 0)
                    if wanted.announce:
                        built = messages[first:]
                        await emit(
                            observer,
                            MessageCutIn(
                                text=wanted.text,
                                channel=wanted.channel,
                                receipt=wanted.receipt,
                                mids=mids,
                                as_user=bool(built) and built[0].role == "user",
                            ),
                        )
                    continue
                call = harness_call(wanted.name, wanted.arguments)
                before = injected() if injected is not None else 0
                text, _ok = await self._tools.execute(call)
                took = injected is None or injected() > before
                # A live-context edit the auto call made is announced first,
                # in the caller's own task.
                await self._emit_view_changes(observer)
                input_tool = self._input.input_tool()
                delivers_input = input_tool is not None and wanted.name == input_tool
                # **A person's message is not tool output.**  Every other auto
                # result (the `_context_select` / `_context_trim` reports) is
                # fitted like a tool result; an input delivery is the message
                # itself and is written verbatim, never compressed or dumped by
                # the `messages.tool_result` policy.  The run's prompt lead,
                # when asked for, prefixes the written content and is stripped
                # before the message is saved.
                fitted = text if delivers_input else await self._fit(call, text)
                found = folded() if took and folded is not None else None
                channel, receipt = (
                    found if found is not None else (wanted.channel, wanted.receipt)
                )
                if delivers_input:
                    # The selected input policy owns the pair's shape.
                    first = len(messages)
                    messages.extend(
                        self._input.input_messages(
                            text=fitted,
                            channel=channel if took else "",
                            lead=wanted.lead,
                            attach=wanted.attach,
                            at=now(),
                            call=call,
                        )
                    )
                    pair_mids = (
                        self._mid(messages, first),
                        self._mid(messages, first + 1),
                    )
                else:
                    written = with_lead(fitted, wanted.lead) if wanted.lead else fitted
                    messages.append(
                        Message(
                            role="assistant", content=None, tool_calls=[call], at=now()
                        )
                    )
                    messages.append(
                        Message(
                            role="tool",
                            content=written,
                            tool_call_id=call.id,
                            channel=channel if took else "",
                            at=now(),
                        )
                    )
                    if wanted.attach:
                        messages.append(
                            Message(role="user", content=list(wanted.attach), at=now())
                        )
                    pair_mids = (
                        self._mid(messages, len(messages) - 2),
                        self._mid(messages, len(messages) - 1),
                    )
                if took and folded_commit is not None:
                    folded_commit(injected() if injected is not None else 0)
                if took:
                    if wanted.announce:
                        await emit(
                            observer,
                            MessageCutIn(
                                text=text,
                                channel=channel,
                                receipt=receipt,
                                mids=pair_mids,
                            ),
                        )
                elif not delivers_input:
                    # A harness auto call that delivers no message still has an
                    # answer the person should see.
                    await emit(observer, MessageCutIn(text=text, mids=pair_mids))
            # The tool list goes with the call, so it is asked for with the
            # call.  `specs` is read after this and never cached across
            # iterations.
            await self._retool()
            # **The projection is the model's, the list is the record's.**  A
            # run that compacted hides messages here and nowhere else; the
            # list the loop appends to and the run's saved row are all the
            # same list they were before.
            stream = self._backend.stream(
                messages if self._present is None else self._present(messages),
                self._tools.specs,
            )

            # Phase A: exhaust the stream before doing anything with it.  A tool
            # must not run inside this loop -- that would hold the provider's
            # response stream open across the tool call, risking its read
            # deadline and pinning a socket for no reason.
            try:
                await self._drain(stream.chunks, observer)
            except asyncio.CancelledError:
                # **The result is an awaitable nobody will await now.**  A
                # coroutine left unawaited is reported at collection as one that
                # was never awaited; closing it is the honest end of a call the
                # run abandoned.  A Future has no `close` and is already owned
                # by whoever made it.
                close = getattr(stream.result, "close", None)
                if callable(close):
                    close()
                raise

            result = await stream.result
            total_usage = total_usage + result.usage
            # Published before the batch below can be interrupted, so a
            # cancellation after this call still reports what the call cost.
            self.usage = total_usage
            self.last_usage = result.usage
            last_usage = result.usage

            if not result.tool_calls:
                # **An answer with nothing in it is a failed run, not a
                # verdict.**  A provider can legitimately stop without saying
                # anything, and that result has the same shape as a call that
                # produced nothing at all.  The run's product is its answer:
                # an empty one leaves nothing to show, nothing to record, and
                # no word in the conversation, so it fails and says so rather
                # than succeeding silently (SDD §5.1, Appendix C).  Whitespace
                # alone is nothing too — it renders blank.
                if not result.text.strip():
                    raise RuntimeError(
                        f"{self._backend.name} answered with no text and no "
                        f"tool call (stop reason {result.stop_reason or 'none'!r}), "
                        "so the run has no answer to show or record"
                    )
                # **The selected `input` policy closes the run.**  Under
                # `as_tool_pairs` the answer enters as the `_check_new_answer`
                # pair's tool result, the mirror of `_check_new_input`; under
                # `basic` it is the plain final assistant message.
                messages.extend(
                    self._input.answer_messages(
                        text=result.text,
                        thinking=result.thinking,
                        reasoning=result.reasoning or None,
                        at=now(),
                    )
                )
                # **The result is held before the reports are sent.**  The
                # answer is already in the conversation, so a cancellation in
                # either await below is a caller who stopped waiting — not a
                # run without an answer.  The folded senders parked behind this
                # one read it from here (`slife.plugins.agent.core`).
                final = RunResult(
                    text=result.text,
                    usage=total_usage,
                    last_usage=last_usage,
                    iterations=iteration,
                    stop_reason=result.stop_reason or "stop",
                )
                self.result = final
                # **The bar's context figure, once per model call.**  It is the
                # last call's own size, and a run that takes several calls grows
                # with each; without this report the bar would hold the previous
                # run's number for the whole run.  Emitted after the answer is
                # in the list, so a cancellation in this await cannot lose the
                # answer the call produced (the batch path below has its own
                # guard).
                await emit(observer, UsageReported(last_usage=result.usage))
                await emit(
                    observer,
                    RunFinished(
                        text=result.text,
                        usage=total_usage,
                        last_usage=last_usage,
                        iterations=iteration,
                        stop_reason=result.stop_reason or "stop",
                    ),
                )
                return final

            answer = Message(
                role="assistant",
                content=result.text or None,
                # Kept on the message rather than only streamed at the
                # reader: it is part of what the model said, and the run
                # log is where a conversation is read back from.  Whether it
                # goes to the model again is the provider adapter's decision
                # and not this one: `Message.to_wire` carries it, the openai
                # server re-sends it as DeepSeek's `reasoning_content`, the
                # anthropic server as a `thinking` block, and the responses
                # server drops it because that shape has nowhere to put it
                # (`Message.thinking`).
                thinking=result.thinking,
                reasoning=result.reasoning or None,
                tool_calls=list(result.tool_calls),
                at=now(),
            )

            # **The report goes out before the batch runs**, so the bar moves
            # when the call ended rather than when its tools have finished — a
            # tool can take minutes.  This is an await between a completed call
            # and the batch that writes it down, so a cancellation in it
            # completes the batch the way the batch loop's own cancellation path
            # does: none of the calls ran, and `INTERRUPTED` is the sentence that
            # promises no result is coming.
            try:
                await emit(observer, UsageReported(last_usage=result.usage))
            except asyncio.CancelledError:
                messages.append(answer)
                messages.extend(interrupted_results(result.tool_calls))
                raise

            # Phase B: run the whole batch, and write it down only once every
            # call of it has an answer.
            #
            # **The assistant message and its answers are appended together,
            # with no await between them.**  An assistant message whose calls are
            # only partly answered is the one history state every provider
            # rejects.  `_fit` is the caller's own callback, so it is the
            # iteration that can fail (a cabinet that will not open), and a
            # failed run keeps its messages: appending the message before its
            # answers would fail every later run until the conversation was
            # rebuilt.
            #
            # **An interruption is completed rather than dropped**, a different
            # rule from the failure above: nothing downstream could reconstruct
            # the answers the batch had already produced, and a run the person
            # asks to continue cannot resume from a question alone.  The
            # completed batch is the one thing that survives the run, and the
            # agent server keeps it (`send_message`'s cancellation repair).
            #
            answers: list[Message] = []
            cutins: list[tuple[str, str, str, tuple[str, ...]]] = []
            took_any = False
            for index, call in enumerate(result.tool_calls):
                text: str | None = None
                #: Filled by `_one` *before* it emits its closing event, because
                #: a cancellation can land in that emit: the call has returned by
                #: then, and the batch must keep its answer.
                answered: list[tuple[str, bool]] = []
                before = injected() if injected is not None else 0
                # **The live ids the exchange will carry once the batch is
                # appended.**  The suffix is preserved across a rebuild, so the
                # offset from the opening stays the same while the calls run.
                assistant_mid = self._mid(messages, len(messages))
                result_mid = self._mid(messages, len(messages) + 1 + index)
                try:
                    text, _ok = await self._one(
                        call,
                        observer,
                        iteration,
                        answered,
                        messages,
                        mid=assistant_mid,
                        result_mid=result_mid,
                    )
                    fitted = await self._fit(call, text)
                except asyncio.CancelledError:
                    # **The batch is completed on the way out, not dropped.**
                    # Calls that already ran keep their answers, a call whose fit
                    # — or whose closing event — was cut keeps the text it had
                    # returned, and every call that produced nothing says so.  The
                    # appends have no await between them: the interruption is in
                    # flight, and the next checkpoint would cancel this cleanup
                    # before it was written.
                    returned = answered[0][0] if answered else text
                    # **A take is a delivery only when the batch writes its
                    # words.**  `returned is not None` means the call answered
                    # before the interruption, so `interrupted_results` writes
                    # that text (and its channel) as the call's result — the
                    # take is in the conversation.  `returned is None` writes
                    # `INTERRUPTED` instead: committing that take would tell its
                    # parked sender it was folded in with no text, and the
                    # words would be in neither the inbox nor the record.  It
                    # stays undelivered, so its caller runs its own run.
                    after = injected() if injected is not None else before
                    took_now = folded is not None and after > before
                    wrote_take = took_now and returned is not None
                    cut_in_channel = ""
                    if wrote_take and folded is not None:
                        found = folded()
                        if found is not None:
                            cut_in_channel, _receipt = found
                    if took_now:
                        took_any = True
                    tail = interrupted_results(result.tool_calls[index:], returned)
                    # **The taken message's channel rides its answer here too**,
                    # the same display metadata the success path writes below:
                    # a cut-in folded just before the interruption is a message
                    # the conversation holds, and a rebuilt transcript draws its
                    # line from this field — without it the line wears the
                    # window's bubble (`slife.tui.restore`), as though the
                    # person had typed it there.
                    tail[0].channel = cut_in_channel
                    answers.extend(tail)
                    messages.append(answer)
                    messages.extend(answers)
                    # **The pair is written, so its written takes are
                    # deliveries — and only those.**  A take the interrupted
                    # call answered for is in the batch; one whose call wrote
                    # `INTERRUPTED` is not, and stays undelivered for its own
                    # run.
                    if took_any and folded_commit is not None:
                        folded_commit(after if wrote_take else before)
                    raise
                channel = ""
                receipt = ""
                took = False
                if folded is not None and injected is not None and injected() > before:
                    found = folded()
                    if found is not None:
                        channel, receipt = found
                    took = True
                answers.append(
                    Message(
                        role="tool",
                        content=fitted,
                        tool_call_id=call.id,
                        channel=channel,
                        at=now(),
                    )
                )
                if took:
                    took_any = True
                    cutins.append(
                        (
                            text or "",
                            channel,
                            receipt,
                            (assistant_mid, result_mid),
                        )
                    )
            messages.append(answer)
            messages.extend(answers)
            # **The commit follows the pair, and the whole batch is the pair.**
            # Marking delivered inside the per-call loop would be before the
            # appends: a later call's `_fit` raising would lose every answer in
            # the batch while the person's message stayed marked delivered, so
            # its caller would be answered as folded with words the conversation
            # never received.
            if took_any and folded_commit is not None:
                folded_commit(injected() if injected is not None else 0)
            # After the batch is in the conversation, as the auto path's event
            # is after its pair: a screen is told about a message the
            # conversation already holds, and a rebuilt transcript can draw the
            # same line from the channel on the tool message.
            for cutin_text, cutin_channel, cutin_receipt, cutin_mids in cutins:
                await emit(
                    observer,
                    MessageCutIn(
                        text=cutin_text,
                        channel=cutin_channel,
                        receipt=cutin_receipt,
                        mids=cutin_mids,
                    ),
                )

    async def _one(
        self,
        call: ToolCall,
        observer: RunObserver,
        iteration: int,
        answered: list[tuple[str, bool]],
        messages: list[Message],
        *,
        mid: str = "",
        result_mid: str = "",
    ) -> tuple[str, bool]:
        """Run one call the way its own meta-parameters asked, and report it.

        The whole of one call sits here — the strip, the gate, the clock, the
        two events — because each of those is a fact about *this* call and the
        order between them is the thing that is easy to get wrong:

        `iteration` is the loop's own counter, and it is here for the same
        reason: the event that opens the call carries it so the panel can say
        which iteration of the run this is (shown as `(3)` in the panel), and
        this is the only place that knows both the call and the iteration it
        was made in.

        * **Nothing is announced before the gate answers.**  A call the operator
          refused never happened as far as the transcript is concerned, and the
          reason is the display — a panel that appeared and then said "denied"
          would have told a reader the tool ran.
        * **A call that cannot be run is answered before it is announced.**  Its
          arguments could not be read, or its `_timeout` is not a positive,
          finite number; the tool is never reached, and the error is the call's
          result (`ToolRegistry.execute`).
        * **The clock starts after the announcement**, so a call's duration is
          the call and not the time somebody spent deciding.
        * **The call is announced with the arguments the model wrote**, including
          the meta-parameters, while the dispatch carries the stripped copy:
          what a reader sees is what the model said, and what the tool sees is
          what the tool takes.

        `answered` is filled with the pair **before** the closing event is
        emitted.  That event is an await, so a cancellation can land in it after
        the tool has returned; the caller completes the interrupted batch from
        this list, and without it the answer a tool really produced would be
        written down as `INTERRUPTED` — telling the model a call that ran never
        answered, and inviting it to run a side effect twice.
        """
        # **A call this system cannot run is answered, not announced.**  Its
        # arguments could not be read at the hop that decoded it, or its
        # `_timeout` is not a positive, finite number; either way the tool is
        # never reached and the sentence is the call's result (SDD Appendix C).
        # `execute` is what spells the refusal, so there is one copy of it.
        if call.error is not None:
            return await self._tools.execute(call)

        arguments, meta = split_meta(call.arguments)
        if is_harness(call.name):
            # **The harness's tools take none of the meta-parameters.**  They
            # are the machinery's calls, and backgrounding or gating one is not
            # a model's decision to make.  The schema does not offer them
            # (`tools.advertised`); this is the same rule for a model that wrote
            # them anyway — and it is what keeps a `_check_new_input` from
            # running in the background, where its take could be credited to
            # whichever foreground call was running when it landed.
            meta = Meta(timeout=None, background=False, approval=None)
        if meta.timeout_error is not None:
            return await self._tools.execute(_not_run(call, meta.timeout_error))
        if meta.approval_error is not None:
            return await self._tools.execute(_not_run(call, meta.approval_error))
        if meta.background and not self._runs_background:
            # **The model asked for a result no run can receive.**  A task is
            # one run; its `check_async`/`cancel_async` are served by another
            # process, so a backgrounded call would run here and its result
            # would be stranded in this process's registry.  Refusing is the
            # schema's rule rather than the prompt's; the next call without
            # `_async` runs normally.
            return await self._tools.execute(
                _not_run(
                    call,
                    "this run is one run, so a background call's result would "
                    "have nowhere to land; call the tool without `_async`.",
                )
            )
        # **A name outside the list is resolved before the timeout is bound**,
        # because whether the tool declares its own `timeout` is a fact about
        # its schema, and a tool this request did not carry has no schema here
        # yet.  `acquire` is the caller's hook that loads a catalogued name;
        # when the hub will not, the name is left to `execute`'s unknown path.
        if self._tools.spec_of(call.name) is None:
            await self._tools.acquire(call.name)
        # The tool's own schema decides who enforces the deadline, so the number
        # is put where it will be read and what is left for this method is
        # whatever nobody else took (`slife.libs.agent.tools.bind_timeout`).
        bound, timeout_error = bind_timeout(
            arguments, self._tools.spec_of(call.name), meta.timeout
        )
        if timeout_error is not None:
            return await self._tools.execute(_not_run(call, timeout_error))
        dispatch = replace(call, arguments=arguments)

        # **The approval sees the call the tool will run**, not the model's
        # `_approve` spelling: `dispatch` is the stripped copy.  The verdict's
        # own sentence is the call's answer when it is not granted; a refusal
        # that says nothing keeps the one sentence every refusal used.
        if meta.approval is not None and self._approve is not None:
            verdict = await self._approve(dispatch, meta.approval)
            if not verdict.approved:
                logger.info("tool_denied name=%s", call.name)
                return verdict.text or DENIED, False

        await emit(
            observer,
            ToolCallStarted(
                call.id,
                call.name,
                call.arguments,
                iteration=iteration,
                mid=mid,
            ),
        )
        # Timed here because this is the only place that knows when the call ran:
        # the event reports the measured duration, and a placeholder would leave
        # the transcript unable to show a real one whatever it did with it.
        started = time.monotonic()
        if meta.background:
            answer = await self._background(dispatch, bound)
        else:
            answer = await self._foreground(dispatch, bound)
        # **The clock stops before the user is asked.**  A surface's wait is
        # the person's time, not the tool's; the panel says how long the call
        # took, and a form somebody read for a minute is not a slow tool.
        elapsed_ms = int((time.monotonic() - started) * 1000)
        await self._emit_view_changes(observer)
        if answer.surface is not None and answer.blocking:
            if self._surface is None:
                # **No window is not a silent drop.**  An unattended channel
                # cannot answer a surface; refusing says so to the model rather
                # than letting it believe the user saw one.
                answer = ToolAnswer(
                    "Error: this run has no window that can show a surface; "
                    "ask the user to open the TUI.",
                    False,
                )
            else:
                text, ok = await self._surface(call, answer.surface)
                answer = ToolAnswer(text, ok)
        text, ok = answer.text, answer.ok
        if answer.media and self._media is not None:
            # **The non-text half of the result.**  A media-bearing tool result
            # stays text on the wire; its parts go on the last user message
            # through the server's handler and the handler's note is appended
            # to the tool result so the model reads what happened to them.
            try:
                note = await self._media(dispatch, answer.media, messages)
            except Exception as exc:  # noqa: BLE001 - an attachment must not lose a result
                logger.warning(
                    "tool %s: media could not be attached: %s", dispatch.name, exc
                )
                note = f"[attachment not attached: {type(exc).__name__}: {exc}]"
            if note:
                text = f"{text}\n{note}" if text else note
        # Recorded before the event, because the event can be cancelled: the
        # call has returned, and the interruption's repair reads this.
        answered.append((text, ok))
        await emit(
            observer,
            ToolCallFinished(
                call_id=call.id,
                name=call.name,
                ok=ok,
                result_preview=preview(text),
                result_chars=len(text),
                elapsed_ms=elapsed_ms,
                mid=result_mid,
            ),
        )
        # **One line per *foreground* tool call.**  A background call has not run
        # yet when its id is returned, and `slife.libs.harness.async_tasks` logs
        # its own schedule and finish.  Arguments are deliberately absent — they
        # can hold a path, a message or a credential, and the name and duration
        # are what a trace needs.
        if not meta.background:
            logger.info(
                "tool_call name=%s ok=%s elapsed_ms=%d result_chars=%d",
                call.name,
                ok,
                elapsed_ms,
                len(text),
            )
        return text, ok

    async def _fit(self, call: ToolCall, text: str) -> str:
        """What the conversation carries for one result: the result, or its window.

        **The harness's move and not the tool's**, which is why it is a callback
        the caller injects rather than anything this module decides: the bound
        is `messages.tool_result.bytes`, and the party that writes the dump and knows
        where it went is the agent server.  The loop hands over the call and the
        text and takes back what to append.  A loop with no callback hands the
        result on unchanged: the same None-means-nobody-said rule `approve` and
        `deliver` follow, and the cost of it is a run whose size is whatever
        the tool returned.

        **Two callers, and one window.**  The ordinary one is the iteration loop
        below, where the fit happens after the call is announced and before the
        result is appended — the one moment that is both, so the panel's account
        of the call is the tool's own answer (`ToolCallFinished` carries its
        length and its head) while what enters the conversation is what the model
        will read back later.  The other is a **background** call's hand-back
        (`_background`), which is the same result arriving by a different road:
        it becomes a message in a later run rather than a tool message in this
        one, and so takes this same fit.
        """
        if self._compress is None:
            return text
        return await self._compress(call, text)

    async def _foreground(self, dispatch: ToolCall, bound: float | None) -> ToolAnswer:
        """Run a call this run is waiting on, or say it took too long.

        `bound` is None for every call nobody asked about, and that is the
        ordinary case rather than a gap: a tool is a real action somewhere else,
        and cutting one off is a thing that has to be *asked for*.  Cancellation
        is what a bound is here — the await is cancelled where it stands, and
        what the far end does about a cancelled call is its own business
        (`slife.libs.agent.tools` keeps the result a string, so the sentence below is this
        method's to write and cannot be a tool's).
        """
        if bound is None:
            return await self._tools.execute_answer(dispatch)
        try:
            async with asyncio.timeout(bound):
                return await self._tools.execute_answer(dispatch)
        except TimeoutError:
            logger.warning("tool_timeout name=%s timeout=%s", dispatch.name, bound)
            return ToolAnswer(timed_out(dispatch.name, bound), False)

    async def _background(
        self,
        dispatch: ToolCall,
        bound: float | None,
    ) -> ToolAnswer:
        """Hand a call to the background, and answer the id the model polls.

        **The bound applies only when the model asked for one.**  Backgrounding
        exists to escape the bounds a foreground call is subject to, so applying
        the foreground's anyway would undo the thing that was asked for.  A tool
        with its own `timeout` argument has already been handed the number; a
        tool without one is wrapped when the model named a number and runs bare
        when nobody did — the same mapping the foreground path uses, which is
        why this method takes `bound` rather than deciding anything.

        **The window reaches this road too.**  A background call's result arrives
        as a *message* — a run of its own, several runs later — which is the
        one road a tool result takes that the iteration loop's fit does not
        cover, so without this the whole output would enter the conversation and
        its run log and be carried by every later request: one call's answer
        would be bounded or unbounded depending only on whether the background
        delivery landed.  The fit here is the same `_fit`, over the same result,
        so what enters the conversation is bounded the same way — and it is
        applied to the *body* only, at the far end
        (`slife.libs.harness.async_tasks.hand_back`), because the marker and the
        sentence that name the call this answers are not something a window may
        take away.
        """

        async def fit(body: str) -> str:
            """What the conversation carries for this result, decided when it lands."""
            return await self._fit(dispatch, body)

        # **The call's own id and name go with it**, because nothing else can
        # supply them later: `check_async` is given a task id and nothing else —
        # a call the model makes an iteration or a run afterwards is carrying
        # none of
        # this — and a result that cannot say which call it answers is one the
        # model has to match up from memory.
        task_id = schedule(
            self._timed(dispatch, bound),
            call_id=dispatch.id,
            tool=dispatch.name,
            deliver=self._deliver,
            fit=fit,
            scope=self._background_scope,
        )
        # The sentence goes under the marker the registry wrote
        # (`slife.libs.harness.async_tasks.started`): the sentence is what the model acts on,
        # and the marker is what a screen and a reader of the transcript pair
        # this call's two halves by.
        return ToolAnswer(
            started(
                task_id,
                dispatch.id,
                dispatch.name,
                delivered=self._deliver is not None,
            ),
            True,
        )

    async def _timed(self, dispatch: ToolCall, bound: float | None) -> tuple[str, bool]:
        """One background call's answer, under the model's own bound if it set one.

        Separate from `_background` only because the clock has to run *inside*
        the scheduled task: the bound fires long after `_background` has returned
        the task id, so a `wait_for` around the schedule would be a bound on
        nothing.  That is also why the timeout is caught here rather than left to
        `slife.libs.harness.async_tasks._runner`: what escapes a task is rendered as
        `Error: {type}: {exc}`, and a bare `TimeoutError` carries no message — so
        without this the conversation would read `Error: TimeoutError: ` where
        the foreground path says which tool broke which bound.  **The same
        sentence, from the same builder** (`timed_out`), because a bound that
        fired is one fact and it must not read two ways.
        """
        if bound is None:
            return await self._result(dispatch)
        try:
            return await asyncio.wait_for(self._result(dispatch), timeout=bound)
        except TimeoutError:
            logger.warning("tool_timeout name=%s timeout=%s", dispatch.name, bound)
            return timed_out(dispatch.name, bound), False

    async def _result(self, dispatch: ToolCall) -> tuple[str, bool]:
        """One call's answer, as its text *and* whether it worked.

        **The pair travels, and a fact spelled as a prefix is a fact nothing
        guarantees.**  `_ok` cannot be read off the text: a failure is text by
        the time it reaches here (`ToolRegistry.execute` renders one), so the
        `Error` the string starts with would have to *be* the fact, and
        `slife.libs.harness.async_tasks` read the prefix.  An answer that
        legitimately begins "Error" reads as a failure, and a tool that failed
        without that prefix (the registry's `ok=False` path has more than one
        spelling) reads as a success.  `execute` already answers the pair.
        """
        return await self._tools.execute(dispatch)

    async def _drain(self, chunks: AsyncIterator[Chunk], observer: RunObserver) -> None:
        """Forward a stream's chunks to the observer, closing it either way.

        The `finally` matters on cancellation: an abandoned async generator
        keeps whatever the provider left open.  Closing is best-effort — a
        close can raise for the provider's own reasons, and that must not mask
        the cancellation that is unwinding this — while closing an already
        exhausted generator is a no-op.
        """
        try:
            async for chunk in chunks:
                # Reasoning is forwarded as its own kind, never merged into the
                # answer: it is the model talking to itself, and a transcript
                # that mixes the two is unreadable in a way that is hard to
                # notice and impossible to undo.
                if chunk.thinking:
                    await emit(observer, ThinkingDelta(chunk.thinking))
                if chunk.text:
                    await emit(observer, TextDelta(chunk.text))
        finally:
            aclose = getattr(chunks, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001 - closing must not mask a cancel
                    logger.debug("closing the chunk stream failed", exc_info=True)
