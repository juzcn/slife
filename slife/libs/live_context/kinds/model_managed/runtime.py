"""The `model_managed` kind's flow: live state, agent side, store-side pipeline.

**The model owns its view.**  The agent calls `_context_view` to read the
view's index or set the view to the ids it names; it looks the message log up
with the fixed tools (`message_list`, `message_read`, `message_search`,
`message_summarize`).  No decision model is called, no recall runs and no row
is fixed: the harness enforces only wire legality (a tool exchange stays whole)
and the hard window bound (`fit_at` of the prompt window) through the
deterministic `_context_fit`, which `trim_call` asks for before every model
call when the projected request is over the bound.

**One state for every kind.**  `kept` is the ordered saved message ids the
view is made of, persisted as `{"kept": [...]}` — the same payload
`message_granularity` writes, so one `messages.db` stays readable when the
selected policy changes on restart.  The running run's messages are the carried
tail, addressed `cur.{index}` from the run's opening; a message hidden from
this run's view is a live id in the run-scoped `hidden` set, never persisted.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from fastmcp.exceptions import ToolError

from slife import __version__
from slife.helpers.clock import now
from slife.helpers.threads import off_loop
from slife.lab.trace import TRACE_VERSION
from slife.libs.agent.context import context_usage, normalise_mids
from slife.libs.agent.events import ContextRebuilt, ViewCompacted
from slife.libs.agent.loop import AutoCall
from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens, estimate_messages_tokens
from slife.libs.live_context.contract import (
    AgentContext,
    ContextTransport,
    DecisionCall,
    DecisionMaterial,
    Restored,
    StoreServices,
    ToolRefusal,
    context_messages,
    read_messages,
    tool_for,
)
from slife.libs.live_context.kinds.model_managed.policy import ModelManagedPolicy
from slife.libs.live_context.kinds.model_managed.view import (
    Row,
    close_ids,
    current_address,
    fit_drops,
    heads,
    heads_from_wire,
    preview,
    render_kept,
    rows_from_wire,
    rows_of,
    visible_rows,
)
from slife.libs.plugin.protocol import UnreadableAnswer, describe, unreadable
from slife.libs.store.db import MessageStore, MissingMessages, UnreadableMessages

logger = logging.getLogger(__name__)

#: Tokens reserved, inside the hard bound, for the tool pair a view edit or a
#: fit writes right after it (the harness call and its report).  The pair is
#: appended after the edit and would otherwise push a view fitted exactly to
#: the bound over it again; scaled down for very small bounds so a tiny test
#: window still has a target to aim at.
FIT_PAIR_ALLOWANCE = 256


@dataclass
class MMState:
    """The model-managed live state for one conversation (or task clone).

    `kept` is the persisted part: the ordered ids of the saved messages the
    view is made of.  `hidden` (live ids hidden from this run's view),
    `run_opening` (where the running run's messages start) and `fit_quiet`
    (the message count at or below which no automatic fit fires again, so one
    boundary asks for at most one fit) are run-scoped and never persisted.
    """

    kept: list[int] = field(default_factory=list)
    #: Visible live ids this run has hidden (a running-run message, `cur.N`).
    hidden: set[str] = field(default_factory=set)
    run_opening: int = 0
    #: The message-list length at which the last fit pair has landed; the
    #: automatic fit stays quiet until the list grows past it.
    fit_quiet: int = 0


def _row_text(row: Row) -> str:
    """One listing line: id, role, kind, estimated cost and a short preview."""
    return json.dumps(
        {
            "id": row.id,
            "role": row.role,
            "kind": row.kind,
            "tokens": row.tokens,
            "preview": preview(row.message),
        },
        ensure_ascii=False,
    )


def _tools_tokens(live: Any) -> int:
    """The tool list's estimated prompt tokens, or 0 for a loop that cannot say."""
    counter = getattr(live, "tools_tokens", None)
    if not callable(counter):
        return 0
    value = counter()
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


class ModelManagedRuntime:
    """The `model_managed` flow — the kind's agent-side and store-side halves."""

    def __init__(self, policy: ModelManagedPolicy) -> None:
        self.policy = policy

    # ── live state: codec and view ──────────────────────────────────────

    def fresh_state(self) -> MMState:
        """A brand-new conversation's live state: no saved messages kept."""
        return MMState()

    def initial_state(self, message_ids: Sequence[int]) -> MMState:
        """The live state keeping exactly those saved messages."""
        kept: list[int] = []
        for value in message_ids:
            message_id = int(value)
            if message_id not in kept:
                kept.append(message_id)
        return MMState(kept=kept)

    def encode_state(self, state: MMState) -> dict[str, Any]:
        """The persisted payload: the kept message ids, in view order."""
        return {"kept": [int(mid) for mid in state.kept]}

    def decode_state(self, payload: Any) -> MMState:
        """The live state a stored payload describes; a damaged one is a ValueError."""
        if payload is None:
            return MMState()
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
        return MMState(kept=kept)

    def new_run(self, state: MMState) -> None:
        """A new run's view starts whole: nothing is hidden."""
        state.hidden.clear()
        state.fit_quiet = 0

    def on_run_saved(self, state: MMState, message_ids: Sequence[int]) -> None:
        """A saved run joins the view: its message ids are kept in order."""
        for value in message_ids:
            message_id = int(value)
            if message_id not in state.kept:
                state.kept.append(message_id)

    def opening(self, state: MMState) -> int:
        """Where the running run's messages start in the host's list."""
        return state.run_opening

    def set_opening(self, state: MMState, index: int) -> None:
        """Move the running run's opening index."""
        state.run_opening = int(index)

    def state_messages(self, state: MMState) -> list[int]:
        """The saved message ids the view is made of, in order."""
        return list(state.kept)

    def present(self, messages: Sequence[Message], state: MMState) -> list[Message]:
        """The messages the model is sent: the live list minus the hidden ids."""
        opening = state.run_opening
        hidden = state.hidden
        out: list[Message] = []
        for index, message in enumerate(messages):
            mid = message.mid or (
                current_address(index - opening) if index >= opening else ""
            )
            if mid and mid in hidden:
                continue
            out.append(message)
        return out

    def live_id(self, messages: Sequence[Message], index: int, state: MMState) -> str:
        """The internal id the loop's events name the message at *index* with."""
        return self.policy.live_id(messages, index, state.run_opening)

    # ── agent side: restore ─────────────────────────────────────────────

    async def restore(
        self,
        transport: ContextTransport,
        identity: tuple[str, str],
        messages: Sequence[Message],
    ) -> Restored:
        """Put a conversation back on the view it kept when it last stopped."""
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

    def input_delivered(self, state: MMState, channel: str = "") -> None:
        """A `_check_new_input` message landed: nothing automatic follows."""
        return None

    async def boundary_call(self, ctx: AgentContext) -> AutoCall | None:
        """No automatic selection: the agent edits its view with `_context_view`."""
        return None

    def _bound(self, ctx: AgentContext) -> int:
        """The hard bound: `fit_at` of the prompt window, or 0 with no window."""
        if ctx.prompt_window <= 0:
            return 0
        return int(ctx.prompt_window * self.policy.settings.fit_at)

    def _allowance(self, bound: int) -> int:
        """The pair reserve inside *bound*, never above a tenth of it."""
        return min(FIT_PAIR_ALLOWANCE, int(bound * 0.1)) if bound > 0 else 0

    def _fixed_cost(self, ctx: AgentContext) -> int:
        """What rides every request before the rows: fixed head and tool schemas."""
        opening = min(ctx.state.run_opening, len(ctx.messages))
        head = estimate_messages_tokens(heads(ctx.messages, opening))
        return head + _tools_tokens(ctx.live)

    def _fit(self, ctx: AgentContext) -> tuple[list[str], int, int, int, int]:
        """`(dropped ids, before, after, bound, target)` for the current view.

        The rows are fitted under *target* — the bound less the reserve for the
        report pair the edit writes — so appending that pair leaves the view
        under the bound.
        """
        opening = min(ctx.state.run_opening, len(ctx.messages))
        rows = visible_rows(rows_of(ctx.messages, opening), ctx.state.hidden)
        fixed = self._fixed_cost(ctx)
        bound = self._bound(ctx)
        target = bound - self._allowance(bound)
        before = fixed + sum(row.tokens for row in rows)
        drops = fit_drops(rows, budget=target - fixed)
        dropped = set(drops)
        after = fixed + sum(row.tokens for row in rows if row.id not in dropped)
        return drops, before, after, bound, target

    async def trim_call(self, ctx: AgentContext) -> AutoCall | None:
        """The automatic `_context_fit` call when the view is over the hard bound.

        **Only when the drops actually meet the target.**  A view whose fixed
        head, tool schemas and newest exchange alone exceed the bound cannot be
        fitted; firing the call then would only append a fit pair that the
        next boundary drops again — an endless loop.  So the fixed overhead is
        reported as over-bound, not churned.  And after one fit the marker
        `fit_quiet` keeps the next auto call in the same boundary quiet until
        the list grows past the pair the fit wrote.
        """
        if ctx.live is None:
            return None
        if ctx.state.fit_quiet and len(ctx.messages) <= ctx.state.fit_quiet:
            return None
        fit_tool = tool_for(ctx.policy, "trim")
        if not ctx.live.declares(fit_tool.name):
            return None
        if ctx.prompt_window <= 0:
            return None
        drops, before, after, bound, target = self._fit(ctx)
        if before <= bound or not drops or after > target:
            return None
        return AutoCall(fit_tool.name, arguments={})

    # ── agent side: the harness tool bodies ─────────────────────────────

    async def apply_tool(
        self, ctx: AgentContext, name: str, arguments: Mapping[str, Any]
    ) -> str:
        """Apply one of this kind's harness tools and answer its report."""
        by_name = {tool.name: tool for tool in ctx.policy.tools()}
        tool = by_name.get(name)
        if tool is None:
            raise KeyError(f"the {ctx.policy.kind!r} policy owns no tool {name!r}")
        if tool.role == "select":
            return await self._apply_view(ctx, arguments.get("keep"))
        if tool.role == "trim":
            return await self._apply_fit(ctx)
        raise KeyError(
            f"the {ctx.policy.kind!r} policy's {tool.role!r} tool has no body"
        )

    def _listing(self, ctx: AgentContext) -> str:
        """The view's index and the numbers the agent needs to edit it."""
        opening = min(ctx.state.run_opening, len(ctx.messages))
        rows = visible_rows(rows_of(ctx.messages, opening), ctx.state.hidden)
        fixed = self._fixed_cost(ctx)
        row_tokens = sum(row.tokens for row in rows)
        bound = self._bound(ctx)
        lines = [
            f"VIEW: {len(rows)} message(s), ~{fixed + row_tokens:,} projected tokens"
            + (
                f" (prompt window {ctx.prompt_window:,}, hard bound ~{bound:,})"
                if ctx.prompt_window > 0
                else ""
            )
            + (
                f"; last measured call {ctx.context_tokens:,}"
                if ctx.context_tokens
                else ""
            )
            + ".",
            "Call `_context_view(keep=[...])` with the ids to keep — every id not "
            "listed leaves the view; saved ids from `message_list` / "
            "`message_search` may be named too.",
        ]
        lines.extend(_row_text(row) for row in rows)
        if not rows:
            lines.append("(no messages in the view; the fixed head is always sent)")
        return "\n".join(lines)

    async def _apply_view(self, ctx: AgentContext, keep: Any) -> str:
        """`_context_view`: list the view, or set it to the ids named in *keep*."""
        if keep is None:
            return self._listing(ctx)
        if not isinstance(keep, list) or any(
            not isinstance(value, str) or not value.strip() for value in keep
        ):
            raise ToolRefusal(
                "the keep-list must be a JSON array of live message ids — the "
                "ids `_context_view` listed; nothing changed."
            )
        requested = normalise_mids(value.strip() for value in keep)
        opening = min(ctx.state.run_opening, len(ctx.messages))
        rows = rows_of(ctx.messages, opening)
        row_ids = {row.id for row in rows}
        unknown = [mid for mid in requested if mid not in row_ids and not mid.isdigit()]
        known = [mid for mid in requested if mid in row_ids or mid.isdigit()]
        if requested and not known:
            raise ToolRefusal(
                "the keep-list named no message in this view or the saved "
                f"message log ({unknown}); nothing changed."
            )
        closed = close_ids(rows, known)
        repaired = [
            mid for mid in sorted(closed & row_ids) if mid not in set(requested)
        ]
        new_kept: list[int] = [
            int(row.id) for row in rows if row.saved and row.id in closed
        ]
        for mid in requested:
            if mid.isdigit() and mid not in row_ids and int(mid) not in new_kept:
                new_kept.append(int(mid))
        new_kept.sort()
        cur_ids = [row.id for row in rows if not row.saved]
        new_hidden = {mid for mid in cur_ids if mid not in closed}
        outcome = await self._rebuild(ctx, new_kept, new_hidden)
        notes: list[str] = []
        if unknown:
            notes.append(f"ignored unknown id(s): {', '.join(unknown)}")
        if outcome["partners"]:
            notes.append(
                f"kept {len(outcome['partners'])} tool-exchange partner(s) so "
                "the sequence stays legal"
            )
        elif repaired:
            notes.append(
                f"kept {len(repaired)} tool-exchange partner(s) so the "
                "sequence stays legal"
            )
        if outcome["saved_dropped"]:
            notes.append(
                f"dropped {outcome['saved_dropped']} saved message(s) from the "
                "view (still in the message log)"
            )
        if outcome["hidden"]:
            notes.append(
                f"hid {outcome['hidden']} running message(s) from this run's view"
            )
        fit = await self._enforce(ctx)
        if fit:
            notes.append(fit)
        report = (
            f"View: kept {outcome['kept']} saved and {outcome['running']} running "
            f"message(s), ~{outcome['tokens']:,} projected tokens"
            + (f" (hard bound ~{outcome['bound']:,})" if outcome["bound"] > 0 else "")
            + "."
        )
        if notes:
            report += " " + "; ".join(notes) + "."
        report += (
            " The message log keeps every message; the next run starts from the "
            "saved view."
        )
        return report

    async def _apply_fit(self, ctx: AgentContext) -> str:
        """`_context_fit`: drop whole earliest atoms until the view fits the bound."""
        drops, before, after, bound, target = self._fit(ctx)
        if before <= bound:
            return (
                f"Fits: ~{before:,} projected tokens"
                + (f" of the hard bound ~{bound:,}" if bound > 0 else "")
                + " — nothing dropped."
            )
        if not drops:
            return (
                f"Fits: ~{before:,} projected tokens against the hard bound "
                f"~{bound:,} — nothing droppable."
            )
        if after > target:
            return self._cannot_fit(before, after, bound)
        return await self._run_fit(ctx, drops, before, after)

    async def _enforce(self, ctx: AgentContext) -> str:
        """Fit the view if it is over the hard bound; answer the note or `""`."""
        if ctx.prompt_window <= 0:
            return ""
        drops, before, after, bound, target = self._fit(ctx)
        if before <= bound:
            return ""
        if not drops or after > target:
            return self._cannot_fit(before, after, bound)
        return await self._run_fit(ctx, drops, before, after)

    def _cannot_fit(self, before: int, after: int, bound: int) -> str:
        """The report when even the irreducible view is over the hard bound."""
        return (
            f"Over the hard bound: ~{before:,} projected tokens against ~{bound:,}; "
            f"the fixed head, tool schemas and newest exchange alone are ~{after:,}, "
            "so dropping older messages cannot fit the view — nothing dropped."
        )

    async def _run_fit(
        self, ctx: AgentContext, drops: Sequence[str], before: int, after: int
    ) -> str:
        """Apply one fit's drops: saved ids leave `kept`, running ids are hidden."""
        opening = min(ctx.state.run_opening, len(ctx.messages))
        rows = visible_rows(rows_of(ctx.messages, opening), ctx.state.hidden)
        drop_set = set(drops)
        saved_dropped = [row.id for row in rows if row.id in drop_set and row.saved]
        cur_dropped = [row.id for row in rows if row.id in drop_set and not row.saved]
        new_kept = [mid for mid in ctx.state.kept if str(mid) not in drop_set]
        if saved_dropped:
            outcome = await self._rebuild(
                ctx, new_kept, set(ctx.state.hidden) | set(cur_dropped)
            )
            saved_text = (
                f"; {outcome['saved_dropped']} saved message(s) left the saved view"
            )
        elif cur_dropped:
            old_hidden = set(ctx.state.hidden)
            ctx.state.hidden.update(cur_dropped)
            if ctx.live is not None and ctx.state.hidden != old_hidden:
                ctx.live.view_changed(ViewCompacted(tuple(sorted(ctx.state.hidden))))
            saved_text = ""
        else:
            saved_text = ""
        # The pair this report lands in is written after the tool returns;
        # keeping the auto fit quiet until the list grows past it stops the
        # same boundary from fitting again against its own report.
        ctx.state.fit_quiet = len(ctx.messages) + 2
        return (
            f"Fit: the view was over the hard bound (~{before:,} projected tokens); "
            f"dropped {len(drops)} message(s) from the view, now ~{after:,} tokens"
            f"{saved_text}. The message log keeps every message; the next run "
            "starts from the full log."
        )

    async def _rebuild(
        self, ctx: AgentContext, new_kept: Sequence[int], new_hidden: Collection[str]
    ) -> dict[str, Any]:
        """Render the requested kept rows through the store and adopt the answer."""
        opening = min(ctx.state.run_opening, len(ctx.messages))
        carried = len(ctx.messages) - opening
        old_kept = list(ctx.state.kept)
        old_hidden = set(ctx.state.hidden)
        try:
            payload = await ctx.transport.context_tool(
                "rebuild",
                {
                    "agent": ctx.identity[0],
                    "subagent": ctx.identity[1],
                    "messages": context_messages(ctx.messages),
                    "state": self.encode_state(MMState(kept=list(new_kept))),
                    "model": ctx.model,
                    "carried": carried,
                    "publish": ctx.publish,
                    "context_tokens": ctx.context_tokens,
                    "prompt_window": ctx.prompt_window,
                },
            )
        except UnreadableAnswer:
            raise
        except Exception as exc:  # noqa: BLE001 — a refused rebuild keeps the view
            reason = str(exc) or type(exc).__name__
            raise ToolRefusal(
                f"the view edit failed ({reason}); the view is unchanged."
            ) from None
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
        partners = payload.get("partners")
        tokens = payload.get("tokens")
        if not isinstance(tokens, int) or isinstance(tokens, bool):
            raise unreadable("the context store", "report the view's tokens", payload)
        ctx.messages[:] = rebuilt
        ctx.state.kept = list(state.kept)
        ctx.state.run_opening = len(rebuilt) - carried
        rebuilt_rows = rows_of(rebuilt, ctx.state.run_opening)
        valid_cur = {row.id for row in rebuilt_rows if not row.saved}
        ctx.state.hidden = {mid for mid in new_hidden if mid in valid_cur}
        changed = list(state.kept) != old_kept
        hidden_changed = ctx.state.hidden != old_hidden
        if ctx.live is not None:
            if changed or old_hidden:
                ctx.live.view_changed(
                    ContextRebuilt(tuple(self.state_messages(ctx.state)))
                )
            if hidden_changed:
                ctx.live.view_changed(ViewCompacted(tuple(sorted(ctx.state.hidden))))
        visible = visible_rows(rebuilt_rows, ctx.state.hidden)
        bound = (
            int(ctx.prompt_window * self.policy.settings.fit_at)
            if ctx.prompt_window > 0
            else 0
        )
        saved_dropped = len(set(old_kept) - set(state.kept))
        return {
            "kept": sum(1 for row in visible if row.saved),
            "running": sum(1 for row in visible if not row.saved),
            "tokens": tokens,
            "bound": bound,
            "partners": [int(mid) for mid in partners]
            if isinstance(partners, list)
            else [],
            "saved_dropped": saved_dropped,
            "hidden": sum(1 for mid in ctx.state.hidden if mid not in old_hidden),
            "changed": changed,
        }

    # ── decision call shaping (unused: this kind asks no decision model) ─

    def decision_call(self, role: str, material: DecisionMaterial) -> DecisionCall:
        """The model-managed kind asks no decision model."""
        raise KeyError(
            "the model_managed policy asks no decision model; "
            "the agent edits its view with _context_view"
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
            "state": self.encode_state(MMState()),
            "rows": [],
            "missing": [],
            "unreadable": [],
        }

    # ── store side: render the requested keep ───────────────────────────

    async def store_rebuild(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        carried: int,
        publish: bool,
    ) -> dict[str, Any]:
        """The `rebuild` RPC's answer: render the kept list the agent asked for.

        The agent's state payload is the requested keep-list (`{"kept": [...]}`);
        the store fetches those rows, expands each tool exchange so no half
        exchange can enter the view, renders fixed head + rows + carried tail
        and publishes the resulting state.  No model call is made here.
        """
        if state is None:
            raise _tool_error(
                "a model_managed view rebuild needs the requested keep-list"
            )
        try:
            wanted = self.decode_state(state)
        except ValueError as exc:
            raise _tool_error(str(exc)) from None
        store = services.store
        stored = await off_loop(store.context)
        if stored is not None:
            try:
                self.decode_state(stored)
            except ValueError as exc:
                raise _tool_error(str(exc)) from None
        requested = list(wanted.kept)
        asked = sorted(set(requested))
        partners = await off_loop(store.exchange_partners, asked) if asked else []
        partner_ids = sorted(
            {
                int(record.message_id)
                for record in partners
                if not record.body_unreadable
            }
            - set(asked)
        )
        all_ids = sorted(set(asked) | set(partner_ids))
        records = await off_loop(_strict_records, store, all_ids) if all_ids else []
        head = heads_from_wire(messages, carried)
        rebuilt = render_kept(
            [record.to_wire() for record in records],
            [int(record.message_id) for record in records],
            head=head,
        )
        if carried > 0:
            rebuilt.extend(dict(message) for message in messages[-carried:])
        new_kept = [int(record.message_id) for record in records]
        new_state = MMState(kept=new_kept)
        if publish:
            await off_loop(store.set_context, self.encode_state(new_state))
        head_tokens = estimate_messages_tokens(head)
        tail_tokens = (
            sum(
                estimate_message_tokens(message)
                for message in rebuilt[len(head) + len(records) :]
            )
            if carried > 0
            else 0
        )
        tokens = estimate_messages_tokens(rebuilt)
        changed = new_kept != list(self._previous_kept(stored))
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
                    "settings": asdict(self.policy.settings),
                    "in_hand": list(asked),
                    "carried": carried,
                    "requested": asked,
                    "partners": partner_ids,
                    "final": new_kept,
                    "head_tokens": head_tokens,
                    "carried_tokens": tail_tokens,
                    "base_cost": head_tokens + tail_tokens,
                    "tokens": tokens,
                    "changed": changed,
                }
            )
        services.logger.info(
            "view_rebuilt messages=%d kept=%d partners=%d carried=%d published=%s",
            len(rebuilt),
            len(new_kept),
            len(partner_ids),
            carried,
            publish,
        )
        return {
            "messages": rebuilt,
            "state": self.encode_state(new_state),
            "kept": len(new_kept),
            "partners": partner_ids,
            "tokens": tokens,
        }

    def _previous_kept(self, stored: Any | None) -> Sequence[int]:
        """The stored kept ids, for the trace's `changed` and the log."""
        if stored is None:
            return ()
        try:
            return self.decode_state(stored).kept
        except ValueError:
            return ()

    # ── store side: the transient trim (the fit rule over the wire) ─────

    async def store_trim(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        hidden: list[str],
        carried: int = 0,
    ) -> dict[str, Any]:
        """The `trim` RPC's answer: the hard-bound fit over the visible wire rows.

        The live path computes the same rule agent-side (`_apply_fit`), where
        the tool-schema reserve is known; this is the RPC face of it for a
        caller that holds only the wire list.
        """
        try:
            self.decode_state(state)
        except ValueError as exc:
            raise _tool_error(str(exc)) from None
        hidden_set = set(hidden)
        rows = [
            row for row in rows_from_wire(messages, carried) if row.id not in hidden_set
        ]
        head = heads_from_wire(messages, carried)
        head_tokens = estimate_messages_tokens(head)
        bound = int(services.prompt_window * self.policy.settings.fit_at)
        target = bound - self._allowance(bound)
        drops = fit_drops(rows, budget=target - head_tokens)
        dropped = set(drops)
        kept_tokens = head_tokens + sum(
            row.tokens for row in rows if row.id not in dropped
        )
        tokens_text = context_usage(kept_tokens, services.prompt_window)[0]
        return {
            "dropped": drops,
            "hidden": sorted(hidden_set | dropped),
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
        """Put a recorded view rebuild through this policy under *ceiling*."""
        settings = self.policy.settings
        prompt_window = int(event.get("prompt_window") or 0)
        head_tokens = int(event.get("head_tokens") or 0)
        carried_tokens = int(event.get("carried_tokens") or 0)
        base_cost = int(event.get("base_cost") or (head_tokens + carried_tokens))
        ceiling_now = float(ceiling if ceiling is not None else settings.fit_at)
        budget = int(prompt_window * ceiling_now) - base_cost
        recorded_final = [
            mid
            for value in event.get("final") or []
            if (mid := _saved_id(value)) is not None
        ]
        try:
            records = store.messages_by_ids(recorded_final) if recorded_final else []
        except (MissingMessages, UnreadableMessages) as exc:
            raise ValueError(str(exc)) from None
        rendered = render_kept(
            [record.to_wire() for record in records], recorded_final, head=[]
        )
        tokens = estimate_messages_tokens(rendered) + head_tokens + carried_tokens
        return {
            "policy": self.policy.name,
            "ceiling": ceiling_now,
            "base_cost": base_cost,
            "budget": budget,
            "headroom": "",
            "kept": list(recorded_final),
            "over_budget": [],
            "target": list(recorded_final),
            "rendered_tokens": tokens,
            "prompt_window": prompt_window,
            "matches_recorded": True,
            "recorded_tokens": int(event.get("tokens") or 0),
            "inherited": (),
            "mismatches": (),
            "relevant": tuple(int(mid) for mid in relevant),
            "pool_missing": False,
        }


# ── shared readers and renderers ─────────────────────────────────────────────


def _saved_id(mid: Any) -> int | None:
    """The saved message id a trace value names, or None for a running row."""
    if isinstance(mid, bool):
        return None
    if isinstance(mid, int) and mid >= 0:
        return mid
    if isinstance(mid, str) and mid.isdigit():
        return int(mid)
    return None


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


def _tool_error(sentence: str) -> ToolError:
    return ToolError(sentence)
