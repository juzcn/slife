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
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    harness_call_name,
    is_harness_call,
)
from slife.libs.input.kinds.basic.settings import BasicSettings


def _wrapper_call(message: Message) -> ToolCall | None:
    """The input/answer harness call an assistant message wraps, if it is one.

    **A harness call, not merely a tool named like one**: a model's own call to
    `_check_new_input` or `_check_new_answer` keeps its provider call id and is
    an ordinary tool exchange (`message_kind` in the store and the TUI restore
    apply the same rule).
    """
    if message.role != "assistant":
        return None
    if len(message.tool_calls) != 1:
        return None
    call = message.tool_calls[0]
    if not is_harness_call(call.id):
        return None
    return call if call.name in (CHECK_NEW_INPUT, CHECK_NEW_ANSWER) else None


def _unwrapped(call_message: Message, result: Message) -> Message:
    """The plain message one harness pair stands for."""
    call = call_message.tool_calls[0]
    at = result.at or call_message.at
    mid = result.mid or call_message.mid
    if call.name == CHECK_NEW_INPUT:
        return Message(
            role="user",
            content=result.content,
            channel=result.channel,
            at=at,
            mid=mid,
        )
    return Message(
        role="assistant",
        content=result.content,
        thinking=call_message.thinking,
        reasoning=call_message.reasoning,
        at=at,
        mid=mid,
    )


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

    def opening_user_message(self, *, task: bool = False) -> str | None:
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
        if attach:
            text_parts = [{"type": "text", "text": body}] if body else []
            content: Any = [*text_parts, *attach]
        else:
            content = body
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

    def restored_messages(self, messages: Sequence[Message]) -> list[Message]:
        """**Unwrap the `as_tool_pairs` harness pairs into plain messages.**

        A `messages.db` written under `as_tool_pairs` stores every input and
        answer as an assistant tool call plus its tool result; under `basic`
        those two tools are not served and their pairs would name undeclared
        tools.  Each pair is folded into the message this strategy would have
        written — a `user` message for `_check_new_input` (the result's words,
        channel and time), an `assistant` message for `_check_new_answer` (the
        result's words with the call's reasoning).  A lone result row (when
        only its half survived in the kept list) and a wrapper with prose are
        handled too; ordinary tool exchanges and rows already in this
        strategy's shape pass through unchanged.
        """
        out: list[Message] = []
        items = list(messages)
        index = 0
        while index < len(items):
            message = items[index]
            call = _wrapper_call(message)
            if call is not None:
                result = items[index + 1] if index + 1 < len(items) else None
                if (
                    result is not None
                    and result.role == "tool"
                    and result.tool_call_id == call.id
                ):
                    if message.content:
                        out.append(
                            Message(
                                role="assistant",
                                content=message.content,
                                thinking=message.thinking,
                                reasoning=message.reasoning,
                                at=message.at,
                                mid=message.mid,
                            )
                        )
                    out.append(_unwrapped(message, result))
                    index += 2
                    continue
                # Its result row is gone: keep whatever prose or reasoning the
                # wrapper carried; an empty wrapper has nothing to keep.
                if message.content or message.thinking:
                    out.append(
                        Message(
                            role="assistant",
                            content=message.content or message.thinking or None,
                            thinking=message.thinking,
                            reasoning=message.reasoning,
                            at=message.at,
                            mid=message.mid,
                        )
                    )
                index += 1
                continue
            if message.role == "tool":
                name = harness_call_name(message.tool_call_id or "")
                if name == CHECK_NEW_INPUT.removeprefix("_"):
                    out.append(
                        Message(
                            role="user",
                            content=message.content,
                            channel=message.channel,
                            at=message.at,
                            mid=message.mid,
                        )
                    )
                    index += 1
                    continue
                if name == CHECK_NEW_ANSWER.removeprefix("_"):
                    out.append(
                        Message(
                            role="assistant",
                            content=message.content,
                            at=message.at,
                            mid=message.mid,
                        )
                    )
                    index += 1
                    continue
            out.append(message)
            index += 1
        return out


#: The shipped `basic` definition, for a built-in base.
BASIC = BasicPolicy()
