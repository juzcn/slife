"""The `static_window` kind's settings: a fixed view, no decision model, no harness tool.

This is a baseline kind for evaluation: the live context is the seeded keep-list
(whatever the case's `context` names) and grows by each saved run; nothing is
selected, recalled, screened or trimmed.  It exists to give the evaluation lane
whole-context and recency-window conditions without a decision model.

* `keyword_weight` — the keyword leg's weight in `message_search`; the shared
  search tool reads it from whichever policy is selected.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.host.section import Field, bound, read_number


@dataclass(frozen=True)
class StaticWindowSettings:
    """The `static_window` kind's settings."""

    keyword_weight: float = 1.0


#: The fields a `static_window` definition may write.
FIELDS: tuple[Field, ...] = (
    Field(
        "keyword_weight",
        read_number,
        check=bound(lambda weight: weight >= 0, "{value} is negative"),
    ),
)
