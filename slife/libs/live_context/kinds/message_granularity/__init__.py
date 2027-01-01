"""The `message_granularity` live-context kind: the context is a message keep-list.

The kind's package owns:

* `policy.py` — `MessageGranularityPolicy`, the pure arithmetic and the
  parameterless harness tools;
* `settings.py` — the kind's definition fields (`ceiling`, the recall floors
  and page limit, `decision_output`, `exclude_channels`, `exclude_types`);
* `document.py` — the in-memory message document: one row per message (`id`,
  `role`, `kind`, `tokens`, full `text`), a per-page header (fixed head,
  budget/usage, in-hand counts) and paging by message under the decision input
  budget (numbered parts for one over-budget message);
* `selection.py` — the keep-list schemas and parse, the legality closure (a
  tool exchange whole, fixed rows always kept), the rebuild's budget trim
  (whole atoms earliest-first, never a refusal) and the reports;
* `runtime.py` — `MGState` and `MessageGranularityRuntime`: the live-state
  codec (`kept` message ids, transient `hidden`), the agent-side run helpers
  and tool bodies, and the store-side `restore`/`rebuild`/`trim` pipeline with
  its trace;
* `tools.py` and `templates/` — the names, descriptions, internal forced
  decision calls and the one-shot contract templates.

**The agent never sees a message id.**  `_context_select` and `_context_trim`
are parameterless; calling one asks the decision model inside the tool body
over the document, and the harness enforces sequence legality (the rebuild
also enforces the token budget; the transient trim enforces none).
"""

from __future__ import annotations

from slife.libs.live_context.kinds.message_granularity.policy import (
    MESSAGE_GRANULARITY,
    MessageGranularityPolicy,
)
from slife.libs.live_context.kinds.message_granularity.settings import (
    MessageGranularitySettings,
)

__all__ = [
    "MESSAGE_GRANULARITY",
    "MessageGranularityPolicy",
    "MessageGranularitySettings",
]
