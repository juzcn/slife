"""The `static_window` runtime: a fixed view, seeded by the case and grown by save.

It is the evaluation lane's baseline half: `initial_state` takes the seeded
keep-list (`case.context`), `on_run_saved` appends the new run's message ids,
`restore` / `store_restore` render that keep-list back from the store, and
nothing is decided, recalled, screened or trimmed.  There is no harness tool.

The state payload is `{"kept": [...]}` — the same shape the other kinds write,
so one `messages.db` stays readable across a policy change.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastmcp.exceptions import ToolError

from slife.helpers.threads import off_loop
from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens
from slife.libs.live_context.contract import (
    AgentContext,
    ContextTransport,
    DecisionCall,
    DecisionMaterial,
    Restored,
    StoreServices,
    read_messages,
)
from slife.libs.live_context.kinds.static_window.policy import StaticWindowPolicy
from slife.libs.plugin.protocol import unreadable


@dataclass
class SWState:
    """The static-window live state: the saved message ids the view is made of."""

    kept: list[int] = field(default_factory=list)
    run_opening: int = 0


def _render_kept(
    rows: Sequence[Mapping[str, Any]],
    kept: Sequence[int],
    *,
    head: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The messages of the kept ids: fixed head, then each kept row with `_mid`,
    `_at` and `_channel` on the envelope."""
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


class StaticWindowRuntime:
    """The static-window flow: codec, view, restore; no decisions, no tools."""

    def __init__(self, policy: StaticWindowPolicy) -> None:
        self.policy = policy

    # ── live state: codec and view ──────────────────────────────────────

    def fresh_state(self) -> SWState:
        return SWState()

    def initial_state(self, message_ids: Sequence[int]) -> SWState:
        kept: list[int] = []
        for value in message_ids:
            message_id = int(value)
            if message_id not in kept:
                kept.append(message_id)
        return SWState(kept=kept)

    def encode_state(self, state: SWState) -> dict[str, Any]:
        return {"kept": [int(mid) for mid in state.kept]}

    def decode_state(self, payload: Any) -> SWState:
        if payload is None:
            return SWState()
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
        return SWState(kept=kept)

    def new_run(self, state: SWState) -> None:
        return None

    def on_run_saved(self, state: SWState, message_ids: Sequence[int]) -> None:
        for value in message_ids:
            message_id = int(value)
            if message_id not in state.kept:
                state.kept.append(message_id)

    def opening(self, state: SWState) -> int:
        return state.run_opening

    def set_opening(self, state: SWState, index: int) -> None:
        state.run_opening = int(index)

    def state_messages(self, state: SWState) -> list[int]:
        return list(state.kept)

    def present(self, messages: Sequence[Message], state: SWState) -> list[Message]:
        return list(messages)

    def live_id(self, messages: Sequence[Message], index: int, state: SWState) -> str:
        return self.policy.live_id(messages, index, state.run_opening)

    # ── agent side ──────────────────────────────────────────────────────

    async def restore(
        self,
        transport: ContextTransport,
        identity: tuple[str, str],
        messages: Sequence[Message],
    ) -> Restored:
        """Put a conversation back on the view it had when it last stopped."""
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

    def input_delivered(self, state: SWState) -> None:
        return None

    async def boundary_call(self, ctx: AgentContext) -> None:
        """No decision model: the view is fixed."""
        return None

    async def trim_call(self, ctx: AgentContext) -> None:
        """No trim: the view is fixed (the prompt window bounds the whole request)."""
        return None

    async def apply_tool(
        self, ctx: AgentContext, name: str, arguments: Mapping[str, Any]
    ) -> str:
        raise KeyError(f"the static_window policy owns no tools (got {name!r})")

    def decision_call(self, role: str, material: DecisionMaterial) -> DecisionCall:
        raise KeyError("the static_window policy asks no decision model")

    # ── store side ──────────────────────────────────────────────────────

    async def store_restore(
        self,
        services: StoreServices,
        stored: Any | None,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The `restore` RPC's answer: the kept messages replayed from their rows."""
        if stored is None:
            return self._empty_restore(messages)
        try:
            state = self.decode_state(stored)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if not state.kept:
            return self._empty_restore(messages)
        records, missing = await off_loop(
            services.store.fetch_messages, state.kept
        )
        unreadable_rows = [
            record.message_id for record in records if record.body_unreadable
        ]
        readable = [
            record.to_wire() for record in records if not record.body_unreadable
        ]
        rebuilt = _render_kept(readable, state.kept, head=messages)
        services.logger.info(
            "static_window restored %d message(s)", len(rebuilt) - len(messages)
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
            "state": self.encode_state(SWState()),
            "rows": [],
            "missing": [],
            "unreadable": [],
        }

    async def store_rebuild(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        carried: int,
        publish: bool,
    ) -> dict[str, Any]:
        """The static window never rebuilds: this RPC has no meaning for it."""
        raise ToolError("the static_window policy has no rebuild")

    async def store_trim(
        self,
        services: StoreServices,
        messages: list[dict[str, Any]],
        state: Any,
        hidden: list[str],
        carried: int = 0,
    ) -> dict[str, Any]:
        """The static window never trims: report the view as it is."""
        seen = len(messages) - max(0, carried)
        return {
            "dropped": [],
            "hidden": list(hidden),
            "seen": seen,
            "decision": "",
            "tokens": "",
        }

    def replay_event(
        self,
        event: Mapping[str, Any],
        store: Any,
        *,
        ceiling: float | None = None,
        relevant: Sequence[int] = (),
    ) -> dict[str, Any]:
        """The static window writes no rebuild events; replay is the recorded state."""
        final = list(event.get("final") or [])
        return {
            "policy": self.policy.name,
            "ceiling": float(ceiling or 0.0),
            "base_cost": 0,
            "budget": 0,
            "headroom": "",
            "kept": final,
            "over_budget": [],
            "target": final,
            "rendered_tokens": int(event.get("tokens") or 0),
            "prompt_window": int(event.get("prompt_window") or 0),
            "matches_recorded": True,
            "recorded_tokens": int(event.get("tokens") or 0),
            "inherited": (),
            "mismatches": (),
            "relevant": tuple(int(mid) for mid in relevant),
            "pool_missing": False,
        }
