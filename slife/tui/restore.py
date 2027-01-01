"""Putting a previous conversation back on the screen.

Nothing here reads a store or decides a context.  A conversation that has just
been built is restored to its context inside the resident loop — that is the
agent server's half and it has already happened by the time a window asks — so
what is missing when a terminal starts is only the *sight* of it.  This module
walks the kept message rows that context was built from and drives the
transcript with them.

**It drives it with the live calls.**  `add_user`, `begin_assistant`,
`append_thinking`, `append_text`, `add_tool_start` and `add_tool_end` are what
a run calls as it happens, and calling them in the same order makes a restored
conversation and a live one the same thing rather than two renderings.

**Harness pairs draw as the conversation surface.**  A `_check_new_input`
tool result is the user's message (a bubble, channel preserved); a
`_check_new_answer` result is the assistant's answer (or the harness's
`[RUN-FAILED]`/`[RUN-INTERRUPTED]` note).  Ordinary tool calls draw as panels
whose results are looked up by `tool_call_id` across rows.

**Plain rows draw as themselves** (`basic` `input` policy): a `user` row is the
user's message and a plain `assistant` row is the answer — or the harness note
when it carries `[RUN-FAILED]` / `[RUN-INTERRUPTED]`.  Both strategies recover
to the same transcript because the drawing is by role, not by the pair.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from slife.libs.agent import attachments
from slife.libs.agent.context import run_failed_error, run_interrupted_reason
from slife.libs.agent.events import preview
from slife.libs.agent.messages import ToolCall
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    FUNC_TOOL_UNLOAD,
    HARNESS_CALL_PREFIX,
    is_harness_call,
)
from slife.libs.harness import notes
from slife.libs.harness.i18n import t
from slife.tui.widgets import ChatView

logger = logging.getLogger(__name__)


def restore(chat: ChatView, rows: list[dict[str, Any]]) -> None:
    """Draw *rows* — the exit-time context's message rows, oldest first."""
    if not rows:
        return
    drawn = _draw_rows(chat, rows)
    chat._autoscroll = True
    chat.add_note(notes.restored(drawn))
    chat.jump_to_tail()


async def redraw(
    chat: ChatView, rows: list[dict[str, Any]], hidden: Collection[str] = ()
) -> None:
    """Replace the history above the live run with *rows*, keeping the run."""
    state = await chat.begin_history_redraw()
    was_autoscroll = chat._autoscroll
    chat._autoscroll = False
    try:
        with chat.app.batch_update():
            _draw_rows(chat, rows)
    finally:
        chat._autoscroll = was_autoscroll
        chat.end_history_redraw(state)
        chat.set_hidden(hidden)
        if was_autoscroll:
            chat.follow_tail()


def _draw_rows(chat: ChatView, rows: list[dict[str, Any]]) -> int:
    """Draw the message rows into *chat*; answer how many rows were actually drawn."""
    drawn = 0
    was_autoscroll = chat._autoscroll
    chat._autoscroll = False
    try:
        with chat.app.batch_update():
            results = _results(rows)
            drawn_results: set[str] = set()
            for row in rows:
                try:
                    if not isinstance(row, Mapping) or row.get("unreadable"):
                        chat.add_error(t("message_unreadable"))
                        logger.warning(
                            "a stored message's body is unreadable: message %r",
                            row.get("message_id") if isinstance(row, Mapping) else row,
                        )
                        continue
                    drawn += _draw_row(chat, row, results, drawn_results)
                except Exception:  # noqa: BLE001 - a stored row is not ours to trust
                    chat.add_error(t("message_unreadable"))
                    logger.warning(
                        "a stored message could not be drawn: %r", row, exc_info=True
                    )
            # A tool result whose assistant call is not in the kept rows still
            # gets its line rather than disappearing.
            for call_id, result in results.items():
                if call_id in drawn_results:
                    continue
                _draw_orphan(chat, result)
                drawn += 1
    finally:
        chat._autoscroll = was_autoscroll
    return drawn


def _results(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, tuple[str, str, str, int]]:
    """Tool results by call id: `(text, channel, created_at, message_id)`."""
    found: dict[str, tuple[str, str, str, int]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("unreadable"):
            continue
        message = row.get("message")
        if not isinstance(message, Mapping) or message.get("role") != "tool":
            continue
        call_id = message.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        found[call_id] = (
            _text(message.get("content")),
            str(message.get("channel") or row.get("channel") or ""),
            str(row.get("created_at") or ""),
            int(row.get("message_id") or 0),
        )
    return found


def _draw_row(
    chat: ChatView,
    row: Mapping[str, Any],
    results: Mapping[str, tuple[str, str, str, int]],
    drawn_results: set[str],
) -> int:
    message = row.get("message")
    if not isinstance(message, Mapping):
        return 0
    role = message.get("role")
    mid = str(row.get("message_id") or "")
    if role == "user":
        text = _text(message.get("content"))
        if not text:
            return 0
        chat.add_user(
            text,
            moment=str(row.get("created_at") or ""),
            channel=str(row.get("channel") or ""),
            mids=(mid,),
        )
        return 1
    if role == "assistant":
        _draw_assistant(chat, message, mid, results, drawn_results)
        return 1
    # A tool row is drawn through its assistant call; an orphan is drawn in
    # `_draw_rows` after the walk.
    return 0


def _draw_assistant(
    chat: ChatView,
    message: Mapping[str, Any],
    mid: str,
    results: Mapping[str, tuple[str, str, str, int]],
    drawn_results: set[str],
) -> None:
    calls = [ToolCall.from_wire(raw) for raw in message.get("tool_calls") or []]
    answer = _text(message.get("content"))
    thinking = _text(message.get("thinking"))
    # **A plain assistant row can be the harness's own note** (`basic` `input`
    # policy: a failed or interrupted run closes with an assistant message
    # carrying `[RUN-FAILED:…]` / `[RUN-INTERRUPTED:…]`).  It is drawn as the
    # note it is, the same line the pair form draws from its tool result.
    if not calls and answer:
        failed = run_failed_error(answer)
        if failed is not None:
            chat.add_note(notes.run_failed(failed), ends_run=True, mids=(mid,))
            return
        interrupted = run_interrupted_reason(answer)
        if interrupted is not None:
            chat.add_note(
                notes.run_interrupted(interrupted), ends_run=True, mids=(mid,)
            )
            return
    # A successful `_check_new_answer` result is the run's final reply: it
    # belongs in the same block as the call row's reasoning, as it does live.
    answer_call = ""
    answer_text = ""
    answer_mids: tuple[str, ...] = (mid,)
    for call in calls:
        if not is_harness_call(call.id):
            continue
        if _harness_name(call.id) != CHECK_NEW_ANSWER.removeprefix("_"):
            continue
        result = results.get(call.id)
        if result is None:
            continue
        text = result[0]
        if (
            text
            and run_failed_error(text) is None
            and run_interrupted_reason(text) is None
        ):
            answer_call = call.id
            answer_text = text
            result_mid = str(result[3]) if result[3] else ""
            answer_mids = (mid, result_mid) if result_mid else (mid,)
        break
    if thinking or answer or answer_text:
        chat.begin_assistant()
        if thinking:
            chat.append_thinking(thinking)
        if answer:
            chat.append_text(answer)
        if answer_text:
            chat.append_text(answer_text)
        if chat._streaming is not None:
            chat._tag(chat._streaming, answer_mids if answer_text else (mid,))
    for call in calls:
        result = results.get(call.id)
        if result is not None:
            drawn_results.add(call.id)
        text, channel, moment, result_id = result or ("", "", "", 0)
        result_mid = str(result_id) if result_id else ""
        mids = (mid, result_mid) if result_mid else (mid,)
        if is_harness_call(call.id):
            name = _harness_name(call.id)
            if name == CHECK_NEW_INPUT.removeprefix("_"):
                if text:
                    chat.add_user(
                        text,
                        moment=moment or None,
                        channel=channel,
                        mids=mids,
                    )
            elif name == CHECK_NEW_ANSWER.removeprefix("_"):
                if call.id == answer_call:
                    continue
                _draw_answer_result(chat, text, mids)
            elif text:
                chat.add_note(
                    notes.unloaded(text) if call.name == FUNC_TOOL_UNLOAD else text,
                    mids=mids,
                )
        else:
            _draw_tool(chat, call, text, mids)


def _draw_answer_result(chat: ChatView, text: str, mids: Sequence[str] = ()) -> None:
    failed = run_failed_error(text)
    if failed is not None:
        chat.add_note(notes.run_failed(failed), ends_run=True, mids=mids)
        return
    interrupted = run_interrupted_reason(text)
    if interrupted is not None:
        chat.add_note(notes.run_interrupted(interrupted), ends_run=True, mids=mids)


def _draw_orphan(chat: ChatView, result: tuple[str, str, str, int]) -> None:
    text, channel, _moment, message_id = result
    if not text:
        return
    mids = (str(message_id),) if message_id else ()
    if text.startswith("["):
        failed = run_failed_error(text)
        if failed is not None:
            chat.add_note(notes.run_failed(failed), ends_run=True, mids=mids)
            return
        interrupted = run_interrupted_reason(text)
        if interrupted is not None:
            chat.add_note(notes.run_interrupted(interrupted), ends_run=True, mids=mids)
            return
    chat.add_note(text, channel=channel, mids=mids)


def _draw_tool(
    chat: ChatView, call: ToolCall, result: str, mids: Sequence[str] = ()
) -> None:
    """A tool panel, opened and completed — the two halves of a live call."""
    chat.add_tool_start(call.id, call.name, call.arguments, mids=mids)
    chat.add_tool_end(
        call.id,
        True,
        preview(result),
        len(result),
        0,
        mids=mids,
    )


def _harness_name(call_id: str) -> str:
    rest = call_id[len(HARNESS_CALL_PREFIX) :]
    name, separator, _ = rest.rpartition("_")
    return name if separator else rest


def _text(content: Any) -> str:
    """A message's text, from either spelling of it."""
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and not str(part.get("text") or "").startswith(attachments.IMAGE_PREFIX)
        )
    return str(content) if content else ""
