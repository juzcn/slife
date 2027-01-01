"""The `as_tool_pairs` input kind: inputs and answers are harness tool pairs.

The current strategy.  The conversation opens with the fixed `user.j2` user
message — the only `user` message it has — and everything that enters after it
is a harness tool pair: a delivered input is the result of `_check_new_input`,
a run's final answer (or a failed run's note) is the result of
`_check_new_answer`.  Both tools are declared to the model, kept in `autoload`
and let through the catalogue's gate because a pair names a tool the request
must carry.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from slife.libs.agent.context import with_lead
from slife.libs.agent.loop import harness_call
from slife.libs.agent.messages import Message, ToolCall
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    HARNESS_CALL_PREFIX,
    is_harness_call,
)
from slife.libs.input.kinds.as_tool_pairs.settings import AsToolPairsSettings


def _harness_name(call_id: str) -> str:
    """The tool a harness call id was minted for, or `""`."""
    if not is_harness_call(call_id):
        return ""
    rest = call_id[len(HARNESS_CALL_PREFIX) :]
    name, separator, _hex = rest.rpartition("_")
    return name if separator else rest


@dataclass(frozen=True)
class AsToolPairsPolicy:
    """The as-tool-pairs input kind: `user.j2` head, harness pairs for the rest."""

    name: str = "as_tool_pairs"
    settings: AsToolPairsSettings = field(default_factory=AsToolPairsSettings)

    @property
    def kind(self) -> str:
        return "as_tool_pairs"

    def required_tools(self) -> tuple[str, ...]:
        return (CHECK_NEW_INPUT, CHECK_NEW_ANSWER)

    def model_visible_tools(self) -> tuple[str, ...]:
        return self.required_tools()

    def opening_user_message(self) -> str | None:
        from slife.libs.agent.prompt import render_user_prompt

        return render_user_prompt()

    def input_tool(self) -> str | None:
        return CHECK_NEW_INPUT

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
        call = call if call is not None else harness_call(CHECK_NEW_INPUT)
        written = with_lead(text, lead) if lead else text
        built = [
            Message(role="assistant", content=None, tool_calls=[call], at=at),
            Message(
                role="tool",
                content=written,
                tool_call_id=call.id,
                channel=channel,
                at=at,
            ),
        ]
        if attach:
            built.append(Message(role="user", content=list(attach), at=at))
        return built

    def answer_messages(
        self,
        *,
        text: str,
        thinking: str,
        reasoning: Mapping[str, Any] | None,
        at: str,
    ) -> list[Message]:
        call = harness_call(CHECK_NEW_ANSWER)
        return [
            Message(
                role="assistant",
                content=None,
                thinking=thinking,
                reasoning=dict(reasoning) if reasoning is not None else None,
                tool_calls=[call],
                at=at,
            ),
            Message(role="tool", content=text, tool_call_id=call.id, at=at),
        ]

    def note_messages(self, note: str, *, at: str) -> list[Message]:
        call = harness_call(CHECK_NEW_ANSWER)
        return [
            Message(role="assistant", content=None, tool_calls=[call], at=at),
            Message(role="tool", content=note, tool_call_id=call.id, at=at),
        ]

    def is_input_message(self, message: Message) -> bool:
        return message.role == "tool" and _harness_name(
            message.tool_call_id or ""
        ) == CHECK_NEW_INPUT.removeprefix("_")

    def history_rows(self, user: str, assistant: str, tag: str) -> list[dict[str, Any]]:
        return [
            *_harness_pair(CHECK_NEW_INPUT, user, f"{tag}i"),
            *_harness_pair(CHECK_NEW_ANSWER, assistant, f"{tag}a"),
        ]


def _harness_pair(name: str, result: str, call_id: str) -> list[dict[str, Any]]:
    """One harness pair as wire messages: an assistant call and its tool result."""
    ident = f"{HARNESS_CALL_PREFIX}{name.removeprefix('_')}_{call_id}"
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": ident,
                    "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "content": result,
            "tool_call_id": ident,
        },
    ]


#: The shipped `as_tool_pairs` definition, for a built-in base.
AS_TOOL_PAIRS = AsToolPairsPolicy()
