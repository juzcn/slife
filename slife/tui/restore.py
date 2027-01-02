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
tool result is the user's message (a bubble, channel preserved), except the
harness's own "nothing waiting" answer, which is a poll and not a message; a
`_check_new_answer` result is the assistant's answer (or the harness's
`[RUN-FAILED]`/`[RUN-INTERRUPTED]` note).  Ordinary tool calls draw as panels
whose results are paired by `tool_call_id` in row order.

**Plain rows draw as themselves** (`basic` `input` policy): a `user` row is the
user's message and a plain `assistant` row is the answer — or the harness note
when it carries `[RUN-FAILED]` / `[RUN-INTERRUPTED]`.  Both strategies recover
to the same transcript because the drawing is by role, not by the pair.

**Tool results are paired in row order.**  A call id is unique only within a
run, so a global `call_id -> result` map lets a later run's reused id steal an
earlier run's result.  Each result is matched to the nearest preceding
assistant call that still wants one; a result with no such call is an orphan.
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
    harness_call_name,
    is_harness_call,
)
from slife.libs.harness import notes
from slife.libs.harness.i18n import t
from slife.libs.plugin.vocabulary import NOTHING_WAITING
from slife.tui.widgets import ChatView

logger = logging.getLogger(__name__)

#: `(text, channel, created_at, message_id)` of one tool result row.
_Result = tuple[str, str, str, int]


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
            assigned, orphans = _pair_results(rows)
            for index, row in enumerate(rows):
                row_results = assigned.pop(index, {})
                try:
                    if not isinstance(row, Mapping) or row.get("unreadable"):
                        chat.add_error(t("message_unreadable"))
                        logger.warning(
                            "a stored message's body is unreadable: message %r",
                            row.get("message_id") if isinstance(row, Mapping) else row,
                        )
                        orphans.extend(row_results.values())
                        continue
                    drawn += _draw_row(chat, row, row_results)
                except Exception:  # noqa: BLE001 - a stored row is not ours to trust
                    orphans.extend(row_results.values())
                    chat.add_error(t("message_unreadable"))
                    logger.warning(
                        "a stored message could not be drawn: %r", row, exc_info=True
                    )
            # A tool result whose assistant call is not in the kept rows still
            # gets its line rather than disappearing.
            for result in orphans:
                if _draw_orphan(chat, result):
                    drawn += 1
    finally:
        chat._autoscroll = was_autoscroll
    return drawn


def _pair_results(
    rows: Sequence[Any],
) -> tuple[dict[int, dict[int, _Result]], list[_Result]]:
    """Pair each tool result with the assistant call it answers, by row order.

    Walking the rows once: an assistant row registers its calls as pending in
    order; a tool row claims the most recent pending call with its id (the
    nearest preceding one, which is the one in its own run when a later run
    reuses the id).  Results with no pending call are returned as orphans.
    Nothing in this pass trusts a stored row's types.
    """
    pending: dict[str, list[tuple[int, int]]] = {}
    assigned: dict[int, dict[int, _Result]] = {}
    orphans: list[_Result] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping) or row.get("unreadable"):
            continue
        message = row.get("message")
        if not isinstance(message, Mapping):
            continue
        role = message.get("role")
        if role == "assistant":
            raw_calls = message.get("tool_calls")
            if not isinstance(raw_calls, list):
                continue
            for position, raw in enumerate(raw_calls):
                try:
                    call = ToolCall.from_wire(raw)
                except Exception:  # noqa: BLE001 - the draw pass reports the row
                    continue
                if call.id:
                    pending.setdefault(call.id, []).append((index, position))
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            result = _result(row, message)
            waiting = pending.get(call_id)
            if waiting:
                assistant_index, position = waiting.pop()
                assigned.setdefault(assistant_index, {})[position] = result
            else:
                orphans.append(result)
    return assigned, orphans


def _result(row: Mapping[str, Any], message: Mapping[str, Any]) -> _Result:
    """One tool result row, read safely — a bad `message_id` is no id."""
    raw_id = row.get("message_id")
    message_id = (
        raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else 0
    )
    return (
        _text(message.get("content")),
        str(message.get("channel") or row.get("channel") or ""),
        str(row.get("created_at") or ""),
        message_id,
    )


def _draw_row(
    chat: ChatView,
    row: Mapping[str, Any],
    results: Mapping[int, _Result],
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
        return 1 if _draw_assistant(chat, message, mid, results) else 0
    # A tool row is drawn through its assistant call; an orphan is drawn in
    # `_draw_rows` after the walk.
    return 0


def _draw_assistant(
    chat: ChatView,
    message: Mapping[str, Any],
    mid: str,
    results: Mapping[int, _Result],
) -> bool:
    calls = [ToolCall.from_wire(raw) for raw in message.get("tool_calls") or []]
    answer = _text(message.get("content"))
    thinking = _text(message.get("thinking"))
    # **A plain assistant row can be the harness's own note** (`basic` `input`
    # policy: a failed or interrupted run closes with an assistant message
    # carrying `[RUN-FAILED:…]` / `[RUN-INTERRUPTED:…]`).  It is drawn as the
    # note it is, the same line the pair form draws from its tool result.
    if not calls and answer and _draw_outcome(chat, answer, (mid,)):
        return True
    # A successful `_check_new_answer` result is the run's final reply: it
    # belongs in the same block as the call row's reasoning, as it does live.
    answer_position = -1
    answer_text = ""
    answer_mids: tuple[str, ...] = (mid,)
    for position, call in enumerate(calls):
        if not is_harness_call(call.id):
            continue
        if harness_call_name(call.id) != CHECK_NEW_ANSWER.removeprefix("_"):
            continue
        result = results.get(position)
        if result is None:
            continue
        text = result[0]
        if (
            text
            and run_failed_error(text) is None
            and run_interrupted_reason(text) is None
        ):
            answer_position = position
            answer_text = text
            result_mid = str(result[3]) if result[3] else ""
            answer_mids = (mid, result_mid) if result_mid else (mid,)
        break
    drew = bool(thinking or answer or answer_text)
    if drew:
        chat.begin_assistant()
        if thinking:
            chat.append_thinking(thinking)
        if answer:
            chat.append_text(answer)
        if answer_text:
            chat.append_text(answer_text)
        if chat._streaming is not None:
            chat._tag(chat._streaming, answer_mids if answer_text else (mid,))
    for position, call in enumerate(calls):
        result = results.get(position)
        text, channel, moment, result_id = result or ("", "", "", 0)
        result_mid = str(result_id) if result_id else ""
        mids = (mid, result_mid) if result_mid else (mid,)
        if is_harness_call(call.id):
            name = harness_call_name(call.id)
            if name == CHECK_NEW_INPUT.removeprefix("_"):
                # `NOTHING_WAITING` is a poll that took nothing, not a message
                # somebody sent (`slife.libs.plugin.vocabulary`).
                if text and text != NOTHING_WAITING:
                    chat.add_user(
                        text,
                        moment=moment or None,
                        channel=channel,
                        mids=mids,
                    )
                    drew = True
            elif name == CHECK_NEW_ANSWER.removeprefix("_"):
                if position == answer_position:
                    continue
                if _draw_answer_result(chat, text, mids):
                    drew = True
            elif text:
                chat.add_note(
                    notes.unloaded(text) if call.name == FUNC_TOOL_UNLOAD else text,
                    mids=mids,
                )
                drew = True
        else:
            _draw_tool(chat, call, text, mids)
            drew = True
    return drew


def _draw_outcome(chat: ChatView, text: str, mids: Sequence[str] = ()) -> bool:
    """Draw a run's failed/interrupted note, if *text* is one."""
    failed = run_failed_error(text)
    if failed is not None:
        chat.add_note(notes.run_failed(failed), ends_run=True, mids=mids)
        return True
    interrupted = run_interrupted_reason(text)
    if interrupted is not None:
        chat.add_note(notes.run_interrupted(interrupted), ends_run=True, mids=mids)
        return True
    return False


def _draw_answer_result(chat: ChatView, text: str, mids: Sequence[str] = ()) -> bool:
    return _draw_outcome(chat, text, mids)


def _draw_orphan(chat: ChatView, result: _Result) -> bool:
    text, channel, _moment, message_id = result
    if not text or text == NOTHING_WAITING:
        return False
    mids = (str(message_id),) if message_id else ()
    if _draw_outcome(chat, text, mids):
        return True
    chat.add_note(text, channel=channel, mids=mids)
    return True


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
