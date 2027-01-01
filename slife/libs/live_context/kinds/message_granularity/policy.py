"""The `message_granularity` live-context kind: the context is a message keep-list.

The keep → recall → screen logic with the message as the unit.  Its policy
(`MessageGranularityPolicy`) is the pure value the selection carries: the
definition's name and settings, the parameterless harness tool descriptors, the
message price and the live-id scheme.  Its document, paging, closure and budget
trim are beside it in `document.py` and `selection.py`, and its flow — restore,
the run boundary, rebuild, trim — is `runtime.py`.

The message address scheme: a saved message is its row id as a string
(`"12"`), a message of the running run is `cur.{index}` from the run's opening
— and the agent never sees an id: the kind's harness tools are parameterless
and the decision model reads an in-memory message document.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from slife.libs.live_context.contract import HarnessTool, KeptMessagesPolicy
from slife.libs.live_context.kinds.message_granularity import tools as mg_tools
from slife.libs.live_context.kinds.message_granularity.settings import (
    MessageGranularitySettings,
)


@dataclass(frozen=True)
class MessageGranularityPolicy(KeptMessagesPolicy):
    """The message-granularity kind: messages are the unit a context selects."""

    name: str = "message_granularity"
    settings: MessageGranularitySettings = field(
        default_factory=MessageGranularitySettings
    )

    @property
    def kind(self) -> str:
        return "message_granularity"

    def tools(self) -> tuple[HarnessTool, ...]:
        return (
            HarnessTool(
                role="select",
                name=mg_tools.CONTEXT_SELECT,
                description=mg_tools.CONTEXT_SELECT_TEXT,
                schema=mg_tools.EMPTY_SCHEMA,
            ),
            HarnessTool(
                role="trim",
                name=mg_tools.CONTEXT_TRIM,
                description=mg_tools.CONTEXT_TRIM_TEXT,
                schema=mg_tools.EMPTY_SCHEMA,
            ),
        )


#: Production's shipped `message_granularity` definition, for a built-in base.
MESSAGE_GRANULARITY = MessageGranularityPolicy()
