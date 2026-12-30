"""The `model_managed` live-context kind: the model owns its own view.

The state is a keep-list of saved message ids (`kept`) — the same payload
`message_granularity` writes, so a `messages.db` stays readable across a policy
change on restart.  The running run's messages are the carried tail, addressed
`cur.{index}` from the run's opening and hideable through the view tool.  No
decision model, no recall, no screen, no fixed rows: the agent edits its view
with `_context_view`, looks the log up with `message_list` / `message_read` /
`message_search`, and the harness keeps only wire legality and the hard window
bound (`_context_fit`).

The policy is the pure value the definition names: its tool descriptors, the
message price and the live-id scheme.  The flow is `runtime.py` and the row and
atom arithmetic is `view.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens
from slife.libs.live_context.contract import HarnessTool
from slife.libs.live_context.kinds.model_managed import tools as mm_tools
from slife.libs.live_context.kinds.model_managed.settings import (
    ModelManagedSettings,
)
from slife.libs.live_context.kinds.model_managed.view import CURRENT_PREFIX


@dataclass(frozen=True)
class ModelManagedPolicy:
    """The model-managed kind: the agent sets the view; the harness bounds it."""

    name: str = "model_managed"
    settings: ModelManagedSettings = field(default_factory=ModelManagedSettings)

    @property
    def kind(self) -> str:
        return "model_managed"

    def tools(self) -> tuple[HarnessTool, ...]:
        return (
            HarnessTool(
                role="select",
                name=mm_tools.CONTEXT_VIEW,
                description=mm_tools.CONTEXT_VIEW_TEXT,
                schema=mm_tools.KEEP_SCHEMA,
            ),
            HarnessTool(
                role="trim",
                name=mm_tools.CONTEXT_FIT,
                description=mm_tools.CONTEXT_FIT_TEXT,
                schema=mm_tools.EMPTY_SCHEMA,
            ),
        )

    def required_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools())

    def model_visible_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools() if tool.name.startswith("_"))

    def message_cost(self, message: Mapping[str, Any]) -> int:
        return estimate_message_tokens(message)

    def live_id(self, messages: Sequence[Message], index: int, opening: int) -> str:
        """The live id of the message at *index*: its saved id, `cur.N`, or `""`."""
        if index < len(messages) and messages[index].mid:
            return messages[index].mid
        if index < opening:
            return ""
        return f"{CURRENT_PREFIX}{index - opening}"


#: Production's shipped `model_managed` definition, for a built-in base.
MODEL_MANAGED = ModelManagedPolicy()
