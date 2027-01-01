"""The `static_window` live-context kind: a fixed baseline view.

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

from dataclasses import dataclass, field

from slife.libs.live_context.contract import KeptMessagesPolicy
from slife.libs.live_context.kinds.static_window.settings import StaticWindowSettings


@dataclass(frozen=True)
class StaticWindowPolicy(KeptMessagesPolicy):
    """The static-window kind: the agent sets nothing, the harness sets nothing."""

    name: str = "static_window"
    settings: StaticWindowSettings = field(default_factory=StaticWindowSettings)

    @property
    def kind(self) -> str:
        return "static_window"


#: The shipped `static_window` definition, for a built-in base.
STATIC_WINDOW = StaticWindowPolicy()
