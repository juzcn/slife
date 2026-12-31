"""The `static_window` live-context kind: a fixed baseline view.

The evaluation lane's baseline: the view is the seeded keep-list (the case's
`context`) and grows by each saved run.  No decision model, no recall, no
screen, no closure, no trim and no harness tool.  Seeded with the whole history
it is the whole-context condition; seeded with the last exchanges it is the
recency-window condition.
"""

from __future__ import annotations

from slife.libs.live_context.kinds.static_window.policy import (
    STATIC_WINDOW,
    StaticWindowPolicy,
)
from slife.libs.live_context.kinds.static_window.settings import StaticWindowSettings

__all__ = [
    "STATIC_WINDOW",
    "StaticWindowPolicy",
    "StaticWindowSettings",
]
