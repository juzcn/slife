"""The `messages.live_context` contract: the policy and runtime seam a kind implements.

**One kind, one library package.**  The surface's selected policy is a value from
`slife.libs.live_context.registry`; the kind lives in its own package under
`kinds/` and owns its decision schemas, its parses, its tool names and its
message view.  This module is the contract the hosts (the agent server, the
task server, the context plugin and the offline replay) read: a policy's name,
kind, settings, tool descriptors, message price and live-id scheme, and the
kind runtime's flow.  Nothing here imports a kind; shared code imports this
module and the registry, never a kind package directly.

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

from fastmcp.exceptions import ToolError

from slife.helpers.threads import off_loop
from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens
from slife.libs.plugin.protocol import describe, unreadable

#: The prefix a message of the running run carries in its address.
CURRENT_PREFIX = "cur."

#: Policy parameters the offline replay recomputes from a recorded event.
REPLAYED_SETTINGS: tuple[str, ...] = (
    "ceiling",
    "min_similarity",
    "rerank_min_score",
)
#: Retrieval parameters the offline replay takes from the record instead of
#: recomputing: the definition's `recall_page_limit` and the surface's shared
#: `keyword_weight` (both shaped the live retrieval).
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


class MessagesPolicy(Protocol):
    """What a `messages.live_context` policy is: the value a definition names.

    The definition's name, kind and settings, the parameterless harness tool
    descriptors it owns, the price of a message and the live-id scheme — a
    saved message keeps its row id as a string, and a running-run message
    (`cur.N`, from *opening*) is carried and never in the persisted keep-list.
    The flow over the message stream — restore, the run boundary, rebuild and
    the transient trim — is the kind runtime's (`MessagesRuntime`).  The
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
    def settings(self) -> Any:
        """The definition's parameters — the kind's own settings dataclass.

        Shared code reads none of them: retrieval weight, compaction threshold
        and the rest shared across kinds live on the surface's own settings
        (`slife.libs.host.context_config.LiveContextSettings`), so every policy
        reads one value for them.
        """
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
    #: The `messages.live_context` surface's shared keyword-leg weight of the
    #: hybrid retrieval, read by the rebuild's recall.
    keyword_weight: float = 1.0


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

    def input_delivered(self, state: Any, channel: str = "", text: str = "") -> None:
        """A delivered input landed: the next boundary may re-decide.

        *channel* is where the delivered message came from (`tui`, `wechat`,
        `async-tool:<tool>`, `agent-task:<name>`, `peer_agent:<peer>`, …) and
        *text* is the message as submitted (without a run lead).  The host
        calls this when a delivery was actually taken, under either input
        policy; each policy decides what that input means for its selection.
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
        keyword_weight: float | None = None,
    ) -> dict[str, Any]:
        """One recorded rebuild event put through this policy, as a `Replayed` field dict.

        *keyword_weight* is the surface's current shared retrieval weight, for
        the row's inherited-settings comparison; None leaves it uncompared.
        """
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

    **The body plus the derived fields a rebuild must hand back unchanged.**
    `channel` is the display metadata a harness pair's tool message carries;
    `_mid` is the live id the view annotates and a selection names; `_at` is
    when a live message was written, which the decision document renders as
    the row's `at`.  The derived fields ride beside the body (`to_envelope`),
    never inside it.
    """
    return [message.to_envelope() for message in messages]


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


# ── shared helpers of the kind runtimes ──────────────────────────────────────


def current_address(index: int) -> str:
    """The address of the running run's message at *index*: `cur.{index}`."""
    return f"{CURRENT_PREFIX}{int(index)}"


def content_text(content: Any) -> str:
    """One message content as text: a string as it is, a list part by part."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                if part["text"]:
                    texts.append(part["text"])
            else:
                texts.append(f"[{part.get('type') or 'attachment'}]")
        return " ".join(texts)
    return ""


def saved_id(mid: Any) -> int | None:
    """The saved message id a trace value names, or None for a running row."""
    if isinstance(mid, bool):
        return None
    if isinstance(mid, int) and mid >= 0:
        return mid
    if isinstance(mid, str) and mid.isdigit():
        return int(mid)
    return None


def kept_live_id(messages: Sequence[Message], index: int, opening: int) -> str:
    """The live id of the message at *index*: its saved id, `cur.N`, or `""`."""
    if index < len(messages) and messages[index].mid:
        return messages[index].mid
    if index < opening:
        return ""
    return f"{CURRENT_PREFIX}{index - opening}"


def view_messages(
    messages: Sequence[Message], hidden: Collection[str], opening: int = 0
) -> list[Message]:
    """The messages the model is sent: the live list minus the hidden ids.

    **No annotation.**  A saved message's id is its `mid`; a running-run
    message's id is `cur.{index - opening}`.  Hiding one message does not
    renumber the ones around it.
    """
    hidden_ids = set(hidden)
    out: list[Message] = []
    for index, message in enumerate(messages):
        mid = message.mid or (
            current_address(index - opening) if index >= opening else ""
        )
        if mid and mid in hidden_ids:
            continue
        out.append(message)
    return out


def render_kept(
    rows: Sequence[Mapping[str, Any]],
    kept: Sequence[int],
    *,
    head: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The messages of the kept ids, rendered from their stored rows.

    The fixed head comes first, then each kept message in the given order with
    its `_mid` (`str(message_id)`), `_at` (the row's `created_at`) and
    `_channel` (the row's `channel`) on the envelope beside the body.  A
    restored list and a rebuilt one are the same conversation.
    """
    wanted = {int(mid) for mid in kept}
    built: list[dict[str, Any]] = [dict(message) for message in head]
    for row in rows:
        message_id = int(row["message_id"])
        if message_id not in wanted:
            continue
        carried = dict(row["message"])
        carried["_mid"] = str(message_id)
        if row.get("created_at"):
            carried["_at"] = str(row["created_at"])
        if row.get("channel"):
            carried["_channel"] = str(row["channel"])
        built.append(carried)
    return built


def strict_records(store: Any, message_ids: Sequence[int]) -> list[Any]:
    """The stored records, with a missing or damaged one as the tool's error."""
    from slife.libs.store.db import MissingMessages, UnreadableMessages

    try:
        return store.messages_by_ids(message_ids)
    except (MissingMessages, UnreadableMessages) as exc:
        raise ToolError(str(exc)) from None


class KeptMessagesPolicy:
    """Default `MessagesPolicy` methods for a kind whose unit is one message.

    `tools()` returns the kind's parameterless harness tool descriptors;
    subclasses override it.  The rest is the same for every message keep-list:
    the tool names come from the descriptors, a message costs its estimated
    tokens, and a live id is its saved row id or `cur.N` from the opening.
    """

    def tools(self) -> tuple[HarnessTool, ...]:
        return ()

    def required_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools())

    def model_visible_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools() if tool.name.startswith("_"))

    def message_cost(self, message: Mapping[str, Any]) -> int:
        return estimate_message_tokens(message)

    def live_id(self, messages: Sequence[Message], index: int, opening: int) -> str:
        return kept_live_id(messages, index, opening)


class KeptRuntime:
    """The shared flow of a live_context kind whose state is a `kept` id list.

    Every such kind keeps an ordered list of saved message ids (`state.kept`)
    plus a run-scoped opening index: the persistence codec, the save hook, the
    restore RPC and the live-id scheme are one implementation.  A subclass sets
    `state_type` and overrides the view (`present`) and the kind's own flow.
    """

    state_type: type[Any]

    def __init__(self, policy: Any) -> None:
        self.policy = policy

    def fresh_state(self) -> Any:
        """A brand-new conversation's live state: no saved messages kept."""
        return self.state_type()

    def initial_state(self, message_ids: Sequence[int]) -> Any:
        """The live state keeping exactly those saved messages."""
        kept: list[int] = []
        for value in message_ids:
            message_id = int(value)
            if message_id not in kept:
                kept.append(message_id)
        return self.state_type(kept=kept)

    def encode_state(self, state: Any) -> dict[str, Any]:
        """The persisted payload: the kept message ids, in context order."""
        return {"kept": [int(mid) for mid in state.kept]}

    def decode_state(self, payload: Any) -> Any:
        """The live state a stored payload describes; a damaged one is a ValueError."""
        if payload is None:
            return self.state_type()
        if not isinstance(payload, Mapping) or set(payload) != {"kept"}:
            raise ValueError(
                f"a stored live state is one object holding kept, not {payload!r}"
            )
        raw = payload.get("kept")
        if not isinstance(raw, list) or any(
            isinstance(mid, bool) or not isinstance(mid, int) or mid < 0 for mid in raw
        ):
            raise ValueError(
                f"a stored value did not read as message ids: live state kept ({raw!r})"
            )
        kept: list[int] = []
        for mid in raw:
            if mid not in kept:
                kept.append(int(mid))
        return self.state_type(kept=kept)

    def on_run_saved(self, state: Any, message_ids: Sequence[int]) -> None:
        """A saved run joins the live context: its message ids are kept in order."""
        for value in message_ids:
            message_id = int(value)
            if message_id not in state.kept:
                state.kept.append(message_id)

    def opening(self, state: Any) -> int:
        """Where the running run's messages start in the host's list."""
        return state.run_opening

    def set_opening(self, state: Any, index: int) -> None:
        """Move the running run's opening index."""
        state.run_opening = int(index)

    def state_messages(self, state: Any) -> list[int]:
        """The saved message ids the kept messages belong to, in order."""
        return list(state.kept)

    def live_id(self, messages: Sequence[Message], index: int, state: Any) -> str:
        """The internal id the loop's events name the message at *index* with."""
        return self.policy.live_id(messages, index, state.run_opening)

    async def restore(
        self,
        transport: ContextTransport,
        identity: tuple[str, str],
        messages: Sequence[Message],
    ) -> Restored:
        """Put a conversation back on the messages it kept when it last stopped."""
        payload = await transport.context_tool(
            "restore",
            {
                "agent": identity[0],
                "subagent": identity[1],
                "messages": [message.to_wire() for message in messages],
            },
        )
        restored = read_messages(payload)
        state_payload = payload.get("state")
        if state_payload is None:
            raise unreadable("the context store", "return the live state", payload)
        try:
            state = self.decode_state(state_payload)
        except ValueError as exc:
            raise unreadable(
                "the context store", "return the live state", payload
            ) from exc
        rows = payload.get("rows")
        if not isinstance(rows, list):
            raise unreadable("the context store", "return the stored rows", payload)
        missing = payload.get("missing") or []
        unreadable_rows = payload.get("unreadable") or []
        if not isinstance(missing, list) or not isinstance(unreadable_rows, list):
            raise unreadable(
                "the context store", "report the restore's damage", payload
            )
        if missing or unreadable_rows:
            raise RuntimeError(
                "the stored conversation cannot be restored: "
                + (
                    f"message(s) {missing} in the live context have no row; "
                    if missing
                    else ""
                )
                + (
                    f"the stored body of message(s) {unreadable_rows} cannot be read; "
                    if unreadable_rows
                    else ""
                )
                + "repair the message store (restore a backup, or delete it and "
                "start afresh)"
            )
        context_tokens = 0
        for row in rows:
            if isinstance(row, dict):
                found = row.get("context_tokens")
                if isinstance(found, int) and not isinstance(found, bool) and found:
                    context_tokens = found
        return Restored(messages=restored, state=state, context_tokens=context_tokens)

    async def store_restore(
        self,
        services: StoreServices,
        stored: Any | None,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The `restore` RPC's answer: the kept messages replayed from their rows.

        `messages` is the fixed head (system prompt and opening user message),
        returned unchanged in front of the restored rows.
        """
        if stored is None:
            return self._empty_restore(messages)
        try:
            state = self.decode_state(stored)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if not state.kept:
            return self._empty_restore(messages)
        records, missing = await off_loop(services.store.fetch_messages, state.kept)
        unreadable_rows = [
            record.message_id for record in records if record.body_unreadable
        ]
        readable = [
            record.to_wire() for record in records if not record.body_unreadable
        ]
        rebuilt = render_kept(readable, state.kept, head=messages)
        services.logger.info(
            "restored %d message(s) for %s",
            len(rebuilt) - len(messages),
            describe((services.agent, services.subagent)),
        )
        if missing or unreadable_rows:
            services.logger.error(
                "restore_damaged agent=%s missing=%s unreadable=%s",
                describe((services.agent, services.subagent)),
                missing,
                unreadable_rows,
            )
        return {
            "messages": rebuilt,
            "state": self.encode_state(state),
            "rows": readable,
            "missing": missing,
            "unreadable": unreadable_rows,
        }

    def _empty_restore(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "messages": list(messages),
            "state": self.encode_state(self.state_type()),
            "rows": [],
            "missing": [],
            "unreadable": [],
        }
