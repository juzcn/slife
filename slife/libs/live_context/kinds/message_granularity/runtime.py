"""The `message_granularity` kind's flow: live state, agent side, store-side pipeline.

**One kind, two halves, the same package.**  The agent-side half answers the
run servers: the message keep-list state (`MGState`), the message view, and
the parameterless harness tools (`_context_select`, `_context_trim`) whose
bodies ask the decision model inside the context plugin and apply the result to
the live state.  The store-side half answers the context plugin's RPC
endpoints: `restore` renders the kept messages from their rows; `rebuild` runs
the keep-list → recall → screen → closure → budget pipeline over in-memory
message documents and returns the new keep-list; `trim` runs the transient keep
selection over the visible rows and returns the ids to hide — it enforces no
message budget.

**The agent never sees a message id.**  The decision model reads an in-memory
document (a header plus one JSON row per message; `document.py`), paged under
the decision input budget; the harness enforces legality (`selection.py`) and
the message budget, trimming whole atoms earliest-first and never refusing on
the automatic path.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from fastmcp.exceptions import ToolError

from slife import __version__
from slife.helpers.clock import now
from slife.helpers.threads import off_loop
from slife.lab.trace import TRACE_VERSION
from slife.libs.agent.context import (
    context_usage,
    failure_text,
)
from slife.libs.agent.events import ContextRebuilt, ViewCompacted
from slife.libs.agent.loop import AutoCall
from slife.libs.agent.messages import Message
from slife.libs.agent.prompt import render_instruction
from slife.libs.agent.tokens import (
    estimate_messages_tokens,
    estimate_text_tokens,
)
from slife.libs.harness.async_tasks import CHANNEL as ASYNC_TOOL_CHANNEL
from slife.libs.live_context.contract import (
    INHERITED_SETTINGS,
    AgentContext,
    ContextTransport,
    DecisionCall,
    DecisionMaterial,
    Restored,
    StoreServices,
    ToolRefusal,
    Unanswered,
    context_messages,
    gate_ranked,
    read_messages,
    tool_for,
)
from slife.libs.live_context.kinds.message_granularity import selection
from slife.libs.live_context.kinds.message_granularity.document import (
    CURRENT_PREFIX,
    Row,
    fixed_rows,
    header_text,
    message_text,
    pack_pages,
    row_of,
    rows_from_wire,
    view_messages,
    visible_rows,
)
from slife.libs.live_context.kinds.message_granularity.policy import (
    MessageGranularityPolicy,
)
from slife.libs.plugin.protocol import UnreadableAnswer, describe, unreadable
from slife.libs.plugin.vocabulary import AGENT_TASK_CHANNEL
from slife.libs.store.db import (
    MessageStore,
    MissingMessages,
    UnreadableMessages,
)
from slife.libs.store.textindex import EmptyQuery

logger = logging.getLogger(__name__)

#: The directory holding this kind's forced-call instructions.
TEMPLATES = Path(__file__).parent / "templates"

#: How much of a candidate a cross-encoder reads, bounded.
RERANK_DOC_CHARS = 2000

#: The channels whose delivery is a background result, not new input: a
#: background tool call's hand-back (`async-tool:<tool>`) and an agent task's
#: answer (`agent-task:<name>`).  A scheduled run's answer arrives on the
#: agent-task channel too — `slife.plugins.schedule.server` starts every run as
#: an agent task (`<task>@<due>`) and never hands anything back itself.
RESULT_CHANNELS = (ASYNC_TOOL_CHANNEL, AGENT_TASK_CHANNEL)


def _background_result(channel: str) -> bool:
    """Whether *channel* names a background result's hand-back."""
    return any(
        channel == name or channel.startswith(f"{name}:") for name in RESULT_CHANNELS
    )


#: The one task paragraph each decision carries (the field rules are the schema's).
DECISION_TEMPLATES = {
    "select": "select.j2",
    "screen": "screen.j2",
    "trim": "trim.j2",
}


@dataclass
class MGState:
    """The message-granularity live state for one conversation (or task clone).

    `kept` is the persisted part: the ordered ids of the saved messages the
    live context is made of; the fixed head (system and opening user message)
    and the running run's messages are never in it.  `hidden`, `compact_hold`,
    `rebuilt` and `run_opening` are the run-scoped working fields.
    """

    #: Saved message ids kept, in time order.  Persisted as `{"kept": [...]}`
    #: under `context.message_ids`.
    kept: list[int] = field(default_factory=list)
    #: The visible ids this run's trim has hidden; run-scoped, never persisted.
    hidden: set[str] = field(default_factory=set)
    compact_hold: bool = False
    #: The last measured call's total the latest trim decision ran against.  The
    #: automatic pass is not asked twice at one usage figure: the boundary drain
    #: re-asks at the same boundary, and the trim's own pair is selectable.
    trimmed_usage: int = 0
    rebuilt: bool = False
    #: A boundary already logged that the run's tool list lacks `_context_select`;
    #: the flag makes that warning once per run while the boundary keeps checking.
    select_undeclared: bool = False
    run_opening: int = 0


@dataclass
class MGRecallStage:
    """One recall condition's funnel, for the report and the trace."""

    kept: list[int] = field(default_factory=list)
    rerank: str = ""
    status: str = "asked"
    question: bool = False
    ask: str = ""
    embedder: str = ""
    rerank_model: str = ""
    ranked: list[tuple[int, float | None]] = field(default_factory=list)
    gated: list[int] = field(default_factory=list)
    scored: list[tuple[int, float]] = field(default_factory=list)
    order: list[int] = field(default_factory=list)


def _recall_funnel(stage: MGRecallStage) -> dict[str, Any]:
    """The recall funnel as the trace records it, in the replay's one shape."""
    return {
        "status": stage.status,
        "question": stage.question,
        "ask": stage.ask,
        "embedder": stage.embedder,
        "rerank_model": stage.rerank_model,
        "ranked": [[int(mid), sim] for mid, sim in stage.ranked],
        "gated": [int(mid) for mid in stage.gated],
        "reranked": [[int(mid), score] for mid, score in stage.scored],
        "order": [int(mid) for mid in stage.order],
        "kept": [int(mid) for mid in stage.kept],
    }


def _ids_text(ids: Sequence[Any], limit: int = 40) -> str:
    """A compact id list for one log line, bounded so one decision cannot flood it."""
    items = list(ids)
    if len(items) <= limit:
        return json.dumps(items, ensure_ascii=False)
    head = json.dumps(items[:limit], ensure_ascii=False)
    return f"{head}...(+{len(items) - limit})"


def _scores_text(pairs: Sequence[tuple[int, float | None]]) -> str:
    """Ranked message ids and scores as compact JSON, for the recall funnel log."""
    return json.dumps(
        [
            [int(mid), None if score is None else round(float(score), 4)]
            for mid, score in pairs
        ],
        separators=(",", ":"),
    )


def _trace_id(mid: str) -> int | str:
    """A live id in the trace: saved row ids as ints, running rows as `cur.N`."""
    return int(mid) if mid.isdigit() else mid


def _saved_id(mid: Any) -> int | None:
    """The saved message id a trace value names, or None for a running row."""
    if isinstance(mid, bool):
        return None
    if isinstance(mid, int) and mid >= 0:
        return mid
    if isinstance(mid, str) and mid.isdigit():
        return int(mid)
    return None


class MessageGranularityRuntime:
    """The `message_granularity` flow — the kind's agent-side and store-side halves."""

    def __init__(self, policy: MessageGranularityPolicy) -> None:
        self.policy = policy

    # ── live state: codec and view ──────────────────────────────────────

    def fresh_state(self) -> MGState:
        """A brand-new conversation's live state: no saved messages kept."""
        return MGState()

    def initial_state(self, message_ids: Sequence[int]) -> MGState:
        """The live state keeping exactly those saved messages."""
        kept: list[int] = []
        for value in message_ids:
            message_id = int(value)
            if message_id not in kept:
                kept.append(message_id)
        return MGState(kept=kept)

    def encode_state(self, state: MGState) -> dict[str, Any]:
        """The persisted payload: the kept message ids, in context order."""
        return {"kept": [int(mid) for mid in state.kept]}

    def decode_state(self, payload: Any) -> MGState:
        """The live state a stored payload describes; a damaged one is a ValueError."""
        if payload is None:
            return MGState()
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
        return MGState(kept=kept)

    def new_run(self, state: MGState) -> None:
        """A new run's view starts whole; its rebuild attempt has not been made."""
        state.hidden.clear()
        state.compact_hold = False
        state.trimmed_usage = 0
        state.rebuilt = False
        state.select_undeclared = False

    def on_run_saved(self, state: MGState, message_ids: Sequence[int]) -> None:
        """A saved run joins the live context: its message ids are kept in order."""
        for value in message_ids:
            message_id = int(value)
            if message_id not in state.kept:
                state.kept.append(message_id)

    def opening(self, state: MGState) -> int:
        """Where the running run's messages start in the host's list."""
        return state.run_opening

    def set_opening(self, state: MGState, index: int) -> None:
        """Move the running run's opening index."""
        state.run_opening = int(index)

    def state_messages(self, state: MGState) -> list[int]:
        """The saved message ids the kept messages belong to, in order."""
        return list(state.kept)

    def present(self, messages: Sequence[Message], state: MGState) -> list[Message]:
        """The messages the model is sent: the live list minus the hidden ids."""
        return view_messages(messages, state.hidden, state.run_opening)

    def live_id(self, messages: Sequence[Message], index: int, state: MGState) -> str:
        """The internal id the loop's events name the message at *index* with."""
        return self.policy.live_id(messages, index, state.run_opening)

    # ── agent side: restore ─────────────────────────────────────────────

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

    # ── agent side: the run boundary ────────────────────────────────────

    def input_delivered(self, state: MGState, channel: str = "") -> None:
        """A `_check_new_input` message landed: the next boundary re-decides.

        **A background result is not new input.**  A background tool call's
        result and an agent task's answer — a scheduled run's answer arrives
        as one — enter through `_check_new_input` on their result channels
        (`RESULT_CHANNELS`) and leave `rebuilt` set: the running run's messages
        already stay fixed and the saved rows are the same the last selection
        saw.  Every other delivery clears `rebuilt`, so a person's message, a
        subagent's, a peer's or a group's still re-decides.
        """
        if _background_result(channel):
            return
        state.rebuilt = False

    async def boundary_call(self, ctx: AgentContext) -> AutoCall | None:
        """The `_context_select` call when a decision is due, or `None`.

        Called at every boundary; it fires after the run opens and again after
        each `_check_new_input` delivery (`input_delivered` clears `rebuilt`).

        **Only a call actually made settles the boundary.**  The tool list is
        rebuilt before every model call, so a `_context_select` the catalogue
        could not offer at one boundary may be declared at the next (another
        writer can replace the source's rows for a while): the miss leaves
        `rebuilt` unset and is logged once per run, so the boundary retries.
        """
        if ctx.state.rebuilt or ctx.live is None:
            return None
        select = tool_for(ctx.policy, "select")
        if not ctx.live.declares(select.name):
            if not ctx.state.select_undeclared:
                ctx.state.select_undeclared = True
                ctx.logger.warning(
                    "context_select_undeclared %s tool=%s",
                    ctx.subject or describe(ctx.identity),
                    select.name,
                )
            return None
        ctx.state.rebuilt = True
        return AutoCall(select.name, arguments={})

    async def trim_call(self, ctx: AgentContext) -> AutoCall | None:
        """The automatic `_context_trim` call when `compact_at` is crossed."""
        if ctx.live is None:
            return None
        trim = tool_for(ctx.policy, "trim")
        if not ctx.live.declares(trim.name):
            return None
        if ctx.compact_at <= 0 or ctx.state.compact_hold:
            return None
        last = ctx.live.last_usage.total_tokens
        if last < ctx.prompt_window * ctx.compact_at:
            return None
        if ctx.state.trimmed_usage and last <= ctx.state.trimmed_usage:
            return None
        visible = visible_rows(ctx.messages, ctx.state.hidden, ctx.state.run_opening)
        if not selection.selectable_rows(visible):
            return None
        return AutoCall(trim.name, arguments={})

    # ── agent side: the harness tool bodies ─────────────────────────────

    async def apply_tool(
        self, ctx: AgentContext, name: str, arguments: Mapping[str, Any]
    ) -> str:
        """Apply one of this kind's parameterless harness tools and answer its report."""
        by_name = {tool.name: tool for tool in ctx.policy.tools()}
        tool = by_name.get(name)
        if tool is None:
            raise KeyError(f"the {ctx.policy.kind!r} policy owns no tool {name!r}")
        if tool.role == "select":
            return await self._apply_select(ctx)
        if tool.role == "trim":
            return await self._apply_trim(ctx)
        raise KeyError(
            f"the {ctx.policy.kind!r} policy's {tool.role!r} tool has no body"
        )

    async def _apply_select(self, ctx: AgentContext) -> str:
        """`_context_select`: ask the store-side decision and adopt its keep-list."""
        opening = ctx.state.run_opening
        if opening > len(ctx.messages):
            opening = len(ctx.messages)
        carried = len(ctx.messages) - opening
        had_hidden = bool(ctx.state.hidden)
        try:
            payload = await ctx.transport.context_tool(
                "rebuild",
                {
                    "agent": ctx.identity[0],
                    "subagent": ctx.identity[1],
                    "messages": context_messages(ctx.messages),
                    "state": self.encode_state(ctx.state),
                    "model": ctx.model,
                    "carried": carried,
                    "publish": ctx.publish,
                    "context_tokens": ctx.context_tokens,
                    "prompt_window": ctx.prompt_window,
                },
            )
            rebuilt = read_messages(payload)
            state_payload = payload.get("state")
            if state_payload is None:
                raise unreadable("the context store", "return the live state", payload)
            try:
                state = self.decode_state(state_payload)
            except ValueError as exc:
                raise unreadable(
                    "the context store", "return the live state", payload
                ) from exc
            changed = payload.get("changed")
            if not isinstance(changed, bool):
                raise unreadable(
                    "the context store",
                    "report whether the context changed",
                    payload,
                )
            counts = {
                key: _read_count(payload, key)
                for key in (
                    "kept",
                    "in_hand",
                    "running",
                    "recalled_messages",
                    "outside",
                    "screen_kept",
                    "screen_offered",
                    "final_keep",
                    "trimmed",
                )
            }
            texts = {
                key: payload.get(key, "")
                for key in ("rerank", "screen", "decision", "reason", "tokens")
            }
            for key, value in texts.items():
                if not isinstance(value, str):
                    raise unreadable(
                        "the context store", f"report the rebuild's {key}", payload
                    )
        except UnreadableAnswer:
            raise
        except ValueError as exc:
            raise ToolRefusal(selection.select_failure(str(exc))) from None
        except Exception as exc:  # noqa: BLE001 — a refused rebuild keeps the context
            reason = str(exc) or type(exc).__name__
            raise ToolRefusal(selection.select_failure(reason)) from None
        ctx.messages[:] = rebuilt
        ctx.state.kept = list(state.kept)
        ctx.state.hidden.clear()
        ctx.state.compact_hold = False
        ctx.state.run_opening = len(rebuilt) - carried
        if (changed or had_hidden) and ctx.live is not None:
            ctx.live.view_changed(ContextRebuilt(tuple(self.state_messages(ctx.state))))
        ctx.logger.info(
            "context_rebuilt %s changed=%s kept=%d in_hand=%d running=%d "
            "recalled_messages=%d screen_kept=%d/%d final=%d trimmed=%d decision=%s",
            ctx.subject or describe(ctx.identity),
            changed,
            counts["kept"],
            counts["in_hand"],
            counts["running"],
            counts["recalled_messages"],
            counts["screen_kept"],
            counts["screen_offered"],
            counts["final_keep"],
            counts["trimmed"],
            texts["decision"] or "ok",
        )
        return selection.rebuild_report(
            selection.RebuildReport(
                kept=counts["kept"],
                in_hand=counts["in_hand"],
                running=counts["running"],
                recalled_messages=counts["recalled_messages"],
                outside=counts["outside"],
                final_keep=counts["final_keep"],
                screen_kept=counts["screen_kept"],
                screen_offered=counts["screen_offered"],
                tokens=texts["tokens"],
                rerank=texts["rerank"],
                screen=texts["screen"],
                decision=texts["decision"],
                reason=texts["reason"],
                trimmed=counts["trimmed"],
            )
        )

    async def _apply_trim(self, ctx: AgentContext) -> str:
        """`_context_trim`: ask the store-side selector over the visible rows."""
        # One trim decision per usage figure: the boundary drain asks again at
        # the same boundary, and the trim's own pair would be offered to it.
        ctx.state.trimmed_usage = (
            int(ctx.live.last_usage.total_tokens) if ctx.live is not None else 0
        )
        opening = ctx.state.run_opening
        if opening > len(ctx.messages):
            opening = len(ctx.messages)
        carried = len(ctx.messages) - opening
        try:
            payload = await ctx.transport.context_tool(
                "trim",
                {
                    "agent": ctx.identity[0],
                    "subagent": ctx.identity[1],
                    "messages": context_messages(ctx.messages),
                    "state": self.encode_state(ctx.state),
                    "hidden": sorted(ctx.state.hidden),
                    "carried": carried,
                    "model": ctx.model,
                    "context_tokens": ctx.context_tokens,
                    "prompt_window": ctx.prompt_window,
                },
            )
        except UnreadableAnswer:
            raise
        except Exception as exc:  # noqa: BLE001 — a failed trim keeps the view
            ctx.state.compact_hold = True
            reason = str(exc) or type(exc).__name__
            raise ToolRefusal(selection.trim_failure(reason)) from None
        dropped = payload.get("dropped")
        if not isinstance(dropped, list) or any(
            not isinstance(mid, str) for mid in dropped
        ):
            raise unreadable("the context store", "return the hidden ids", payload)
        seen = _read_count(payload, "seen")
        decision = payload.get("decision", "")
        tokens = payload.get("tokens", "")
        if not isinstance(decision, str) or not isinstance(tokens, str):
            raise unreadable("the context store", "report the trim", payload)
        ctx.state.hidden.update(dropped)
        ctx.state.compact_hold = len(dropped) == 0 or bool(decision)
        result = selection.Trimmed(
            seen=seen,
            dropped=len(dropped),
            decision=decision,
            tokens=tokens,
            hidden=sorted(ctx.state.hidden),
        )
        if dropped and ctx.live is not None:
            ctx.live.view_changed(ViewCompacted(tuple(sorted(ctx.state.hidden))))
        ctx.logger.info(
            "context_compact %s seen=%d dropped=%d decision=%s hold=%s",
            ctx.subject or describe(ctx.identity),
            result.seen,
            result.dropped,
            result.decision or "ok",
            ctx.state.compact_hold,
        )
        return selection.trim_report(result, recorded=ctx.recorded)

    # ── decision call shaping ───────────────────────────────────────────

    def decision_call(self, role: str, material: DecisionMaterial) -> DecisionCall:
        """The structured decision call for *role*, as this kind asks it."""
        template = DECISION_TEMPLATES.get(role)
        if template is None:
            raise KeyError(
                f"the message_granularity policy has no {role!r} decision call"
            )
        instruction = render_instruction(TEMPLATES / template, usage=material.usage)
        kind = {"select": "decision", "screen": "screen", "trim": "compactor"}[role]
        return DecisionCall(
            messages=[{"role": "system", "content": instruction}, *material.messages],
            kind=kind,
        )

    # ── store side: restore ─────────────────────────────────────────────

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
            raise _tool_error(str(exc)) from None
        if not state.kept:
            return self._empty_restore(messages)
        records, missing = await off_loop(_fetch, services.store, state.kept)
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
            "state": self.encode_state(MGState()),
            "rows": [],
            "missing": [],
            "unreadable": [],
        }

    # ── store side: the rebuild pipeline ────────────────────────────────

    async def store_rebuild(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        carried: int,
        publish: bool,
    ) -> dict[str, Any]:
        """The `rebuild` RPC's answer: keep → recall → screen → closure → budget.

        **The decision is asked inside the pipeline.**  The decision model reads
        the in-memory document (paged by message), answers a keep-list (a message
        named is kept; `[]` keeps none of the rows shown), and the harness closes
        legality and trims over budget.  Recall has no budget control of its own
        — every survivor reaches the screen in message-id priority order.
        """
        settings = self.policy.settings
        store = services.store
        usage_text, _pct = context_usage(
            services.context_tokens, services.prompt_window
        )
        try:
            in_state = self.decode_state(state)
        except ValueError as exc:
            raise _tool_error(str(exc)) from None
        stored = await off_loop(store.context)
        if stored is not None:
            try:
                self.decode_state(stored)
            except ValueError as exc:
                raise _tool_error(str(exc)) from None
        rows = rows_from_wire(messages, carried=carried)
        saved_rows = [row for row in rows if not row.id.startswith(CURRENT_PREFIX)]
        running_rows = [row for row in rows if row.id.startswith(CURRENT_PREFIX)]
        in_hand_ids = [int(row.id) for row in saved_rows if row.id.isdigit()]
        outside = max(await off_loop(store.count) - len(saved_rows), 0)
        head = _heads(messages, carried)
        head_tokens = estimate_messages_tokens(head)
        tail_tokens = sum(row.tokens for row in running_rows)
        base_cost = head_tokens + tail_tokens
        budget = int(services.prompt_window * settings.ceiling) - base_cost
        budget_line = (
            f"The message budget for kept messages is {max(budget, 0)} tokens "
            f"(ceiling {settings.ceiling:.0%} of {services.prompt_window} prompt "
            f"tokens minus the fixed head and the running run's tail, which "
            f"cost {base_cost})."
        )
        clock = now()
        header = header_text(
            head=head,
            rows=rows,
            budget_line=budget_line,
            usage=usage_text,
            now=clock,
        )
        pages = pack_pages(
            rows,
            header=header,
            page_budget=self._page_budget(services, "select"),
            ask_recall=True,
        )

        kept_ids: set[str] = set()
        recall_condition: dict[str, Any] | None = None
        decisions: list[str] = []
        fixed_in_hand = fixed_rows(rows)
        for page in pages:
            shown = {row.id for row in page.rows}
            answer = await self._ask(
                services, "select", page.document, usage_text, decisions
            )
            if answer is None:
                kept_ids.update(shown)
                continue
            parsed, reason = selection.parse_decision(answer, allow_recall=True)
            if parsed is None:
                decisions.append(reason)
                kept_ids.update(shown)
                continue
            if page.recall and parsed.recall is not None and recall_condition is None:
                recall_condition = parsed.recall
            unknown = [mid for mid in parsed.keep if mid not in shown]
            if unknown:
                services.logger.info("message_select_keep_ids_unknown ids=%s", unknown)
            known = [mid for mid in parsed.keep if mid in shown]
            if parsed.keep and not known:
                decisions.append("the keep-list named no message in the document")
                kept_ids.update(shown)
            else:
                kept_ids.update(known)
        decision = decisions[0] if decisions else ""
        carried_ids = {row.id for row in running_rows}
        first_keep = selection.close(
            rows,
            [row.id for row in rows if row.id in kept_ids],
            fixed=fixed_in_hand | carried_ids,
        )
        base_rows = [row for row in rows if row.id in first_keep]
        services.logger.info(
            "message_select_decided pages=%d in_hand=%d kept=%d keep=%s recall=%s",
            len(pages),
            len(rows),
            len(first_keep),
            _ids_text([row.id for row in rows if row.id in first_keep]),
            (
                json.dumps(recall_condition, ensure_ascii=False)
                if recall_condition is not None
                else "-"
            ),
        )

        # ── recall ───────────────────────────────────────────────────────
        stage = MGRecallStage()
        recalled_rows: list[Row] = []
        if recall_condition is not None:
            stage = await self._recall_into(services, recall_condition, in_hand_ids)
            services.logger.info(
                "message_recall_funnel status=%s embedder=%s rerank_model=%s "
                "ranked=%s gated=%s reranked=%s order=%s",
                stage.status,
                stage.embedder or "-",
                stage.rerank_model or "-",
                _scores_text(stage.ranked),
                json.dumps(stage.gated),
                _scores_text(stage.scored),
                json.dumps(stage.order),
            )
            if stage.kept:
                records = await off_loop(_strict_records, store, stage.kept)
                # **A recalled message may be half an exchange**: a text recall
                # finds the tool result and not the call.  Its partners join the
                # recalled rows so the closure can keep the exchange whole.
                # **A damaged partner is not dropped**: half an exchange is an
                # illegal sequence, and the strict read of the final ids refuses
                # a damaged selected row as it refuses any other.
                partners = await off_loop(store.exchange_partners, stage.kept)
                known = {int(record.message_id) for record in records}
                records = [
                    *records,
                    *(
                        record
                        for record in partners
                        if int(record.message_id) not in known
                    ),
                ]
                recalled_rows = [
                    row_of(
                        str(int(record.message_id)),
                        record.message,
                        channel=record.channel,
                        at=record.created_at,
                    )
                    for record in records
                ]

        # ── screen ───────────────────────────────────────────────────────
        complete = _ordered_rows([*base_rows, *recalled_rows])
        screen_rows = _priority_rows([*base_rows, *recalled_rows])
        screen = ""
        screen_pages = 0
        final_candidates: set[str]
        if recalled_rows:
            final_candidates, screen, screen_pages = await self._screen(
                services,
                screen_rows,
                complete,
                head,
                usage_text,
                budget_line,
                decisions,
                clock,
            )
            if screen == "unreadable":
                final_candidates = {row.id for row in complete}
            decision = decision or (decisions[0] if decisions else "")
        else:
            final_candidates = {row.id for row in complete}
        saved_complete = [
            row for row in complete if not row.id.startswith(CURRENT_PREFIX)
        ]
        saved_kept = {row.id for row in saved_complete if row.id in final_candidates}
        services.logger.info(
            "message_screen_decided pages=%d offered=%d kept=%d keep=%s status=%s",
            screen_pages,
            len(saved_complete),
            len(saved_kept),
            _ids_text([row.id for row in saved_complete if row.id in saved_kept]),
            screen or "ok",
        )
        complete_keep = selection.close(
            complete, final_candidates, fixed=fixed_rows(complete)
        )
        saved_keep = [row.id for row in saved_complete if row.id in complete_keep]
        final_ids, trimmed_ids = selection.trim_to_budget(
            saved_complete,
            saved_keep,
            budget=budget,
            fixed=fixed_rows(saved_complete),
        )

        # ── render and publish ───────────────────────────────────────────
        final_int_ids = [int(mid) for mid in final_ids]
        if final_int_ids:
            records = await off_loop(_strict_records, store, final_int_ids)
            rebuilt = render_kept(
                [record.to_wire() for record in records], final_int_ids, head=head
            )
        else:
            rebuilt = [dict(message) for message in head]
        if carried > 0:
            rebuilt.extend(dict(message) for message in messages[-carried:])
        old_ids = list(in_state.kept)
        changed = final_int_ids != old_ids
        new_state = MGState(kept=final_int_ids)
        if publish:
            await off_loop(store.set_context, self.encode_state(new_state))
        recalled_set = {row.id for row in recalled_rows}
        in_hand_saved = {row.id for row in saved_rows}
        running_count = len(running_rows)
        final_set = set(final_ids)
        kept_saved = len(in_hand_saved & final_set)
        final_keep_count = len(
            [message for message in rebuilt if message.get("role") != "system"]
        )
        rebuilt_tokens = estimate_messages_tokens(rebuilt)
        tokens_text = context_usage(rebuilt_tokens, services.prompt_window)[0]
        if services.tracing:
            await services.trace(
                {
                    "v": TRACE_VERSION,
                    "id": uuid.uuid4().hex,
                    "at": now(),
                    "slife_version": __version__,
                    "agent": services.agent,
                    "subagent": services.subagent,
                    "model": services.model,
                    "database": str(store.path),
                    "prompt_window": services.prompt_window,
                    "context_tokens": services.context_tokens,
                    "policy": self.policy.name,
                    "policy_kind": self.policy.kind,
                    "settings": asdict(settings),
                    "in_hand": [_trace_id(row.id) for row in rows],
                    "outside": outside,
                    "carried": carried,
                    "pages": len(pages),
                    "screen_pages": screen_pages,
                    "head_tokens": head_tokens,
                    "carried_tokens": tail_tokens,
                    "base_cost": base_cost,
                    "budget": budget,
                    "keep": [_trace_id(row.id) for row in rows if row.id in first_keep],
                    "recall": recall_condition,
                    "recall_funnel": (
                        _recall_funnel(stage) if recall_condition is not None else None
                    ),
                    "recall_status": stage.status,
                    "recall_kept": list(stage.kept),
                    "recalled": [_trace_id(row.id) for row in recalled_rows],
                    "screen": screen,
                    "screen_offered": [_trace_id(row.id) for row in complete],
                    "screen_kept": [
                        _trace_id(row.id)
                        for row in complete
                        if row.id in final_candidates
                    ],
                    "pre_trim": [_trace_id(mid) for mid in saved_keep],
                    "final": final_int_ids,
                    "trimmed": [int(mid) for mid in trimmed_ids],
                    "tokens": rebuilt_tokens,
                    "changed": changed,
                }
            )
        services.logger.info(
            "recall_rebuilt messages=%d kept_saved=%d/%d running=%d "
            "recalled_messages=%d screen_kept=%d/%d published=%s",
            len(final_ids),
            kept_saved,
            len(in_hand_saved),
            running_count,
            len(recalled_rows),
            len(saved_kept),
            len(saved_complete),
            publish,
        )
        return {
            "messages": rebuilt,
            "state": self.encode_state(new_state),
            "changed": changed,
            "kept": kept_saved,
            "in_hand": len(in_hand_saved),
            "running": running_count,
            "recalled_messages": len(recalled_rows),
            "outside": outside,
            "recalled": len(final_set & recalled_set),
            "screen_kept": len(saved_kept),
            "screen_offered": len(saved_complete),
            "final_keep": final_keep_count,
            "rerank": stage.rerank,
            "screen": screen,
            "decision": decision,
            "reason": "",
            "trimmed": len(trimmed_ids),
            "tokens": tokens_text,
        }

    async def _ask(
        self,
        services: StoreServices,
        role: str,
        document_text: str,
        usage_text: str,
        decisions: list[str],
    ) -> str | None:
        """One page's decision call, or None when the call failed (reason recorded)."""
        material = DecisionMaterial(
            messages=[{"role": "user", "content": document_text}], usage=usage_text
        )
        try:
            if role == "select":
                return await services.ask(
                    services.agent,
                    services.subagent,
                    services.model,
                    material,
                    usage=usage_text,
                )
            return await services.screen(
                services.agent,
                services.subagent,
                services.model,
                material,
            )
        except Unanswered as exc:
            services.logger.info("message_%s_unanswered reason=%s", role, exc.reason)
            decisions.append(exc.reason)
        except Exception as exc:  # noqa: BLE001 — a failed decision keeps the rows
            services.logger.info("message_%s_failed reason=%s", role, failure_text(exc))
            decisions.append(failure_text(exc))
        return None

    async def _screen(
        self,
        services: StoreServices,
        candidates: Sequence[Row],
        complete: Sequence[Row],
        head: Sequence[Mapping[str, Any]],
        usage_text: str,
        budget_line: str,
        decisions: list[str],
        clock: str = "",
    ) -> tuple[set[str], str, int]:
        """The screen's keep-list over the complete rows; `(kept ids, status, pages)`."""
        header = header_text(
            head=head,
            rows=candidates,
            budget_line=budget_line,
            usage=usage_text,
            now=clock,
        )
        pages = pack_pages(
            candidates,
            header=header,
            page_budget=self._page_budget(services, "screen"),
            ask_recall=False,
        )
        kept: set[str] = set()
        status = ""
        for page in pages:
            shown = {row.id for row in page.rows}
            answer = await self._ask(
                services, "screen", page.document, usage_text, decisions
            )
            if answer is None:
                return {row.id for row in complete}, "failed", len(pages)
            parsed, reason = selection.parse_decision(answer, allow_recall=False)
            if parsed is None:
                services.logger.info("recall_screen_unreadable reason=%s", reason)
                decisions.append(reason)
                return {row.id for row in complete}, "unreadable", len(pages)
            unknown = [mid for mid in parsed.keep if mid not in shown]
            if unknown:
                services.logger.info("recall_screen_keep_ids_unknown ids=%s", unknown)
            known = [mid for mid in parsed.keep if mid in shown]
            if parsed.keep and not known:
                services.logger.info(
                    "recall_screen_unreadable reason=the keep-list named no "
                    "message in the document"
                )
                return {row.id for row in complete}, "unreadable", len(pages)
            kept.update(known)
        return kept, status, len(pages)

    async def _recall_into(
        self,
        services: StoreServices,
        condition: dict[str, Any],
        in_hand: Sequence[int],
    ) -> MGRecallStage:
        """Run one recall condition over the message log; no budget control."""
        settings = self.policy.settings
        store = services.store
        query = str(condition.get("query") or "").strip()
        raw_sentences = condition.get("sentences")
        sentences = [
            str(sentence).strip()
            for sentence in (raw_sentences if isinstance(raw_sentences, list) else [])
            if str(sentence).strip()
        ]
        since = condition.get("since") or None
        until = condition.get("until") or None
        anchor = condition.get("anchor") or None
        if (query or sentences) and anchor:
            services.logger.info("recall_anchor_ignored anchor=%s", anchor)
            anchor = None
        question = bool(query or sentences)
        stage = MGRecallStage(question=question)
        asker = await services.embedder() if question else None
        if asker is not None:
            stage = replace(
                stage,
                embedder=str(getattr(asker, "identity", "") or ""),
                rerank_model=str(getattr(asker, "rerank_model", "") or ""),
            )
        try:
            ranked = await store.recall(
                query=query,
                sentences=sentences,
                embedder=asker,
                since=since,
                until=until,
                anchor=anchor,
                limit=settings.recall_page_limit,
                exclude=in_hand,
                keyword_weight=settings.keyword_weight,
            )
        except EmptyQuery:
            services.logger.info("recall_query_has_no_term")
            return replace(stage, status="empty_query")
        stage = replace(stage, ranked=list(ranked))
        gated = gate_ranked(ranked, settings.min_similarity)
        order = [message_id for message_id, _ in gated]
        stage = replace(stage, gated=list(order))
        if not order:
            return replace(stage, status="no_candidates")
        ask = " ".join(sentences).strip() or query.strip()
        if ask:
            order, rerank, scored = await self._rerank_into(services, order, ask)
            stage = replace(stage, ask=ask, rerank=rerank, scored=scored)
            if not order:
                return replace(stage, status="no_candidates")
        return replace(stage, order=list(order), kept=list(order))

    async def _rerank_into(
        self, services: StoreServices, order: list[int], ask: str
    ) -> tuple[list[int], str, list[tuple[int, float]]]:
        """Reorder the pool with the provider's cross-encoder."""
        settings = self.policy.settings
        if not ask or not order:
            return order, "", []
        if not services.rerank:
            return order, "unavailable", []
        records = await off_loop(_strict_records, services.store, order)
        ids = [int(record.message_id) for record in records]
        documents = [_rerank_text(record.message) for record in records]
        try:
            scored = await services.rerank(ask, documents, len(documents))
        except Exception as exc:  # noqa: BLE001 — an optional stage's failure
            services.logger.info("recall_rerank_failed reason=%s", failure_text(exc))
            services.logger.debug("the rerank call raised", exc_info=True)
            return order, "failed", []
        if scored is None:
            return order, "unavailable", []
        if not scored:
            services.logger.info("recall_rerank_empty")
            return order, "empty", []
        every = [(ids[index], float(score)) for index, score in scored]
        kept: list[int] = []
        for index, score in scored:
            if score >= settings.rerank_min_score:
                message_id = ids[index]
                if message_id not in kept:
                    kept.append(message_id)
        if not kept:
            return [], "", every
        return kept, "", every

    def _page_budget(self, services: StoreServices, role: str) -> int:
        """The tokens one page's whole document may take: window − instruction − output."""
        template = DECISION_TEMPLATES[role]
        instruction = render_instruction(TEMPLATES / template, usage="")
        return max(
            services.prompt_window
            - estimate_text_tokens(instruction)
            - self.policy.settings.decision_output,
            1,
        )

    # ── store side: the transient trim ──────────────────────────────────

    async def store_trim(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        hidden: list[str],
        carried: int = 0,
    ) -> dict[str, Any]:
        """The `trim` RPC's answer: the transient keep selection over the visible rows.

        The document covers the visible rows of the live list (durable kept
        messages plus the running run's tail, minus what this run already hid) —
        the same in-hand list `_context_select` decides over.  The model's
        keep-list is closed (exchanges whole, running opening/frontier fixed);
        **no message budget is enforced** — the view shrinks only by what the
        decision leaves out.
        """
        try:
            self.decode_state(state)
        except ValueError as exc:
            raise _tool_error(str(exc)) from None
        hidden_set = set(hidden)
        rows = [
            row
            for row in rows_from_wire(messages, carried=carried)
            if row.id not in hidden_set
        ]
        usage_text, _pct = context_usage(
            services.context_tokens, services.prompt_window
        )
        head = _heads(messages, carried)
        head_tokens = estimate_messages_tokens(head)
        context_line = (
            "No message budget applies to this trim: the harness keeps the "
            "visible messages the decision selects."
        )
        if not rows:
            return {
                "dropped": [],
                "hidden": sorted(hidden_set),
                "seen": 0,
                "decision": "",
                "tokens": context_usage(head_tokens, services.prompt_window)[0],
            }
        header = header_text(
            head=head,
            rows=rows,
            budget_line=context_line,
            usage=usage_text,
            running_fixed=False,
            now=now(),
        )
        pages = pack_pages(
            rows,
            header=header,
            page_budget=self._page_budget(services, "trim"),
            ask_recall=False,
        )
        kept_ids: set[str] = set()
        failure = ""
        for page in pages:
            shown = {row.id for row in page.rows}
            material = DecisionMaterial(
                messages=[{"role": "user", "content": page.document}],
                selectable=[row.id for row in page.rows if not row.fixed],
                usage=usage_text,
            )
            try:
                answer = await services.select(
                    services.agent,
                    services.subagent,
                    services.model,
                    material,
                    usage=usage_text,
                )
            except Unanswered as exc:
                services.logger.info("live_selector_unanswered reason=%s", exc.reason)
                failure = exc.reason
                break
            except Exception as exc:  # noqa: BLE001 — a failed selector keeps the view
                services.logger.info(
                    "live_selector_failed reason=%s", failure_text(exc)
                )
                failure = failure_text(exc)
                break
            parsed, reason = selection.parse_decision(answer, allow_recall=False)
            if parsed is None:
                services.logger.info("live_selector_unreadable reason=%s", reason)
                failure = f"the selection could not be read: {reason}"
                break
            unknown = [mid for mid in parsed.keep if mid not in shown]
            if unknown:
                services.logger.info("live_selector_keep_ids_unknown ids=%s", unknown)
            known = [mid for mid in parsed.keep if mid in shown]
            if parsed.keep and not known:
                services.logger.info("live_selector_nothing_known ids=%s", parsed.keep)
                failure = "the keep-list named no message in the document"
                break
            kept_ids.update(known)
        if failure:
            tokens_text = context_usage(
                head_tokens + sum(row.tokens for row in rows),
                services.prompt_window,
            )[0]
            services.logger.info(
                "live_trim seen=%d dropped=0 decision=%s", len(rows), failure
            )
            return {
                "dropped": [],
                "hidden": sorted(hidden_set),
                "seen": len(rows),
                "decision": failure,
                "tokens": tokens_text,
            }
        fixed = fixed_rows(rows)
        closed = selection.close(
            rows,
            [row.id for row in rows if row.id in kept_ids],
            fixed=fixed,
        )
        dropped = [row.id for row in rows if row.id not in closed]
        kept_tokens = head_tokens + sum(row.tokens for row in rows if row.id in closed)
        tokens_text = context_usage(kept_tokens, services.prompt_window)[0]
        services.logger.info(
            "live_trim seen=%d dropped=%d decision=ok",
            len(rows),
            len(dropped),
        )
        return {
            "dropped": dropped,
            "hidden": sorted(hidden_set | set(dropped)),
            "seen": len(rows),
            "decision": "",
            "tokens": tokens_text,
        }

    # ── the offline replay ──────────────────────────────────────────────

    def replay_event(
        self,
        event: Mapping[str, Any],
        store: Any,
        *,
        ceiling: float | None = None,
        relevant: Sequence[int] = (),
    ) -> dict[str, Any]:
        """Put one recorded rebuild through this policy under *ceiling*.

        **The decisions and the screen are the event's; the arithmetic is the
        policy's.**  The recalled messages come from the recorded recall funnel
        re-gated by this policy's `min_similarity` and `rerank_min_score`, the
        first keep and the screen's drops among the rows it was offered are the
        recorded model inputs, and closure, the message budget
        (`ceiling × prompt_window − base`) and the budget trim are recomputed
        from the stored rows.  `matches_recorded` is
        the replayed final message selection against the recorded `final`.
        """
        policy = self.policy
        settings = policy.settings
        prompt_window = int(event.get("prompt_window") or 0)
        head_tokens = int(event.get("head_tokens") or 0)
        carried_tokens = int(event.get("carried_tokens") or 0)
        base_cost = int(event.get("base_cost") or (head_tokens + carried_tokens))
        ceiling_now = float(ceiling if ceiling is not None else settings.ceiling)
        budget = int(prompt_window * ceiling_now) - base_cost

        base_ids = [
            mid
            for value in event.get("keep") or []
            if (mid := _saved_id(value)) is not None
        ]
        funnel = event.get("recall_funnel")
        if funnel is None:
            order = [
                mid
                for value in event.get("recall_kept") or []
                if (mid := _saved_id(value)) is not None
            ]
            inherited: tuple[str, ...] = ()
            mismatches: tuple[str, ...] = ()
        else:
            order = _replayed_order(funnel, policy)
            inherited = INHERITED_SETTINGS
            recorded_settings = event.get("settings") or {}
            own = asdict(settings)
            mismatches = tuple(
                name
                for name in INHERITED_SETTINGS
                if name in recorded_settings
                and recorded_settings[name] != own.get(name)
            )
        screen_offered = {
            mid
            for value in event.get("screen_offered") or []
            if (mid := _saved_id(value)) is not None
        }
        screen_kept = {
            mid
            for value in event.get("screen_kept") or []
            if (mid := _saved_id(value)) is not None
        }
        # **The screen's drops are the offered-minus-kept rows only.**  A
        # counterfactual floor can recall messages the screen was never shown;
        # those pass through rather than being dropped by a record that never
        # judged them.  An event with no offered list keeps the whole pool.
        dropped_by_screen = screen_offered - screen_kept

        recorded_final = [
            mid
            for value in event.get("final") or []
            if (mid := _saved_id(value)) is not None
        ]
        # **A recalled message may be half an exchange**, and the live rebuild
        # adds its exchange partners so closure can keep the exchange whole
        # (`store_rebuild`).  The replay derives them from the replayed order the
        # same way, so a new floor that drops the hit also drops its partners.
        recalled_ids = list(order)
        known_recalled = set(order)
        for partner in store.exchange_partners(order) if order else []:
            partner_id = int(partner.message_id)
            if partner_id not in known_recalled and not partner.body_unreadable:
                known_recalled.add(partner_id)
                recalled_ids.append(partner_id)
        needed: list[int] = []
        for mid in [*base_ids, *recorded_final, *recalled_ids]:
            if mid not in needed:
                needed.append(mid)
        records, missing = store.fetch_messages(needed) if needed else ([], [])
        if missing:
            raise ValueError(f"message(s) {missing} are not in the message store")
        by_id = {int(record.message_id): record for record in records}
        unreadable_ids = [mid for mid in needed if by_id[mid].body_unreadable]
        if unreadable_ids:
            raise ValueError(f"message(s) {unreadable_ids} have an unreadable body")
        base_rows = [
            row_of(
                str(mid),
                by_id[mid].message,
                channel=by_id[mid].channel,
                at=by_id[mid].created_at,
            )
            for mid in base_ids
            if mid in by_id
        ]
        recalled_rows = [
            row_of(
                str(mid),
                by_id[mid].message,
                channel=by_id[mid].channel,
                at=by_id[mid].created_at,
            )
            for mid in recalled_ids
            if mid in by_id
        ]
        complete = _ordered_rows([*base_rows, *recalled_rows])
        keep_now = [
            row.id for row in complete if _saved_id(row.id) not in dropped_by_screen
        ]
        complete_keep = selection.close(complete, keep_now, fixed=())
        saved_complete = list(complete)
        saved_keep = [row.id for row in saved_complete if row.id in complete_keep]
        final_ids, trimmed_ids = selection.trim_to_budget(
            saved_complete, saved_keep, budget=budget, fixed=()
        )
        final_int = [int(mid) for mid in final_ids]
        rendered = (
            render_kept(
                [by_id[mid].to_wire() for mid in final_int if mid in by_id],
                final_int,
                head=[],
            )
            if final_int
            else []
        )
        tokens = estimate_messages_tokens(rendered) + head_tokens + carried_tokens
        return {
            "policy": policy.name,
            "ceiling": ceiling_now,
            "base_cost": base_cost,
            "budget": budget,
            "headroom": "",
            "kept": list(dict.fromkeys(recalled_ids)),
            "over_budget": [int(mid) for mid in trimmed_ids],
            "target": final_int,
            "rendered_tokens": tokens,
            "prompt_window": prompt_window,
            "matches_recorded": recorded_final == final_int,
            "recorded_tokens": int(event.get("tokens") or 0),
            "inherited": inherited,
            "mismatches": mismatches,
            "relevant": tuple(int(mid) for mid in relevant),
            "pool_missing": False,
        }


# ── shared readers and renderers ─────────────────────────────────────────────


def _heads(
    messages: Sequence[Mapping[str, Any]], carried: int = 0
) -> list[dict[str, Any]]:
    """The fixed head messages: those before the carried tail with no saved id."""
    at = len(messages) - carried
    heads: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if index >= at:
            break
        if message.get("_mid") or message.get("mid"):
            continue
        heads.append(dict(message))
    return heads


def _ordered_rows(rows: Sequence[Row]) -> list[Row]:
    """Rows in time order: saved messages by id, then the running run's tail."""
    unique = {row.id: row for row in rows}

    def key(row: Row) -> tuple[int, int, int]:
        if row.id.startswith(CURRENT_PREFIX):
            try:
                return (1, 0, int(row.id[len(CURRENT_PREFIX) :]))
            except ValueError:
                return (1, 0, 0)
        try:
            return (0, int(row.id), 0)
        except ValueError:
            return (0, 0, 0)

    return sorted(unique.values(), key=key)


def _priority_rows(rows: Sequence[Row]) -> list[Row]:
    """Rows in the given order, each id once (the first occurrence wins)."""
    seen: set[str] = set()
    ordered: list[Row] = []
    for row in rows:
        if row.id in seen:
            continue
        seen.add(row.id)
        ordered.append(row)
    return ordered


def _replayed_order(funnel: Mapping[str, Any], policy: Any) -> list[int]:
    """The candidate message order *policy*'s score floors leave from the funnel."""
    if str(funnel.get("status") or "") != "asked":
        return []
    ranked = [
        (int(pair[0]), None if pair[1] is None else float(pair[1]))
        for pair in funnel.get("ranked") or []
    ]
    gated = [
        message_id
        for message_id, _ in gate_ranked(ranked, policy.settings.min_similarity)
    ]
    reranked = [(int(pair[0]), float(pair[1])) for pair in funnel.get("reranked") or []]
    if not reranked:
        return gated
    order: list[int] = []
    seen: set[int] = set()
    for message_id, score in reranked:
        if score >= policy.settings.rerank_min_score and message_id not in seen:
            seen.add(message_id)
            order.append(message_id)
    return order


def _fetch(
    store: MessageStore, message_ids: Sequence[int]
) -> tuple[list[Any], list[int]]:
    """The stored records, with missing ids carried rather than dropped."""
    return store.fetch_messages(message_ids)


def _strict_records(store: MessageStore, message_ids: Sequence[int]) -> list[Any]:
    """Those records, with a missing or damaged one as the tool's error."""
    try:
        return store.messages_by_ids(message_ids)
    except (MissingMessages, UnreadableMessages) as exc:
        raise ToolError(str(exc)) from None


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


def _rerank_text(message: Mapping[str, Any]) -> str:
    """The text a cross-encoder judges for one message, clipped."""
    return message_text(message)[:RERANK_DOC_CHARS]


def _read_count(payload: Mapping[str, Any], key: str) -> int:
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise unreadable("the context store", "report the rebuild's counts", payload)
    return value


def _tool_error(sentence: str) -> ToolError:
    return ToolError(sentence)
