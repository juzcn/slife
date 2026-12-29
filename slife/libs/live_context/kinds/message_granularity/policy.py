"""The `message_granularity` live-context kind: the context is a message keep-list.

The keep → recall → screen logic with the message as the unit.  Its policy
arithmetic is `MessageGranularityPolicy`; its document, paging, closure and
budget trim are beside it in `document.py` and `selection.py`, and its flow is
`runtime.py`.

The message address scheme: a saved message is its row id as a string
(`"12"`), a message of the running run is `cur.{index}` from the run's opening
— and the agent never sees an id: the kind's harness tools are parameterless
and the decision model reads an in-memory message document.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from slife.libs.agent.context import context_usage, normalise_mids
from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import (
    estimate_message_tokens,
    estimate_messages_tokens,
)
from slife.libs.live_context.contract import HarnessTool
from slife.libs.live_context.kinds.message_granularity import selection
from slife.libs.live_context.kinds.message_granularity import tools as mg_tools
from slife.libs.live_context.kinds.message_granularity.document import (
    CURRENT_PREFIX,
    exchange_members,
    rows_of_view,
    view_messages,
)
from slife.libs.live_context.kinds.message_granularity.settings import (
    MessageGranularitySettings,
)


@dataclass(frozen=True)
class MessageGranularityPolicy:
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

    def required_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools())

    def model_visible_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools() if tool.name.startswith("_"))

    def message_cost(self, message: Mapping[str, Any]) -> int:
        return estimate_message_tokens(message)

    def live_id(self, messages: Sequence[Message], index: int, opening: int) -> str:
        """The internal id of the message at *index* (never shown to the agent)."""
        if index < len(messages) and messages[index].mid:
            return messages[index].mid
        if index < opening:
            return ""
        return f"{CURRENT_PREFIX}{index - opening}"

    def compact_schema(self) -> dict[str, Any]:
        """The agent's trim tool takes no arguments; ids are never shown to the model."""
        return dict(mg_tools.EMPTY_SCHEMA)

    def compact_view(
        self,
        messages: Sequence[Message],
        hidden: Collection[str],
        opening: int = 0,
    ) -> list[Message]:
        return view_messages(messages, hidden, opening)

    def compact_selectable(
        self, view: Sequence[Message], opening: int = 0
    ) -> list[str]:
        return selection.selectable_ids(view, opening)

    def compact_due(
        self,
        messages: Sequence[Message],
        hidden: Collection[str],
        *,
        last_tokens: int,
        prompt_window: int,
        compact_at: float,
        held: bool,
        opening: int = 0,
    ) -> tuple[list[Message], list[str]] | None:
        if compact_at <= 0 or held:
            return None
        if last_tokens < prompt_window * compact_at:
            return None
        projected = self.compact_view(messages, hidden, opening)
        selectable = self.compact_selectable(projected, opening)
        return (projected, selectable) if selectable else None

    def compact_unknown(
        self,
        selectable: Collection[str],
        ids: Collection[str],
        hidden: Collection[str] = (),
    ) -> list[str]:
        offered = set(selectable) | set(hidden)
        return [mid for mid in ids if mid not in offered]

    def compact_apply(
        self,
        view: Sequence[Message],
        hidden: Collection[str],
        ids: Sequence[str],
        opening: int = 0,
    ) -> tuple[list[str], list[list[str]]]:
        """The ids a keep-list leaves out, keeping a half-named tool exchange whole."""
        chosen = set(normalise_mids(ids))
        rows = rows_of_view(view, opening)
        held: list[list[str]] = []
        for group in exchange_members(rows):
            present = [mid for mid in group if mid in {row.id for row in rows}]
            named = [mid for mid in present if mid in chosen]
            if named and len(named) != len(present):
                held.append(sorted(present))
        kept = {mid for group in held for mid in group}
        applied = [mid for mid in ids if mid not in kept and mid not in hidden]
        return applied, held

    def compact_usage(
        self,
        messages: Sequence[Message],
        hidden: Collection[str],
        prompt_window: int,
        opening: int = 0,
    ) -> str:
        shown = self.compact_view(messages, hidden, opening)
        return context_usage(
            estimate_messages_tokens([message.to_record() for message in shown]),
            prompt_window,
        )[0]


#: Production's shipped `message_granularity` definition, for a built-in base.
MESSAGE_GRANULARITY = MessageGranularityPolicy()
