"""The `model_managed` kind's settings: what one of its definitions may write.

* `fit_at` — the hard bound as a fraction of the prompt window: before every
  model call the view is held at or below this share by the deterministic fit.
* `keyword_weight` — the keyword leg's weight in `message_search`; the shared
  search tool reads it from whichever policy is selected.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.host.section import Field, bound, read_number


@dataclass(frozen=True)
class ModelManagedSettings:
    """The `model_managed` kind's settings."""

    fit_at: float = 0.9
    keyword_weight: float = 1.0


#: The fields a `model_managed` definition may write.
FIELDS: tuple[Field, ...] = (
    Field(
        "fit_at",
        read_number,
        check=bound(
            lambda fraction: 0 < fraction <= 1,
            "{value} is not a window fraction (0 < fit_at <= 1)",
        ),
    ),
    Field(
        "keyword_weight",
        read_number,
        check=bound(lambda weight: weight >= 0, "{value} is negative"),
    ),
)
