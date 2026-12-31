"""The `static_window` live-context kind: a fixed basline view.

The evaluation lane compares `messages.live_context` policies.  This kind is the
baseline: the live context is exactly the keep-list it starts with (the case's
`context` seed) and every saved run joins it; there is no decision model, no
recall, no screen, no closure and no trim.  Seeded with the whole history it is
the **whole-context** condition; seeded with the most recent exchanges it is the
**recency-window** condition.

It owns no harness tool: the model cannot edit the view, and the harness asks
the policy for no call.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens
from slife.libs.live_context.contract import HarnessTool
from slife.libs.live_context.kinds.static_window.settings import StaticWindowSettings

CURRENT_PREFIX = "cur."


@dataclass(frozen=True)
class StaticWindowPolicy:
    """The static-window kind: the agent sets nothing, the harness sets nothing."""

    name: str = "static_window"
    settings: StaticWindowSettings = field(default_factory=StaticWindowSettings)

    @property
    def kind(self) -> str:
        return "static_window"

    def tools(self) -> tuple[HarnessTool, ...]:
        return ()

    def required_tools(self) -> tuple[str, ...]:
        return ()

    def model_visible_tools(self) -> tuple[str, ...]:
        return ()

    def message_cost(self, message: Mapping[str, Any]) -> int:
        return estimate_message_tokens(message)

    def live_id(self, messages: Sequence[Message], index: int, opening: int) -> str:
        """The live id of the message at *index*: its saved id, `cur.N`, or `""`."""
        if index < len(messages) and messages[index].mid:
            return messages[index].mid
        if index < opening:
            return ""
        return f"{CURRENT_PREFIX}{index - opening}"


#: The shipped `static_window` definition, for a built-in base.
STATIC_WINDOW = StaticWindowPolicy()
