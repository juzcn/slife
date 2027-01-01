"""The `basic` input kind: all channel inputs are `user`, answers are assistant.

**Completely unfolded.**  There is no fixed `user.j2` opening user message, no
`_check_new_input` / `_check_new_answer` harness tools, and no tool pair
carrying a message: every message from a channel is written as a `user` message
(with the run's `[RUN-PROMPT:{…}]` lead in front of the run's own input), and a
run's final answer — or the harness note closing a run that failed — is a plain
`assistant` message.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from slife.libs.agent.context import with_lead
from slife.libs.agent.messages import Message, ToolCall
from slife.libs.input.kinds.basic.settings import BasicSettings


@dataclass(frozen=True)
class BasicPolicy:
    """The basic input kind: inputs are user messages, answers are assistant."""

    name: str = "basic"
    settings: BasicSettings = field(default_factory=BasicSettings)

    @property
    def kind(self) -> str:
        return "basic"

    def required_tools(self) -> tuple[str, ...]:
        return ()

    def model_visible_tools(self) -> tuple[str, ...]:
        return ()

    def opening_user_message(self) -> str | None:
        return None

    def input_tool(self) -> str | None:
        return None

    def input_messages(
        self,
        *,
        text: str,
        channel: str,
        lead: str = "",
        attach: Sequence[dict[str, Any]] = (),
        at: str,
        call: ToolCall | None = None,
    ) -> list[Message]:
        body: Any = with_lead(text, lead) if lead else text
        content: Any = [{"type": "text", "text": body}, *attach] if attach else body
        return [Message(role="user", content=content, channel=channel, at=at)]

    def answer_messages(
        self,
        *,
        text: str,
        thinking: str,
        reasoning: Mapping[str, Any] | None,
        at: str,
    ) -> list[Message]:
        return [
            Message(
                role="assistant",
                content=text,
                thinking=thinking,
                reasoning=dict(reasoning) if reasoning is not None else None,
                at=at,
            )
        ]

    def note_messages(self, note: str, *, at: str) -> list[Message]:
        return [Message(role="assistant", content=note, at=at)]

    def is_input_message(self, message: Message) -> bool:
        return message.role == "user"

    def history_rows(self, user: str, assistant: str, tag: str) -> list[dict[str, Any]]:
        return [
            {"role": "user", "content": user},
            {"role": "assistant", "content": assistant},
        ]


#: The shipped `basic` definition, for a built-in base.
BASIC = BasicPolicy()
