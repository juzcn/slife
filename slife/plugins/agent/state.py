"""The in-memory state one agent server holds: a conversation and its runs.

`Loop` is one conversation and everything that makes it a thing; `Pending` is a
submission waiting for the resident loop; `Outcome` is what one run did; `Reply`
is the terminal item on a submission's event queue.  They are the vocabulary
the rest of this plugin shares — the core that runs the resident loop, the
recorder that writes its messages, and the membership that removes a subagent's
whole directory — so they live here rather than in any one of them.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from slife.libs.agent.loop import AgentLoop, RunResult
from slife.libs.agent.messages import Message, Usage
from slife.libs.input.contract import InputPolicy
from slife.libs.live_context.contract import MessagesPolicy


@dataclass(eq=False)
class Pending:
    """A message submitted to a conversation, waiting for the resident loop.

    It is held in the conversation's `inbox` until the resident loop claims it
    as a run's owner (or a running run folds it in through `_check_new_input`).
    Its `outbox` carries the run's progress events and ends with a `Reply` (or
    an `ErrorReply`) — the resident loop pushes, `send_message` drains and
    forwards to the caller's progress stream.

    `eq=False` because the inbox is a queue of *submissions* and not of values.
    """

    prompt: str
    images: list[str]
    channel: str
    watched: bool = False
    receipt: str = ""
    #: Set by the run that folded this message into itself, once that run
    #: produced a result; `delivered` records the fold into the conversation.
    result: RunResult | None = None
    delivered: bool = False
    model: str = ""
    #: The caller's progress stream and terminal reply; `listening` is false
    #: once the caller went away (the loop stops pushing events to it).
    outbox: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    listening: bool = True
    #: Set when the caller cancelled while this submission was still queued.
    cancelled: bool = False
    #: The image content parts this message carries, resolved by the run that
    #: owns it and attached as a media `user` message after its input pair.
    media: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Reply:
    """The terminal item a submission's event queue ends with."""

    payload: dict[str, Any]


@dataclass(frozen=True)
class ErrorReply:
    """The terminal item a failed run puts on its owner's queue."""

    text: str


@dataclass
class Outcome:
    """What one run did, filled in even when it was cancelled.

    `messages` is the slice of the live list this run appended, taken after any
    repair, so it is what the run is answerable for.
    """

    messages: list[Message] = field(default_factory=list)
    result: RunResult | None = None
    usage: Usage = field(default_factory=Usage)
    last_usage: Usage = field(default_factory=Usage)
    #: Sources this run was handed that could not be attached, in the caller's
    #: words.
    refused: list[str] = field(default_factory=list)
    #: The model this run *ran on*, taken when it started (a `model_switch`
    #: while it runs moves the next run only).
    model: str = ""
    started_at: str = ""
    completed_at: str = ""
    elapsed: float = 0.0
    #: The inbox entries this run folded in, kept so a record that is refused
    #: can un-answer them.
    folded: list[Pending] = field(default_factory=list)


@dataclass(frozen=True)
class RunModel:
    """The model facts one run is fixed to, taken before its first await."""

    reference: str = ""
    provider: str = ""
    api: str = ""
    model_id: str = ""
    prompt_window: int = 0
    accepts_images: bool = True
    accepts_documents: bool = False
    accepts_audio: bool = False


@dataclass(eq=False)
class Loop:
    """One conversation, and everything that makes it a thing.

    `subagent` is part of the identity rather than a label on it: two keys
    differ exactly when their pairs differ, and the pair is what the inbox, the
    resident loop and the write to the db are each scoped to.
    """

    agent: str
    subagent: str
    model: str
    #: The prompt budget: the model's window minus the completion the request
    #: asks for (`ModelSettings.prompt_window`).
    prompt_window: int
    #: The context policy this conversation started on.
    policy: MessagesPolicy
    #: The `messages.live_context` surface's shared `compact_at`, snapshotted
    #: with the policy when the conversation starts.
    compact_at: float
    #: The input-folding strategy the conversation opened under (`input`
    #: surface): the opening head was rendered with it and every run of this
    #: conversation writes its inputs and answers the same way.
    input_policy: InputPolicy
    messages: list[Message]
    last_used: float
    inbox: deque[Pending] = field(default_factory=deque)
    #: Whether this conversation has been put back on the context it had when it
    #: last stopped.
    restored: bool = False
    #: The entries the running run has folded in, in the order it took them.
    injected: list[Pending] = field(default_factory=list)
    #: The selected kind's live state (`slife.libs.live_context.contract`):
    #: the saved keep-list and the run-scoped working fields.
    live_state: Any = None
    #: Whether this conversation is an organization run, from the post its
    #: claim holds.
    org_mode: str = "classic"
    #: The post and profile this conversation's current system prompt was
    #: rendered with.
    post: str = ""
    post_profile: str = ""
    #: When the staffing snapshot this conversation's prompt was rendered from
    #: last changed.
    roster_stamp: tuple[int, int] | None = None
    #: The domain the taken profile meets in.
    staffing_mesh: tuple[str, int, str, str] | None = None
    #: **Set when this conversation has been removed.**  A message already
    #: queued on the loop is answered as undeliverable rather than recreating
    #: the removed directory.
    removed: bool = False
    #: The conversation's resident loop task, started on the first message and
    #: cancelled by reset / reap / removal / close.
    resident: asyncio.Task | None = None
    #: Set when a submission joins `inbox`; the resident loop waits on it when
    #: the conversation is idle.
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    #: Set while no run is active (and at the start), awaited by `wait_idle`.
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    #: The Pending whose run is executing, or None when idle.
    active: Pending | None = None
    #: The task running the current run (the resident loop's child task).
    run_task: asyncio.Task | None = None
    #: The token of the run executing on this loop, or empty when idle.
    run_token: str = ""
    #: The loop running this run, or None when the conversation is idle.
    live: AgentLoop | None = None
    #: How this conversation reaches its model, resolved when it started.
    provider: str = ""
    api: str = ""
    model_id: str = ""
    accepts_images: bool = True
    accepts_documents: bool = False
    accepts_audio: bool = False
    #: The run's own copy of every fact `model_switch` moves.
    run: RunModel = field(default_factory=RunModel)

    def __post_init__(self) -> None:
        self.idle.set()

    @property
    def run_model(self) -> str:
        """The reference this run started on."""
        return self.run.reference

    @property
    def run_prompt_window(self) -> int:
        """The prompt budget this run was sized against."""
        return self.run.prompt_window

    @property
    def run_accepts_images(self) -> bool:
        """Whether the model this run started on reads images."""
        return self.run.accepts_images

    @property
    def run_accepts_documents(self) -> bool:
        """Whether the model this run started on reads documents."""
        return self.run.accepts_documents

    @property
    def run_accepts_audio(self) -> bool:
        """Whether the model this run started on reads audio."""
        return self.run.accepts_audio

    #: The live images whose pixels the record already keeps, by their part URL,
    #: each mapped to the `[Image:…]` reference the row holds.
    kept_images: dict[str, str] = field(default_factory=dict)
    #: The last run's last model call, in tokens — the figure the status bar
    #: shows.
    context_tokens: int = 0
    #: The `_approve` calls this conversation is holding for an answer, by the
    #: request token minted when the question was asked.
    approvals: dict[str, asyncio.Future[bool]] = field(default_factory=dict)
    #: The blocking surfaces this conversation is holding for an answer, by the
    #: same request token.
    surfaces: dict[str, asyncio.Future[dict[str, Any] | None]] = field(
        default_factory=dict
    )

    async def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until no run is active; answers whether it became idle in time.

        **The timeout and the run settling can land in the same event-loop
        turn**, with the timeout callback queued ahead of the event's wake-up:
        `wait_for` then raises `TimeoutError` for an event that is already set.
        The event is the state, so read it — a loop whose `idle` is set is idle,
        whatever the timer did.
        """
        if self.idle.is_set():
            return True
        try:
            await asyncio.wait_for(self.idle.wait(), timeout=timeout)
        except TimeoutError:
            return self.idle.is_set()
        return True

    def signal_input(self) -> None:
        """Wake the resident loop: a submission joined `inbox`."""
        self.ready.set()
