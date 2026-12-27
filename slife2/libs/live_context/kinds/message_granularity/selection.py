"""The message-granularity decision: schemas, parses, legality closure, budget trim.

**The answer is a keep-list.**  The decision model names the message ids to
keep; a message not named is left out, and `[]` keeps none of the shown rows.
The harness turns that decision into a legal selection: closure keeps every
tool exchange whole and every kept turn's opening message, fixed rows are
always kept, and over budget whole atoms are dropped earliest-first (never a
refusal on the automatic path).

**Nothing here does I/O** — a reply is parsed into a `Kept`, rows are closed
and trimmed, and a report is built from the result.  The store rows, the model
call and the live state are the runtime's.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

from slife2.helpers.timeutil import BOUND_GRAMMAR, can_place
from slife2.libs.live_context.kinds.message_granularity.document import (
    Row,
    exchange_members,
    rows_of_view,
)
from slife2.libs.turn.context import normalise_mids

#: The recall condition's fields, in the order they are read.
RECALL_KEYS = ("query", "sentences", "since", "until", "anchor")
ANCHORS = ("newest", "oldest")


def _id_list_field(description: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string"},
        "description": description,
    }


_KEEP_KEPT_TEXT = (
    "The kept message ids to keep, exactly as shown: "
    "`<turn_id>.<index>`. The running turn's messages (`cur.*`) always stay; a "
    "kept message not listed is left out, and `[]` keeps none of the kept "
    "messages shown. Each page is decided on its own; only ids shown in this "
    "document are read. A JSON array of strings."
)

_KEEP_VISIBLE_TEXT = (
    "The message ids to keep, exactly as shown: "
    "`<turn_id>.<index>` for an earlier turn's message and `cur.<index>` for "
    "the running turn's. A message not listed leaves the view; `[]` keeps none "
    "of the messages shown. Each page is decided on its own; only ids shown in "
    "this document are read. A JSON array of strings."
)


def _recall_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "description": (
            "Earlier turns the running turn needs from outside the current context: "
            "questions (`sentences`), words (`query`), a period "
            "(`since`/`until`) and which end survives (`anchor`). Every field "
            "is always given — null or empty means unused; all empty means no "
            "recall. Fill it only on the page showing `cur.0`; leave every "
            "field empty on other pages."
        ),
        "additionalProperties": False,
        "required": ["sentences", "query", "since", "until", "anchor"],
        "properties": {
            "sentences": {
                "description": (
                    "Questions for the earlier turns, in your own words, one "
                    "sentence per idea. null when none."
                ),
                "type": ["array", "null"],
                "items": {"type": "string"},
            },
            "query": {
                "description": (
                    "Keyword words for the earlier turns — names, paths, exact "
                    "strings. Without a sentence they are also read by meaning. "
                    "null when none."
                ),
                "type": ["string", "null"],
            },
            "since": {
                "description": (
                    f"Start of a period. Takes {BOUND_GRAMMAR}. null when none."
                ),
                "type": ["string", "null"],
            },
            "until": {
                "description": (
                    'End of a period, in the same grammar as "since". null when none.'
                ),
                "type": ["string", "null"],
            },
            "anchor": {
                "description": (
                    "Which end of a period to recall from; null for the newest "
                    "end. A question recall ignores it."
                ),
                "anyOf": [
                    {"type": "string", "enum": ["newest", "oldest"]},
                    {"type": "null"},
                ],
            },
        },
    }


#: The first-keep decision's tool schema: the keep-list plus the recall condition.
SELECT_REPLY: dict[str, Any] = {
    "type": "object",
    "description": (
        "The keep-list for the running turn's context, and the earlier turns "
        "to recall when it needs what is not in hand. Keep what is relevant "
        "and useful to continue the conversation."
    ),
    "additionalProperties": False,
    "required": ["keep", "recall"],
    "properties": {
        "keep": _id_list_field(_KEEP_KEPT_TEXT),
        "recall": _recall_schema(),
    },
}

#: The recall screen's tool schema: the keep-list only.
SCREEN_REPLY: dict[str, Any] = {
    "type": "object",
    "description": (
        "The final keep-list for the running turn's context, over the "
        "messages kept in hand and those recalled. Keep what is relevant and "
        "useful to continue the conversation; a recalled turn may contribute a "
        "single message; there is no further recall."
    ),
    "additionalProperties": False,
    "required": ["keep"],
    "properties": {"keep": _id_list_field(_KEEP_KEPT_TEXT)},
}

#: The transient trim's tool schema: the keep-list over the visible rows.
TRIM_REPLY: dict[str, Any] = {
    "type": "object",
    "description": (
        "The keep-list over the visible messages: what this turn's later "
        "calls still need. A message not listed leaves this turn's view; `[]` "
        "keeps none."
    ),
    "additionalProperties": False,
    "required": ["keep"],
    "properties": {"keep": _id_list_field(_KEEP_VISIBLE_TEXT)},
}


@dataclass(frozen=True)
class Kept:
    """One parsed decision: the ids to keep and, when asked, a recall condition."""

    keep: list[str]
    recall: dict[str, str | list[str] | None] | None = None


def _one_object(text: str) -> tuple[dict[str, Any] | None, str]:
    """The one JSON object a reply holds, or why there is none."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None, "the reply is not one JSON object"
    try:
        raw = json.loads(text[start : end + 1])
    except ValueError:
        return None, "the reply is not one JSON object"
    if not isinstance(raw, dict):
        return None, "the reply is not one JSON object"
    return raw, ""


def _recall(raw: Any) -> dict[str, str | list[str] | None] | None | str:
    """The `recall` condition, `None` for nothing asked, or a refusal sentence."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return '"recall" is one object holding the condition'
    sentences = raw.get("sentences")
    if sentences is not None:
        if not isinstance(sentences, list) or not all(
            isinstance(sentence, str) for sentence in sentences
        ):
            return '"recall.sentences" is a list of strings, one sentence per idea'
        sentences = [sentence for sentence in sentences if sentence.strip()]
    for key in RECALL_KEYS:
        if key == "sentences":
            continue
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            return f'"recall.{key}" is a string'
    anchor = raw.get("anchor")
    if anchor is not None and anchor not in ANCHORS:
        return '"recall.anchor" is "newest" or "oldest"'
    for key in ("since", "until"):
        bound = raw.get(key)
        if bound and not can_place(bound, role=key):
            return (
                f'"recall.{key}" is not a time I can place — expected {BOUND_GRAMMAR}'
            )
    condition: dict[str, Any] = {key: raw.get(key) for key in RECALL_KEYS}
    condition["sentences"] = sentences
    return condition if any(value for value in condition.values()) else None


def parse_decision(text: str, *, allow_recall: bool) -> tuple[Kept | None, str]:
    """One decision reply as a `Kept`, or why it cannot be read."""
    raw, reason = _one_object(text)
    if raw is None:
        return None, reason
    allowed = {"keep", "recall"} if allow_recall else {"keep"}
    unknown = set(raw) - allowed
    if unknown:
        names = ", ".join(
            sorted(json.dumps(name, ensure_ascii=False) for name in unknown)
        )
        return None, f"only {sorted(allowed)} are read, and the reply also held {names}"
    raw_keep = raw.get("keep")
    if not isinstance(raw_keep, list) or any(
        not isinstance(value, str) or not value.strip() for value in raw_keep
    ):
        return (
            None,
            '"keep" is a JSON array of message id strings — never a string containing one',
        )
    ids = normalise_mids(value.strip() for value in raw_keep)
    recall: dict[str, str | list[str] | None] | None = None
    if allow_recall:
        parsed = _recall(raw.get("recall"))
        if isinstance(parsed, str):
            return None, parsed
        recall = parsed
    return Kept(keep=ids, recall=recall), ""


def fixed_ids(rows: Sequence[Row]) -> set[str]:
    """The rows the harness always keeps: the fixed ones (running opening/frontier)."""
    return {row.id for row in rows if row.fixed}


def selectable_ids(view: Sequence[Any]) -> list[str]:
    """The visible ids a selection may drop: all rows but the fixed ones.

    The view is a message list (`Message`); its system prompt is not a row and
    the running turn's opening and frontier are fixed.
    """
    rows = rows_of_view(view)
    fixed = {row.id for row in rows if row.fixed}
    return [row.id for row in rows if row.id and row.id not in fixed]


def close(
    rows: Sequence[Row],
    keep: Collection[str],
    *,
    fixed: Collection[str] = (),
) -> set[str]:
    """The minimal legal keep set containing *keep* and the fixed rows.

    **Legality is the harness's, not the model's.**  Every tool exchange stays
    whole when any member is kept; any kept message of a turn keeps that turn's
    opening message (index 0); the fixed rows are always kept.  Ids not in
    *rows* are ignored.
    """
    by_id = {row.id: row for row in rows}
    wanted = {mid for mid in [*keep, *fixed] if mid in by_id}
    openings = {row.turn: row.id for row in rows if row.index == 0}
    groups = exchange_members(rows)
    changed = True
    while changed:
        changed = False
        for group in groups:
            present = [mid for mid in group if mid in by_id]
            if any(mid in wanted for mid in present):
                for mid in present:
                    if mid not in wanted:
                        wanted.add(mid)
                        changed = True
        turns = {row.turn for row in rows if row.id in wanted}
        for turn in turns:
            opening = openings.get(turn)
            if opening is not None and opening not in wanted:
                wanted.add(opening)
                changed = True
    return wanted


def atoms(rows: Sequence[Row], keep: Collection[str]) -> list[list[str]]:
    """The closure components of a keep set, in time order.

    Two kept rows are coupled when they belong to one tool exchange, or when
    they share a turn's opening (any kept message of a turn keeps its opening,
    so a turn's kept block is one atom).  An atom is the unit the budget trim
    drops whole.
    """
    kept = set(keep)
    order = {row.id: index for index, row in enumerate(rows)}
    parent: dict[str, str] = {mid: mid for mid in kept}

    def find(mid: str) -> str:
        while parent[mid] != mid:
            parent[mid] = parent[parent[mid]]
            mid = parent[mid]
        return mid

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for group in exchange_members(rows):
        present = [mid for mid in group if mid in kept]
        for other in present[1:]:
            union(present[0], other)
    openings = {row.turn: row.id for row in rows if row.index == 0}
    by_turn: dict[str, list[str]] = {}
    for row in rows:
        if row.id in kept:
            by_turn.setdefault(row.turn, []).append(row.id)
    for turn, ids in by_turn.items():
        opening = openings.get(turn)
        if opening is not None and opening in kept:
            for mid in ids:
                union(opening, mid)
    components: dict[str, list[str]] = {}
    for row in rows:
        if row.id in kept:
            components.setdefault(find(row.id), []).append(row.id)
    result = [sorted(ids, key=lambda mid: order[mid]) for ids in components.values()]
    result.sort(key=lambda ids: order[ids[0]])
    return result


def trim_to_budget(
    rows: Sequence[Row],
    keep: Collection[str],
    *,
    budget: int,
    fixed: Collection[str] = (),
) -> tuple[list[str], list[str]]:
    """Drop whole atoms earliest-first until the kept rows cost at most *budget*.

    **The model's keep-list is a preference; the budget is the harness's
    bound.**  The kept rows are closed first (`close`), then grouped into
    atoms (`atoms`); while the kept rows' estimated tokens exceed *budget* the
    earliest atom that holds no fixed row is dropped whole.  An atom holding a
    fixed row is never dropped; if the fixed atoms alone exceed the budget the
    trim stops there rather than refusing the selection.  Returns the final
    keep ids in time order and the ids the trim dropped.
    """
    by_id = {row.id: row for row in rows}
    order = [row.id for row in rows]
    final = close(rows, keep, fixed=fixed)
    total = sum(by_id[mid].tokens for mid in final if mid in by_id)
    dropped: list[str] = []
    for atom in atoms(rows, final):
        if total <= budget:
            break
        if any(mid in fixed for mid in atom):
            continue
        for mid in atom:
            final.discard(mid)
        total -= sum(by_id[mid].tokens for mid in atom if mid in by_id)
        dropped.extend(mid for mid in order if mid in atom)
    kept_order = [mid for mid in order if mid in final]
    dropped_order = [mid for mid in order if mid in dropped]
    return kept_order, dropped_order


# ── reports ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RebuildReport:
    """The counts the durable rebuild's model-facing report prints.

    Every count names its unit: `kept`/`in_hand` are in-hand messages,
    `running` is the running-turn rows carried outside that count,
    `recalled_turns`/`outside` are turns and `recalled_messages` are the
    recalled turns' messages, `screen_dropped` is the messages the screen left
    out, and `final_keep` is every non-system message in the rebuilt view.
    """

    kept: int
    in_hand: int
    running: int
    recalled_turns: int
    recalled_messages: int
    outside: int
    final_keep: int
    screen_dropped: int
    tokens: str
    rerank: str = ""
    screen: str = ""
    decision: str = ""
    reason: str = ""
    trimmed: int = 0


def rebuild_report(report: RebuildReport) -> str:
    """What `_context_select` answers on success, in one line.

    The counts run in the order the decision ran and each carries its unit:
    in-hand messages kept (the running rows are fixed and counted apart),
    turns and messages recalled from the log outside the context, messages the
    screen dropped, the final keep the screen and the budget settled on, and
    the rebuilt list's estimated size.  Notes name a lost cross-encoder, a
    failed screen, a budget trim and a decision that did not answer.
    """
    notes = ""
    if report.rerank:
        notes += f" (rerank {report.rerank})"
    if report.screen:
        notes += f" (screen {report.screen})"
    if report.trimmed:
        notes += f" (budget trimmed {report.trimmed} message(s))"
    if report.decision:
        notes += f" (decision: {report.decision})"
    running = f" (+{report.running} running fixed)" if report.running else ""
    return (
        f"kept {report.kept}/{report.in_hand} message(s) in hand"
        f"{running}, recalled {report.recalled_turns}/{report.outside} turn(s) "
        f"({report.recalled_messages} message(s)), screen dropped "
        f"{report.screen_dropped} message(s), final keep {report.final_keep} "
        f"message(s){notes}, estimated message tokens ~{report.tokens}."
    )


@dataclass(frozen=True)
class Trimmed:
    """What one transient trim did: what it saw, what it hid, and why not."""

    seen: int
    dropped: int
    decision: str = ""
    refused: str = ""
    tokens: str = ""
    hidden: list[str] = field(default_factory=list)


def trim_report(result: Trimmed, *, recorded: bool = True) -> str:
    """What `_context_trim` tells the model, in the transcript and the row."""
    subject = "turn" if recorded else "task"
    usage = f" Estimated message tokens ~{result.tokens}." if result.tokens else ""
    if result.refused:
        return (
            f"No trim: {result.refused}. The {subject} continues on its full "
            f"view.{usage}"
        )
    if result.decision:
        return (
            f"No trim: the selector did not answer ({result.decision}). The "
            f"{subject} continues on the full context.{usage}"
        )
    if not result.dropped:
        return (
            f"Nothing dropped: the {subject} keeps all {result.seen} visible "
            f"messages.{usage}"
        )
    if not recorded:
        return (
            f"Dropped {result.dropped} message(s) from this task's model "
            f"context.{usage}"
        )
    return (
        f"Dropped {result.dropped} message(s) from this turn's model context. "
        f"The turn log keeps every one of them, and the next turn starts from "
        f"the full conversation.{usage}"
    )
