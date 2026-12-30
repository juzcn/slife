"""Pure message-row arithmetic for the `model_managed` kind: rows, atoms, fit.

No I/O, no clocks, no model calls.  A *row* is one live-view message with its
address: a saved message keeps its row id (`"12"`), a message of the running
run is `cur.{index}` from the run's opening; the fixed head (system prompt and
the opening user message) is not a row.

An *atom* is the closure unit: one assistant message with its tool calls and
their results (harness pairs included) is one atom, and a lone message is an
atom of its own.  A view edit keeps an atom whole when it names any member; the
hard-bound fit drops whole atoms earliest-first and never drops the atom of
the view's last visible row.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from slife.libs.agent.context import RUN_PROMPT_PREFIX
from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    HARNESS_CALL_PREFIX,
)
from slife.libs.harness.markers import strip as strip_marker

#: The prefix a message of the running run carries in its address.
CURRENT_PREFIX = "cur."

#: How much of a message's text the view listing shows.
PREVIEW_CHARS = 100


@dataclass(frozen=True)
class Row:
    """One live-view message with its address and its estimated cost."""

    id: str
    saved: bool
    role: str
    kind: str
    tokens: int
    message: Mapping[str, Any]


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


def _harness_tool(call_id: str) -> str:
    """The tool name a harness call id was minted for, or `""`."""
    if not call_id.startswith(HARNESS_CALL_PREFIX):
        return ""
    rest = call_id[len(HARNESS_CALL_PREFIX) :]
    name, separator, _ = rest.rpartition("_")
    return name if separator else rest


def message_kind(message: Mapping[str, Any]) -> str:
    """The row's kind: user / answer / assistant / tool_call / thinking / result."""
    role = str(message.get("role") or "")
    if role == "user":
        return "user"
    if role == "tool":
        tool = _harness_tool(str(message.get("tool_call_id") or ""))
        if tool == CHECK_NEW_INPUT.removeprefix("_"):
            return "user"
        if tool == CHECK_NEW_ANSWER.removeprefix("_"):
            return "answer"
        return "result"
    if role == "assistant":
        calls = message.get("tool_calls")
        if isinstance(calls, list) and calls:
            return "tool_call"
        thinking = message.get("thinking")
        if (
            isinstance(thinking, str)
            and thinking.strip()
            and not _content_text(message.get("content"))
        ):
            return "thinking"
        return "assistant"
    return role or "other"


def preview(message: Mapping[str, Any], limit: int = PREVIEW_CHARS) -> str:
    """The short text the view listing shows for one message.

    The run-prompt lead is stripped as it is a harness annotation rather than
    what a person sent; a message with no prose shows its tool calls and, when
    there is nothing else, its thinking.
    """
    text = strip_marker(_content_text(message.get("content")), RUN_PROMPT_PREFIX)
    parts: list[str] = [text] if text else []
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            function = function if isinstance(function, Mapping) else {}
            parts.append(f"call {function.get('name') or ''}")
    thinking = message.get("thinking")
    if isinstance(thinking, str) and thinking.strip() and not text:
        parts.append(thinking)
    joined = " ".join(" ".join(parts).split())
    if len(joined) <= limit:
        return joined
    return joined[:limit].rstrip() + "…"


def _row(row_id: str, saved: bool, record: Mapping[str, Any]) -> Row:
    return Row(
        id=row_id,
        saved=saved,
        role=str(record.get("role") or ""),
        kind=message_kind(record),
        tokens=estimate_message_tokens(record),
        message=record,
    )


def rows_of(messages: Sequence[Message], opening: int) -> list[Row]:
    """Every non-head row of a live message list, hidden or not, in time order.

    The system rows are never rows; a message before *opening* with no saved id
    is the fixed head and is not a row either.  A saved message carries its
    row id; a message from *opening* on is the running run's and is addressed
    `cur.N`.
    """
    rows: list[Row] = []
    for index, message in enumerate(messages):
        if message.role == "system":
            continue
        mid = message.mid
        if mid:
            rows.append(_row(mid, True, message.to_record()))
        elif index >= opening:
            rows.append(
                _row(current_address(index - opening), False, message.to_record())
            )
    return rows


def rows_from_wire(messages: Sequence[Mapping[str, Any]], carried: int) -> list[Row]:
    """Every non-head row of the wire messages, hidden or not, in time order.

    A saved message carries `_mid`; the last *carried* entries have none and
    are addressed `cur.N`; earlier entries with no id are the fixed head.
    """
    at = len(messages) - max(0, carried)
    rows: list[Row] = []
    for index, message in enumerate(messages):
        if message.get("role") == "system":
            continue
        mid = message.get("_mid") or message.get("mid")
        if mid:
            rows.append(_row(str(mid), True, dict(message)))
        elif index >= at:
            rows.append(_row(current_address(index - at), False, dict(message)))
    return rows


def visible_rows(rows: Sequence[Row], hidden: Collection[str]) -> list[Row]:
    """The rows left after the run's hidden live ids are taken out."""
    hidden_ids = set(hidden)
    return [row for row in rows if row.id not in hidden_ids]


def heads(messages: Sequence[Message], opening: int) -> list[dict[str, Any]]:
    """The fixed head messages: those before *opening* with no saved id."""
    out: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if index >= opening:
            break
        if message.mid:
            continue
        out.append(message.to_record())
    return out


def heads_from_wire(
    messages: Sequence[Mapping[str, Any]], carried: int
) -> list[dict[str, Any]]:
    """The fixed head messages of the wire list: before the carried tail, no id."""
    at = len(messages) - max(0, carried)
    out: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if index >= at:
            break
        if message.get("_mid") or message.get("mid"):
            continue
        out.append(dict(message))
    return out


def atoms(rows: Sequence[Row]) -> list[list[Row]]:
    """The closure atoms of *rows*, in time order.

    One assistant message with tool calls plus the tool results answering them
    is one atom; every other row is an atom of its own.  A result that answers
    no call before the next assistant message stays its own atom.
    """
    order = {row.id: index for index, row in enumerate(rows)}
    parent = {row.id: row.id for row in rows}

    def find(mid: str) -> str:
        while parent[mid] != mid:
            parent[mid] = parent[parent[mid]]
            mid = parent[mid]
        return mid

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for index, row in enumerate(rows):
        if row.role != "assistant":
            continue
        calls = row.message.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            continue
        call_ids = {
            str(call.get("id"))
            for call in calls
            if isinstance(call, Mapping) and call.get("id") is not None
        }
        for other in rows[index + 1 :]:
            if other.role == "assistant":
                break
            if (
                other.role == "tool"
                and str(other.message.get("tool_call_id")) in call_ids
            ):
                union(row.id, other.id)

    groups: dict[str, list[Row]] = {}
    for row in rows:
        groups.setdefault(find(row.id), []).append(row)
    ordered = list(groups.values())
    ordered.sort(key=lambda group: order[group[0].id])
    return ordered


def close_ids(rows: Sequence[Row], keep: Collection[str]) -> set[str]:
    """*keep* expanded so every tool exchange named by any member stays whole."""
    wanted = set(keep)
    out = set(wanted)
    for group in atoms(rows):
        ids = [row.id for row in group]
        if any(mid in wanted for mid in ids):
            out.update(ids)
    return out


def fit_drops(rows: Sequence[Row], *, budget: int) -> list[str]:
    """The ids the hard bound drops from *rows* (already visible), earliest first.

    Drops whole atoms until the rows cost at most *budget* tokens.  The atom
    holding the view's last row is never dropped; a view whose frontier atom
    alone is over the budget stops there and drops nothing further.
    """
    if not rows:
        return []
    total = sum(row.tokens for row in rows)
    if total <= budget:
        return []
    frontier = rows[-1].id
    dropped: list[str] = []
    for group in atoms(rows):
        if total <= budget:
            break
        if any(row.id == frontier for row in group):
            continue
        dropped.extend(row.id for row in group)
        total -= sum(row.tokens for row in group)
    return dropped


def render_kept(
    rows: Sequence[Mapping[str, Any]],
    kept: Sequence[int],
    *,
    head: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The messages of the kept ids: fixed head, then each kept row with `_mid`."""
    wanted = {int(mid) for mid in kept}
    built: list[dict[str, Any]] = [dict(message) for message in head]
    for row in rows:
        message_id = int(row["message_id"])
        if message_id not in wanted:
            continue
        carried = dict(row["message"])
        carried["_mid"] = str(message_id)
        built.append(carried)
    return built
