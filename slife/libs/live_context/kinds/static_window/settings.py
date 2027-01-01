"""The `static_window` kind's settings: a fixed view, no decision model, no harness tool.

This is a baseline kind for evaluation: the live context is the seeded keep-list
(whatever the case's `context` names) and grows by each saved run; nothing is
selected, recalled, screened or trimmed.  It exists to give the evaluation lane
whole-context and recency-window conditions without a decision model.  It takes
no definition parameters; `keyword_weight` is the `messages.live_context`
surface's shared setting.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.host.section import Field


@dataclass(frozen=True)
class StaticWindowSettings:
    """The `static_window` kind's settings: no definition parameters."""


#: The fields a `static_window` definition may write.
FIELDS: tuple[Field, ...] = ()
