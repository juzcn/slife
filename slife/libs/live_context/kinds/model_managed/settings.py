"""The `model_managed` kind's settings: what one of its definitions may write.

* `fit_at` — the hard bound as a fraction of the prompt window: before every
  model call the view is held at or below this share by the deterministic fit.

The retrieval weight (`keyword_weight`) is the `messages.live_context`
surface's shared setting, not a policy parameter.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.host.section import Field, bound, read_number


@dataclass(frozen=True)
class ModelManagedSettings:
    """The `model_managed` kind's settings."""

    fit_at: float = 0.9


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
)
