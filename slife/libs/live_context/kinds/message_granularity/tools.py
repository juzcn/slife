"""The message_granularity kind's tool vocabulary: names, descriptions, decision tools.

**The agent's harness tools are parameterless.**  The agent never sees or names
a message id: `_context_select` (the durable selection of the live context) and
`_context_trim` (the transient trim of the running run's view) take no
arguments, and calling one asks the decision model inside the tool body over an
in-memory message document.

**The decision model answers structured data, not tool calls.**  Each one-shot
decision call asks the model for one JSON object in its reply text; the
pipeline parses that object and applies the decision inside the harness tool
body.  No decision tool is advertised to the model or the agent.
"""

from __future__ import annotations

from typing import Any

#: The durable selection: parameterless, agent-callable, automatic at the first
#: boundary of a run.
CONTEXT_SELECT = "_context_select"

#: The transient trim: parameterless, agent-callable, automatic when the
#: running run's view crosses `compact_at`.
CONTEXT_TRIM = "_context_trim"

#: The model-facing description of `_context_select`.
CONTEXT_SELECT_TEXT = (
    "Rebuild the live context: a decision model keeps the messages relevant and "
    "useful to continue the conversation and recalls earlier messages when "
    "needed; the harness enforces legality and the message budget. The answer "
    "reports kept, recalled, screen kept and final counts with estimated "
    "`message tokens`. Takes no arguments."
)

#: The model-facing description of `_context_trim`.
CONTEXT_TRIM_TEXT = (
    "Trim this run's view to the messages its later calls still need: a "
    "decision model reads the visible messages and keeps what the run needs; "
    "dropped messages leave this run's view only — the message log and the next "
    "run keep them. The answer reports how many left and the view's estimated "
    "`message tokens`. Takes no arguments. `_context_select` edits the durable "
    "context instead."
)

#: The schema of a tool that takes no arguments.
EMPTY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
