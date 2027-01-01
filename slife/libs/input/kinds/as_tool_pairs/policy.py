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

from slife.libs.agent import attachments
from slife.libs.agent.context import with_lead
from slife.libs.agent.loop import harness_call
from slife.libs.agent.messages import Message, ToolCall
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    HARNESS_CALL_PREFIX,
    harness_call_name,
)
from slife.libs.input.kinds.as_tool_pairs.settings import AsToolPairsSettings


def _projected_call(name: str, mid: str) -> ToolCall:
    """The deterministic call a projected row of the other strategy wraps.

    Derived from the stored row id, so the same history projects to the same
    request on every model call — the provider's prompt cache sees an
    unchanged prefix.  The `r` marker keeps it clear of the time-based ids
    `harness_call` mints for live pairs.
    """
    return ToolCall(
        id=f"{HARNESS_CALL_PREFIX}{name.removeprefix('_')}_r{mid}",
        name=name,
    )


def _attachment_text(text: str) -> bool:
    """Whether one text part is an attachment address or a not-kept note."""
    stripped = text.lstrip()
    if stripped.startswith(attachments.IMAGE_PREFIX):
        return True
    return (
        stripped.startswith("[")
        and " not stored:" in stripped
        and stripped.endswith("]")
    )


def _attachment_only(message: Message) -> bool:
    """Whether a user message is only a media carrier (no words of its own).

    Under `as_tool_pairs` images ride a media `user` message after the input
    pair; such a row is this strategy's own shape and must not be folded into
    another input pair when history is projected.  Its parts are the live
    attachment blocks (`image_url`, `file`, `input_audio`) or, once stored or
    repaired, their `[Image:…]` address / `[image not stored: …]` notes.
    """
    content = message.content
    if message.role != "user" or not isinstance(content, list) or not content:
        return False
    for part in content:
        if not isinstance(part, dict):
            return False
        if part.get("type") == "text" and not _attachment_text(
            str(part.get("text") or "")
        ):
            return False
    return True


def _as_text(content: Any) -> str:
    """One message content as text (a string as it is, a part list joined)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                parts.append(part["text"])
            else:
                parts.append(f"[{part.get('type') or 'attachment'}]")
        return "\n".join(part for part in parts if part)
    return "" if content is None else str(content)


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

    def opening_user_message(self, *, task: bool = False) -> str | None:
        from slife.libs.agent.prompt import render_user_prompt

        return render_user_prompt(task=task)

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
        return message.role == "tool" and harness_call_name(
            message.tool_call_id or ""
        ) == CHECK_NEW_INPUT.removeprefix("_")

    def history_rows(self, user: str, assistant: str, tag: str) -> list[dict[str, Any]]:
        return [
            *_harness_pair(CHECK_NEW_INPUT, user, f"{tag}i"),
            *_harness_pair(CHECK_NEW_ANSWER, assistant, f"{tag}a"),
        ]

    def restored_messages(self, messages: Sequence[Message]) -> list[Message]:
        """**Fold `basic`'s plain saved messages into this strategy's pairs.**

        A `messages.db` written under `basic` stores each channel input as a
        `user` message and each answer as a plain assistant message.  Under
        `as_tool_pairs` the model reads history in this strategy's shape —
        `user.j2` stays the only `user` message — so a saved `user` message is
        projected as an input pair and a saved plain assistant message (prose,
        no tool calls) as an answer pair.  Ordinary tool exchanges and rows
        already in this strategy's shape pass through; the synthesized call ids
        are deterministic from the row id, so the projection is stable across
        model calls.
        """
        out: list[Message] = []
        for message in messages:
            if message.role == "user" and not _attachment_only(message):
                call = _projected_call(CHECK_NEW_INPUT, message.mid)
                out.append(
                    Message(
                        role="assistant",
                        content=None,
                        tool_calls=[call],
                        at=message.at,
                    )
                )
                out.append(
                    Message(
                        role="tool",
                        content=_as_text(message.content),
                        tool_call_id=call.id,
                        channel=message.channel,
                        at=message.at,
                    )
                )
                continue
            if (
                message.role == "assistant"
                and not message.tool_calls
                and message.content
            ):
                call = _projected_call(CHECK_NEW_ANSWER, message.mid)
                out.append(
                    Message(
                        role="assistant",
                        content=None,
                        thinking=message.thinking,
                        reasoning=message.reasoning,
                        tool_calls=[call],
                        at=message.at,
                    )
                )
                out.append(
                    Message(
                        role="tool",
                        content=_as_text(message.content),
                        tool_call_id=call.id,
                        at=message.at,
                    )
                )
                continue
            out.append(message)
        return out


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
