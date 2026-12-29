"""The `messages.live_context` contract: the policy and runtime seam a kind implements.

**One kind, one library package.**  The surface's selected policy is a value from
`slife.libs.live_context.registry`; the kind lives in its own package under
`kinds/` and owns its decision schemas, its parses, its tool names and its
message view.  This module is the contract the hosts (the agent server, the
task server, the context plugin and the offline replay) read: a policy's name,
kind, settings and the pure rules that price, render and compact a conversation.
Nothing here imports a kind; shared code imports this module and the registry,
never a kind package directly.

**The live context is message-granular by nature**: the conversation is a
stream of messages addressed by their row id in `messages.db`, and the policy's
state is a keep-list over those messages.  The running run's messages are not
saved yet and are addressed `cur.N` from the run's opening; they are carried
verbatim and are never in the persisted keep-list.

**A policy is pure.**  Nothing in the contract reads the store, calls a model or
knows the clock, so a replay can reproduce every arithmetic answer from the
recorded inputs.  The orchestration around it — the store, the decision model
call and the live conversation — is the hosts'.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from slife.libs.agent.messages import Message
from slife.libs.plugin.protocol import unreadable

#: Policy parameters the offline replay recomputes from a recorded event.
REPLAYED_SETTINGS: tuple[str, ...] = (
    "ceiling",
    "min_similarity",
    "rerank_min_score",
)
INHERITED_SETTINGS: tuple[str, ...] = ("keyword_weight", "recall_page_limit")


@dataclass(frozen=True)
class HarnessTool:
    """One harness tool a `messages.live_context` kind owns.

    `role` is what the harness does with the call — `"select"` (the durable
    selection at the start of a run) or `"trim"` (the transient selection over
    the live view) — and is the stable handle the hosts dispatch on.  `name`,
    `description` and `schema` are the model's.  `model_callable` false keeps
    the tool out of the model's list.  **`context_usage` is not one of these**:
    it is the fixed usage read the agent servers serve for every kind
    (`slife.libs.agent.context`), not a policy's tool.
    """

    role: str
    name: str
    description: str
    schema: Mapping[str, Any]
    model_callable: bool = True


def tool_for(policy: MessagesPolicy, role: str) -> HarnessTool:
    """The policy's tool for *role*; a missing one is a kind that broke the contract."""
    for tool in policy.tools():
        if tool.role == role:
            return tool
    raise KeyError(f"the {policy.kind!r} policy defines no {role!r} tool")


class MessagesSettings(Protocol):
    """The settings attributes shared code reads from any live_context policy."""

    @property
    def ceiling(self) -> float: ...

    @property
    def recall_page_limit(self) -> int: ...

    @property
    def min_similarity(self) -> float: ...

    @property
    def keyword_weight(self) -> float: ...

    @property
    def rerank_min_score(self) -> float: ...


class MessagesPolicy(Protocol):
    """What a `messages.live_context` policy decides over a message stream.

    The durable rebuild chooses saved messages of the log; the compaction
    chooses visible messages of the live view.  The running run's unsaved
    messages (`cur.N`, addressed from *opening*) are carried and fixed.  The
    methods are pure: nothing here reads the store, calls a model or knows the
    clock.
    """

    @property
    def name(self) -> str:
        """The definition's name, as `live_context.policy` and a trace event spell it."""
        ...

    @property
    def kind(self) -> str:
        """The implementation's name, as `kind:` in a `context.yaml` definition."""
        ...

    @property
    def settings(self) -> MessagesSettings:
        """The definition's parameters."""
        ...

    def tools(self) -> tuple[HarnessTool, ...]:
        """The harness tools this kind owns, by role (`select`, `trim`)."""
        ...

    def required_tools(self) -> tuple[str, ...]:
        """The tool names a configuration's `tool_schema.tool_load.autoload` must hold."""
        ...

    def model_visible_tools(self) -> tuple[str, ...]:
        """The `_`-prefixed harness tool names the catalogue must let into the model's list."""
        ...

    def message_cost(self, message: Mapping[str, Any]) -> int:
        """What one message costs the context, in estimated tokens."""
        ...

    def live_id(self, messages: Sequence[Message], index: int, opening: int) -> str:
        """The live id of the message at *index*, including one not saved yet.

        A message carrying a saved id keeps it; a message of the run from
        *opening* on is `cur.{index - opening}`; a fixed head message before
        *opening* has no id (`""`).  The loop's events, the view and the
        selector's candidates all name messages with this one answer.
        """
        ...

    def compact_schema(self) -> dict[str, Any]:
        """The `_context_trim` tool schema (empty: the agent never names ids)."""
        ...

    def compact_view(
        self,
        messages: Sequence[Message],
        hidden: Collection[str],
        opening: int = 0,
    ) -> list[Message]:
        """The messages the model is sent: the conversation minus what was hidden."""
        ...

    def compact_selectable(
        self, view: Sequence[Message], opening: int = 0
    ) -> list[str]:
        """The ids a rendered view offers a selection; none when it has no opening."""
        ...

    def compact_due(
        self,
        messages: Sequence[Message],
        hidden: Collection[str],
        *,
        last_tokens: int,
        prompt_window: int,
        compact_at: float,
        held: bool,
        opening: int = 0,
    ) -> tuple[list[Message], list[str]] | None:
        """The view and candidate ids to ask the selector about, or None when not due."""
        ...

    def compact_unknown(
        self,
        selectable: Collection[str],
        ids: Collection[str],
        hidden: Collection[str] = (),
    ) -> list[str]:
        """The selected ids this view does not offer, in selection order."""
        ...

    def compact_apply(
        self,
        view: Sequence[Message],
        hidden: Collection[str],
        ids: Sequence[str],
        opening: int = 0,
    ) -> tuple[list[str], list[list[str]]]:
        """The selected ids this policy hides, and the exchange groups kept whole."""
        ...

    def compact_usage(
        self,
        messages: Sequence[Message],
        hidden: Collection[str],
        prompt_window: int,
        opening: int = 0,
    ) -> str:
        """The estimated size of the view after the hiding, as `context_usage` formats it."""
        ...


# ── the runtime seam ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DecisionCall:
    """One decision call's whole input, as its kind shaped it.

    `messages` is the complete message list the model server is sent — the kind
    already appended its instruction and shaped the material — and `kind` is
    the model server's log label (`decision`, `compactor`, `screen`).
    """

    messages: list[dict[str, Any]]
    kind: str


@dataclass(frozen=True)
class DecisionMaterial:
    """The material one decision call decides over, as the kind's store half prepared it."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    selectable: list[str] = field(default_factory=list)
    usage: str = ""


class Unanswered(RuntimeError):
    """A decision reply that is not the structured answer this decision can read."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ToolRefusal(Exception):
    """A harness tool call that cannot be applied, in the tool's own words."""


@dataclass(frozen=True)
class Restored:
    """A conversation put back on the context it had when it last stopped.

    `state` is the kind's decoded live state; `context_tokens` is the last
    restored row's measured figure — the number a status bar would show — or 0
    when no size was measured.
    """

    messages: list[Message]
    state: Any
    context_tokens: int


@dataclass(frozen=True)
class Rebuilt:
    """What one durable rebuild produced (kept for callers that inspect it)."""

    messages: list[Message]
    state: Any
    covered: int
    changed: bool
    kept: int = 0
    in_hand: int = 0
    outside: int = 0
    recalled: int = 0
    decision: str = ""
    reason: str = ""
    screen: str = ""
    rerank: str = ""


class ContextTransport(Protocol):
    """The host's seam to the context plugin, as a kind's agent-side half reads it."""

    async def context_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """One context-plugin RPC, as its structured answer payload."""
        ...


@dataclass
class AgentContext:
    """What the agent-side half of a kind's runtime is handed while one run runs."""

    identity: tuple[str, str]
    policy: MessagesPolicy
    state: Any
    messages: list[Message]
    model: str
    prompt_window: int
    compact_at: float
    context_tokens: int
    live: Any | None
    transport: ContextTransport
    logger: logging.Logger
    subject: str = ""
    publish: bool = True
    recorded: bool = True


@dataclass
class StoreServices:
    """What the context plugin hands a kind's store-side runtime for one call."""

    policy: MessagesPolicy
    store: Any
    agent: str
    subagent: str
    model: str
    prompt_window: int
    context_tokens: int
    ask: Callable[..., Awaitable[str]]
    select: Callable[..., Awaitable[str]]
    screen: Callable[..., Awaitable[str]]
    embedder: Callable[[], Awaitable[Any]]
    rerank: Callable[[str, list[str], int], Awaitable[list[tuple[int, float]] | None]]
    trace: Callable[[dict[str, Any]], Awaitable[None]]
    tracing: bool
    logger: logging.Logger


class MessagesRuntime(Protocol):
    """One kind's flow: the agent-side run helpers and the store-side pipeline.

    Identity sits on `registry.KindSpec.runtime` — the factory the hosts call
    with the selected policy.  Shared code reads this protocol and nothing else
    of the kind; `registry.py` is the only module that imports a kind package.
    """

    policy: MessagesPolicy

    # ── live state: codec and view ──────────────────────────────────────

    def fresh_state(self) -> Any:
        """A brand-new conversation's live state."""
        ...

    def initial_state(self, message_ids: Sequence[int]) -> Any:
        """The live state keeping exactly those saved messages (the eval starting point)."""
        ...

    def encode_state(self, state: Any) -> Any:
        """The persisted JSON payload of *state* — what `context.message_ids` stores."""
        ...

    def decode_state(self, payload: Any) -> Any:
        """The live state a persisted payload describes; a damaged one is a ValueError."""
        ...

    def new_run(self, state: Any) -> None:
        """Reset the run-scoped fields (the hidden set, the hold, the rebuild flag)."""
        ...

    def on_run_saved(self, state: Any, message_ids: Sequence[int]) -> None:
        """After a run's save: the new messages join the live context's state."""
        ...

    def opening(self, state: Any) -> int:
        """The index where the running run's messages start in the host's list."""
        ...

    def set_opening(self, state: Any, index: int) -> None:
        """Move the running run's opening index."""
        ...

    def state_messages(self, state: Any) -> list[int]:
        """The saved message ids the live state is made of, for logging and the eval lane."""
        ...

    def present(self, messages: Sequence[Message], state: Any) -> list[Message]:
        """The messages the model is sent: the live list projected by the kind's view."""
        ...

    def live_id(self, messages: Sequence[Message], index: int, state: Any) -> str:
        """The id the loop's events and a compaction name the message at *index* with."""
        ...

    # ── agent side ──────────────────────────────────────────────────────

    async def restore(
        self,
        transport: ContextTransport,
        identity: tuple[str, str],
        messages: Sequence[Message],
    ) -> Restored:
        """Put a conversation back on the context it had when it last stopped."""
        ...

    def input_delivered(self, state: Any) -> None:
        """A `_check_new_input` delivery landed: the next boundary re-decides.

        Every message that enters through `_check_new_input` calls the policy's
        selection; the host calls this when the delivery was actually taken.
        """
        ...

    async def boundary_call(self, ctx: AgentContext) -> Any | None:
        """The selection call when the policy's decision is due, or None."""
        ...

    async def trim_call(self, ctx: AgentContext) -> Any | None:
        """The automatic transient-selection call when the threshold is due, or None."""
        ...

    async def apply_tool(
        self, ctx: AgentContext, name: str, arguments: Mapping[str, Any]
    ) -> str:
        """The body of one harness tool the kind owns: apply it and answer its report."""
        ...

    # ── the decision call's shaping ─────────────────────────────────────

    def decision_call(self, role: str, material: DecisionMaterial) -> DecisionCall:
        """The structured decision call for *role* over *material*, as the kind shapes it."""
        ...

    # ── store side (used by the context plugin's RPC endpoints) ─────────

    async def store_restore(
        self,
        services: StoreServices,
        stored: Any | None,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The `restore` RPC's answer from the stored live state (`None`: no row yet)."""
        ...

    async def store_rebuild(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        carried: int,
        publish: bool,
    ) -> dict[str, Any]:
        """The `rebuild` RPC's answer: the whole keep → recall → screen → render pipeline."""
        ...

    async def store_trim(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        hidden: list[str],
        carried: int = 0,
    ) -> dict[str, Any]:
        """The `trim` RPC's answer: the transient selection over the live view."""
        ...

    # ── the offline replay ──────────────────────────────────────────────

    def replay_event(
        self,
        event: Mapping[str, Any],
        store: Any,
        *,
        ceiling: float | None = None,
        relevant: Sequence[int] = (),
    ) -> dict[str, Any]:
        """One recorded rebuild event put through this policy, as a `Replayed` field dict."""
        ...


# ── shared wire and arithmetic helpers ───────────────────────────────────────


def read_messages(payload: Mapping[str, Any]) -> list[Message]:
    """The messages an answer carries, refused unless every one is a mapping."""
    raw = payload.get("messages")
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise unreadable("the context store", "return a message list", dict(payload))
    try:
        return [Message.from_wire(item) for item in raw]
    except (AttributeError, KeyError, TypeError) as exc:
        raise unreadable(
            "the context store", "return a message list", dict(payload)
        ) from exc


def read_message_ids(payload: Mapping[str, Any], key: str = "message_ids") -> list[int]:
    """The message ids an answer carries: whole ints, never bools or text."""
    raw = payload.get(key)
    if not isinstance(raw, list):
        raise unreadable("the context store", "return a message-id list", dict(payload))
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            raise unreadable(
                "the context store", "return a message-id list", dict(payload)
            )
    return list(raw)


def read_count(payload: Mapping[str, Any], key: str) -> int:
    """One rebuild count, refused unless it is the int the store writes."""
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise unreadable(
            "the context store", "report the rebuild's counts", dict(payload)
        )
    return value


def context_messages(messages: Sequence[Message]) -> list[dict[str, Any]]:
    """The messages as the context plugin's RPC hops carry them.

    **The wire plus the two derived fields a rebuild must hand back unchanged.**
    `channel` is the display metadata a harness pair's tool message carries;
    `_mid` is the live id the view annotates and a selection names.
    """
    payloads: list[dict[str, Any]] = []
    for message in messages:
        payload = message.to_record()
        if message.mid:
            payload["_mid"] = message.mid
        payloads.append(payload)
    return payloads


def measured_tokens(live: Any | None, fallback: int) -> int:
    """The newest measured call's size, or the last saved figure when none measured."""
    if live is not None and live.last_usage.total_tokens:
        return live.last_usage.total_tokens
    return fallback


def gate_ranked(
    ranked: Sequence[tuple[int, float | None]], minimum: float
) -> list[tuple[int, float | None]]:
    """Drop the ranked candidates whose *measured* similarity is below a floor.

    **A candidate with no number is exempt**: a fused score is a function of
    rank position and carries no magnitude to threshold, and a message found by
    the keyword leg alone has not been measured against anything.
    """
    return [
        (message_id, similarity)
        for message_id, similarity in ranked
        if similarity is None or similarity >= minimum
    ]
