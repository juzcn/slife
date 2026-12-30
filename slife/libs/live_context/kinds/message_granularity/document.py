"""The in-memory message document a decision call decides over.

**Rows and pages — never a file and never the agent's own message array.**
One row per message carries its address (the saved row id as a string, or
`cur.N` for a message of the running run), its write time (`at`), its estimated
token count, the `channel` a message folded in as input came from, and **the
LLM message itself** (`message`: the stored body verbatim — `role`, `content`,
`tool_calls`, `tool_call_id`, `thinking` — the shape every model already
reads).  The header repeats the fixed head (the system prompt and the opening
user message as the same message objects), the budget/usage figure and an
in-hand size line.

**Paging packs messages under the decision input budget**: the prompt window
minus the instruction, the reserved output and the header.  A single message
over the page budget is split into parts carrying the same id (`part: "i/n"`),
cutting its content text, so the decision model reads every character within
one call's input limit.  Every page repeats the header; only the page holding
a running-run message asks the recall condition.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from slife.helpers.clock import shown
from slife.libs.agent.context import RUN_PROMPT_PREFIX
from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens, estimate_text_tokens
from slife.libs.harness.markers import strip as strip_marker

#: The prefix a message of the running run carries in its address.
CURRENT_PREFIX = "cur."

#: The message marker the document renders before its JSON lines.
MESSAGES_MARKER = "MESSAGES (one JSON object per line; use ids exactly as written):"


def current_address(index: int) -> str:
    """The address of the running run's message at *index*: `cur.{index}`."""
    return f"{CURRENT_PREFIX}{int(index)}"


def _content_text(content: Any) -> str:
    """One message content as text: a string as it is, a list part by part."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                if part["text"]:
                    texts.append(part["text"])
            else:
                texts.append(f"[{part.get('type') or 'attachment'}]")
        return " ".join(texts)
    return ""


def message_text(message: Mapping[str, Any]) -> str:
    """One message as plain text: prose, tool calls, and thinking when there is no prose.

    The readable flattening the reranker reads and a split message falls back
    to; the document itself renders the native message (`native_message`).  The
    run-prompt lead is not part of the message a person sent, so it is
    stripped here as it is before a row is stored.
    """
    text = strip_marker(_content_text(message.get("content")), RUN_PROMPT_PREFIX)
    parts: list[str] = [text] if text else []
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            function = function if isinstance(function, dict) else {}
            name = str(function.get("name") or "")
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = "" if arguments is None else str(arguments)
            parts.append(f"call {name}({arguments})")
    thinking = message.get("thinking")
    if isinstance(thinking, str) and thinking.strip() and not text:
        parts.append(thinking)
    return "\n".join(parts)


def _rendered_content(content: Any) -> Any:
    """The content as the document renders it: the run-prompt lead taken off.

    The lead is a harness annotation added to a live input and stripped before
    the message is stored; it is not part of the message and no reader of the
    document is meant to see it.
    """
    if isinstance(content, str):
        return strip_marker(content, RUN_PROMPT_PREFIX)
    if isinstance(content, list):
        parts: list[Any] = []
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                part = {**part, "text": strip_marker(part["text"], RUN_PROMPT_PREFIX)}
            parts.append(part)
        return parts
    return content


def native_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """The message as the document renders it: the stored LLM message, verbatim.

    The body is the message a backend receives — `role`, `content`,
    `tool_calls`, `tool_call_id`, `thinking` — with the harness's envelope keys
    (leading `_`) left out and the run-prompt lead taken off a live content.
    Nothing is flattened or renamed: a saved row's `message` is copied straight
    from `messages.db`'s `message` column.
    """
    return {
        key: _rendered_content(value) if key == "content" else value
        for key, value in message.items()
        if not key.startswith("_")
    }


@dataclass(frozen=True)
class Row:
    """One message as a decision document row.

    `id` is the saved message id as a string, or `cur.N` for a message of the
    running run.  `message` is the native LLM message the row renders
    (`native_message`); `at` is when it was written, `tokens` its estimated
    cost and `channel` where a message folded in as input came from.  `fixed`
    marks a row the harness keeps whatever the decision names (the run's
    opening and the frontier).
    """

    id: str
    tokens: int
    message: Mapping[str, Any]
    fixed: bool = False
    #: When the message was written (ISO time with offset); empty when unknown.
    at: str = ""
    #: Where a folded-in input came from (`tui`, `wechat`, …); empty otherwise.
    channel: str = ""
    #: Set on a page-split fragment of one long message: `"i/n"`.
    part: str = ""

    @property
    def role(self) -> str:
        """The message's role — `message["role"]` — as a shortcut for readers."""
        return str(self.message.get("role") or "")


def row_at(message: Mapping[str, Any], fallback: str = "") -> str:
    """When a message was written: the live `_at` it was carried with, or *fallback*.

    A live message's write time rides the hop as the derived `_at`; a saved
    row's time is its `created_at` column, which the caller reads and passes
    here.
    """
    return str(message.get("_at") or "") or fallback


def row_of(
    mid: str,
    message: Mapping[str, Any],
    *,
    channel: str = "",
    fixed: bool = False,
    at: str = "",
) -> Row:
    """One row from an address and a message.

    `channel` is where a folded-in input came from: the row's `channel` column
    for a saved message (which the caller reads and passes), else the
    `_channel` its envelope carries.
    """
    return Row(
        id=mid,
        tokens=estimate_message_tokens(message),
        message=native_message(message),
        fixed=fixed,
        at=at or row_at(message),
        channel=channel or str(message.get("_channel") or ""),
    )


def _live_rows(
    messages: Sequence[Message], opening: int, *, with_fixed: bool
) -> list[Row]:
    """Rows for a live message list, the fixed head skipped.

    A saved message carries its id (`mid`); a message from *opening* on is the
    running run's and is addressed `cur.N`.  A head message (before *opening*,
    no id) is not a row.
    """
    rows: list[Row] = []
    for index, message in enumerate(messages):
        if message.role == "system":
            continue
        mid = message.mid
        if not mid:
            if index < opening:
                continue
            mid = current_address(index - opening)
        rows.append(
            row_of(mid, message.to_record(), channel=message.channel, at=message.at)
        )
    if with_fixed and rows:
        first = next((row.id for row in rows if row.id.startswith(CURRENT_PREFIX)), "")
        mark = {first, rows[-1].id} if first else {rows[-1].id}
        rows = [replace(row, fixed=True) if row.id in mark else row for row in rows]
    return rows


def view_messages(
    messages: Sequence[Message], hidden: Collection[str], opening: int = 0
) -> list[Message]:
    """The messages the model is sent: the live list minus the hidden ids.

    **No annotation.**  A saved message's id is its `mid`; a running-run
    message's id is `cur.{index - opening}`.  Hiding one message does not
    renumber the ones around it.
    """
    hidden_ids = set(hidden)
    out: list[Message] = []
    for index, message in enumerate(messages):
        mid = message.mid or (
            current_address(index - opening) if index >= opening else ""
        )
        if mid and mid in hidden_ids:
            continue
        out.append(message)
    return out


def rows_of_view(messages: Sequence[Message], opening: int = 0) -> list[Row]:
    """Rows for a live view, with the running run's opening and frontier fixed."""
    return _live_rows(messages, opening, with_fixed=True)


def visible_rows(
    messages: Sequence[Message], hidden: Collection[str], opening: int = 0
) -> list[Row]:
    """The rows of the view after hiding, with their addresses and fixed marks.

    **Built from the full list and then filtered by id.**  A running row's
    address (`cur.N`) and its fixed mark come from its position in the full
    list; deriving them from the already-filtered view renumbers the rows after
    a hidden message and can skip them altogether.
    """
    hidden_ids = set(hidden)
    return [row for row in rows_of_view(messages, opening) if row.id not in hidden_ids]


def rows_from_wire(
    messages: Sequence[Mapping[str, Any]], *, carried: int | None = None
) -> list[Row]:
    """Rows for the live list as the agent server sends it over the RPC.

    A saved message carries `_mid`; the carried tail (the running run's
    messages, the last *carried* entries) has none and is addressed `cur.N`.
    The head messages (system, opening user) are skipped: they are before the
    tail and carry no `_mid`.
    """
    at: int = len(messages) - (carried or 0)
    rows: list[Row] = []
    for index, message in enumerate(messages):
        if message.get("role") == "system":
            continue
        mid = message.get("_mid") or message.get("mid")
        if not mid:
            if index < at:
                continue
            mid = current_address(index - at)
        rows.append(row_of(str(mid), message))
    if rows:
        first = next((row.id for row in rows if row.id.startswith(CURRENT_PREFIX)), "")
        mark = {first, rows[-1].id} if first else {rows[-1].id}
        rows = [replace(row, fixed=True) if row.id in mark else row for row in rows]
    return rows


def fixed_rows(rows: Sequence[Row]) -> set[str]:
    """The ids of the fixed rows: the running run's opening and the frontier."""
    return {row.id for row in rows if row.fixed}


def exchange_members(rows: Sequence[Row]) -> list[list[str]]:
    """Each tool exchange's member ids: the assistant message and its results.

    One exchange is an assistant message with tool calls plus every tool result
    answering one of its calls; the rows are in time order, so the results
    follow their call.  Harness pairs (`_check_new_input`, `_check_new_answer`)
    are exchanges too.
    """
    groups: list[list[str]] = []
    for index, row in enumerate(rows):
        if row.role != "assistant":
            continue
        calls = row.message.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            continue
        call_ids = {
            str(call.get("id"))
            for call in calls
            if isinstance(call, dict) and call.get("id") is not None
        }
        group = [row.id]
        for other in rows[index + 1 :]:
            if other.role == "assistant":
                break
            if (
                other.role == "tool"
                and str(other.message.get("tool_call_id")) in call_ids
            ):
                group.append(other.id)
        groups.append(group)
    return groups


def render_row(row: Row) -> str:
    """One row as a JSON line of the document: our fields and the LLM message."""
    payload: dict[str, Any] = {"id": row.id}
    if row.at:
        payload["at"] = shown(row.at)
    payload["tokens"] = row.tokens
    if row.channel:
        payload["channel"] = row.channel
    payload["message"] = row.message
    if row.part:
        payload["part"] = row.part
    if row.fixed:
        payload["fixed"] = True
    return json.dumps(payload, ensure_ascii=False)


def render_document(header: str, rows: Sequence[Row]) -> str:
    """The user message's text: the header, then one JSON line per row."""
    lines = [header.rstrip(), "", MESSAGES_MARKER]
    lines.extend(render_row(row) for row in rows)
    return "\n".join(lines)


def header_text(
    *,
    head: Sequence[Mapping[str, Any]],
    rows: Sequence[Row],
    budget_line: str,
    usage: str,
    running_fixed: bool = True,
    now: str = "",
) -> str:
    """The per-page header: the fixed head, budget/usage, and in-hand counts.

    *running_fixed* is whether every current-run row stays (a rebuild carries the
    running tail verbatim); a trim keeps only the running opening and the last
    message fixed and leaves the rest of the running tail selectable.  *now* is
    the time of this decision, printed as `NOW: …` for the model to place the
    rows' `at` times against.
    """
    lines: list[str] = []
    lines.append(
        "FIXED HEAD (the conversation's system prompt and opening user message):"
    )
    for entry in head:
        lines.append(json.dumps(native_message(entry), ensure_ascii=False))
    if not head:
        lines.append("(none)")
    lines.append("")
    if now:
        lines.append(f"NOW: {shown(now)}")
    lines.append(
        f"CONTEXT: last measured call {usage or 'not measured'}. {budget_line}"
    )
    saved = [row for row in rows if not row.id.startswith(CURRENT_PREFIX)]
    running = [row for row in rows if row.id.startswith(CURRENT_PREFIX)]
    saved_tokens = sum(row.tokens for row in saved)
    running_tokens = sum(row.tokens for row in running)
    rule = (
        "current run messages are always kept"
        if running_fixed
        else "the running opening and the last message are always kept"
    )
    lines.append(
        f"IN-HAND MESSAGES: {len(saved)} saved message(s) / ~{saved_tokens} tok; "
        f"current run: {len(running)} message(s) / ~{running_tokens} tok "
        f"({rule})."
    )
    if not running:
        lines.append("CURRENT RUN: no unsaved messages in this document.")
    return "\n".join(lines)


@dataclass(frozen=True)
class Page:
    """One decision call's rows and the document text built for it."""

    rows: list[Row]
    document: str
    #: Whether this page asks the recall condition (the page holding a current
    #: run message — or the last page when no current run message is in hand).
    recall: bool


def pack_pages(
    rows: Sequence[Row],
    *,
    header: str,
    page_budget: int,
    ask_recall: bool = True,
) -> list[Page]:
    """Pack messages into pages under *page_budget* tokens, in full text.

    A message that fits joins the current page until the next one would not; a
    single message over the page budget splits its text into numbered parts
    carrying the same id, so every character reaches the decision model.

    The first page holding a current-run row is marked `recall` (when
    *ask_recall*); with no current-run row, the last page asks.
    """
    base = estimate_text_tokens(header) + estimate_text_tokens(MESSAGES_MARKER) + 4
    available = max(page_budget - base, 1)

    def line_cost(row: Row) -> int:
        return estimate_text_tokens(render_row(row)) + 1

    def emit(group: list[Row]) -> Page:
        return Page(
            rows=list(group), document=render_document(header, group), recall=False
        )

    pages: list[Page] = []
    current: list[Row] = []
    current_cost = 0

    def flush() -> None:
        nonlocal current, current_cost
        if current:
            pages.append(emit(current))
            current = []
            current_cost = 0

    for row in rows:
        cost = line_cost(row)
        if cost <= available:
            if current and current_cost + cost > available:
                flush()
            current.append(row)
            current_cost += cost
            continue
        flush()
        for piece in _split_row(row, available, line_cost):
            pages.append(emit([piece]))
    flush()
    if not pages:
        pages.append(emit([]))
    if ask_recall:
        marked = False
        for index, page in enumerate(pages):
            if any(row.id.startswith(CURRENT_PREFIX) for row in page.rows):
                pages[index] = Page(rows=page.rows, document=page.document, recall=True)
                marked = True
                break
        if not marked:
            last = pages[-1]
            pages[-1] = Page(rows=last.rows, document=last.document, recall=True)
    return pages


def _split_row(row: Row, available: int, line_cost: Any) -> list[Row]:
    """Split one over-budget message into parts that each render within *available*.

    The part keeps the message's standard shape: a plain `content` string is
    cut into chunks on the same message; any other body (structured content,
    tool calls, thinking only) is rendered to its readable text
    (`message_text`) and carried as the `content` of a message of the same
    role.
    """
    content = row.message.get("content")
    if isinstance(content, str) and content:
        text = content

        def part_message(piece: str) -> dict[str, Any]:
            return {**row.message, "content": piece}

    else:
        text = message_text(row.message)

        def part_message(piece: str) -> dict[str, Any]:
            return {"role": row.role, "content": piece}

    if not text:
        return [row]
    if (
        line_cost(replace(row, message=part_message(text[:1]), part="0000/0000"))
        > available
    ):
        return [row]
    pieces: list[str] = []
    start = 0
    while start < len(text):
        low, high, best = 1, len(text) - start, 0
        while low <= high:
            middle = (low + high) // 2
            probe = replace(
                row,
                message=part_message(text[start : start + middle]),
                part="0000/0000",
            )
            if line_cost(probe) <= available:
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        if best <= 0:
            best = 1
        pieces.append(text[start : start + best])
        start += best
    total = len(pieces)
    return [
        replace(row, message=part_message(piece), part=f"{number}/{total}")
        for number, piece in enumerate(pieces, start=1)
    ]
