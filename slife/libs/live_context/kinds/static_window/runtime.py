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

from slife.libs.agent.messages import Message
from slife.libs.live_context.contract import (
    AgentContext,
    DecisionCall,
    DecisionMaterial,
    KeptRuntime,
    StoreServices,
)


@dataclass
class SWState:
    """The static-window live state: the saved message ids the view is made of."""

    kept: list[int] = field(default_factory=list)
    run_opening: int = 0


class StaticWindowRuntime(KeptRuntime):
    """The static-window flow: codec, view, restore; no decisions, no tools."""

    state_type = SWState

    # ── live state: codec and view ──────────────────────────────────────

    def new_run(self, state: SWState) -> None:
        return None

    def present(self, messages: Sequence[Message], state: SWState) -> list[Message]:
        return list(messages)

    # ── agent side ──────────────────────────────────────────────────────

    def input_delivered(
        self, state: SWState, channel: str = "", text: str = ""
    ) -> None:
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
        keyword_weight: float | None = None,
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
