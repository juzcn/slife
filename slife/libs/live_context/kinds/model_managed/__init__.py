"""The `model_managed` live-context kind: the agent owns its own view.

The kind's package owns:

* `policy.py` — `ModelManagedPolicy`, the pure value: tool descriptors, the
  message price and the live-id scheme;
* `settings.py` — the kind's definition fields (`fit_at`, `keyword_weight`);
* `tools.py` — the names, descriptions and schema of `_context_view` (list or
  set the view) and `_context_fit` (the hard bound);
* `view.py` — the pure row arithmetic: addresses, atoms (tool exchanges whole),
  keep closure, the hard-bound drop rule and rendering a kept list;
* `runtime.py` — `MMState` and `ModelManagedRuntime`: the live-state codec,
  the agent-side tool bodies and the auto-fit check, and the store-side
  `restore` / `rebuild` / `trim` plus the offline replay.

The agent sees its own view's ids in the `_context_view` listing and edges
it itself; no decision model is called.  The harness enforces only wire
legality (a tool exchange stays whole) and the hard window bound (`fit_at` of
the prompt window, deterministic, before every model call).
"""

from __future__ import annotations

from slife.libs.live_context.kinds.model_managed.policy import (
    MODEL_MANAGED,
    ModelManagedPolicy,
)
from slife.libs.live_context.kinds.model_managed.settings import (
    ModelManagedSettings,
)

__all__ = [
    "MODEL_MANAGED",
    "ModelManagedPolicy",
    "ModelManagedSettings",
]
