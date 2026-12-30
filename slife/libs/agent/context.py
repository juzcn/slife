"""The conversation text a context policy is rendered on: markers and prompts.

What a conversation looks like once it is written down for a model — the
`[RUN-PROMPT:{…}]` lead a run opens with, the `[RUN-FAILED:…]` /
`[RUN-INTERRUPTED:…]` notes that close a run that could not answer, the one
formatter for a context figure, the usage read's shared tool text and report,
and the content helpers (`with_lead`, `without_lead`, `with_note`) — plus the
id-list rules every selection shares (`normalise_ids`, `normalise_mids`).

**None of this is one policy's contract.**  Every `messages.live_context` kind
addresses the same stored messages and annotates the same transcript, so the
text lives here and the decisions about what to keep live in the kind's own
package (`slife.libs.live_context`).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from slife.helpers.clock import now, shown
from slife.libs.harness.markers import wrap

#: The per-run prompt marker: the clock and the plan at the start of the run the
#: model is about to answer.  Added to the `_check_new_input` tool result when
#: the input pair is written, and removed before the message is saved, so it is
#: never stored and never reconstructed from a row.  Its readers are the model
#: answering and the decision that reads the live conversation.  It is never
#: seen by a screen.  **No context figure**: the previous call's is stale
#: before the rebuild, and `_context_select`'s report carries the run's own
#: estimate.
RUN_PROMPT_PREFIX = "[RUN-PROMPT:"

#: The harness's record of a run that died: the result text of the
#: `_check_new_answer` pair that closes it.  A capitals marker in the harness's
#: voice, so a model reading its history knows why it stopped.
RUN_FAILED_PREFIX = "[RUN-FAILED:"

#: The harness's record of a run that was cut short — cancelled by its caller or
#: stopped by the harness.  The same shape and the same reason as
#: `RUN_FAILED_PREFIX`.
RUN_INTERRUPTED_PREFIX = "[RUN-INTERRUPTED:"

RUN_SUFFIX = "]"


def normalise_ids(values: Iterable[Any]) -> list[int]:
    """An id list with duplicates collapsed to their **first** position.

    First and not last, which is the only choice that keeps the list's meaning:
    the order *is* the content, so a later mention of an id already in the list
    is a repeat rather than a correction — nothing in a second mention says
    where in time it belongs.

    The ints are coerced rather than trusted, because the values arrive from two
    directions that neither type-check the other: a model's reply, and a list
    read back out of the store, where a stringly `"7"` reaching a `rowid IN (…)`
    query matches nothing — and the failure would be a silently short context
    rather than an error.
    """
    seen: dict[int, None] = {}
    for value in values:
        seen.setdefault(int(value), None)
    return list(seen)


def normalise_mids(values: Iterable[Any]) -> list[str]:
    """A live message id list with duplicates collapsed to their first position.

    The same rule as `normalise_ids`, for the ids the live view carries (a saved
    message id as a string, or `cur.{index}` for a message of the running run):
    those are strings, not row ids, so the coercion is `str` rather than `int`.
    """
    seen: dict[str, None] = {}
    for value in values:
        seen.setdefault(str(value), None)
    return list(seen)


def context_usage(tokens: int, window: int) -> tuple[str, float]:
    """The status bar's context figure, as text and as a percentage.

    **One formatter, because the bar, the selector and the rebuild's answer read
    the same number.**  A model with no declared window answers the count alone:
    a percentage of a window nobody declared is a number that means nothing.
    `""` for zero tokens and no window: there is no figure to show.
    """
    if window > 0:
        used = tokens / window * 100
        return f"{tokens:,} ({used:.1f}%)", used
    return (f"{tokens:,}" if tokens else ""), 0.0


#: The usage read's model-facing description.  **One spelling for every
#: `messages.live_context` kind**: `context_usage` is a fixed harness tool of
#: the agent servers, not a kind's own.
CONTEXT_USAGE_TEXT = (
    "Report the last model call's measured token usage — the whole request, "
    "tool schemas included — its share of the prompt budget, and the fraction "
    "at which the harness compacts the view automatically. Call it when "
    "deciding whether to edit the view early."
)

#: `context_usage`'s schema: it takes no arguments.
CONTEXT_USAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def context_usage_report(
    last_tokens: int, prompt_window: int, *, compact_at: float
) -> str:
    """What `context_usage` answers: the last measured call and the threshold.

    **A measurement, not an estimate.**  The figure is the provider's own
    `total_tokens` for the last completed call — the number the status bar
    shows and the automatic pass compares.  No threshold is named when there is
    no window or the automatic pass is off.
    """
    if last_tokens:
        report = (
            "Last model call: token usage "
            f"{context_usage(last_tokens, prompt_window)[0]}."
        )
    else:
        report = "The last model call reported no token usage."
    if prompt_window > 0 and compact_at > 0:
        report += f" The harness compacts automatically at {compact_at:.0%}."
    return report


def run_prompt_note(facts: Mapping[str, Any]) -> str:
    """The fixed head of a run's prompt, built from the facts its caller has.

    **A prompt for the run about to execute, not a record of one.**  It is
    prepended to the `_check_new_input` tool result when the input pair is
    written and removed before the message row is saved, so it never enters the
    store or the index.  `facts` is the whole payload; a missing key is silence.
    """
    return wrap(RUN_PROMPT_PREFIX, facts)


def run_prompt_lead(
    plan: Sequence[Mapping[str, Any]] = (),
) -> str:
    """The `[RUN-PROMPT:{…}]` lead a run opens with.

    The clock is sampled where the run starts; the plan is the model's current
    list (`slife.libs.agent.plan`), replayed here because a rebuild cannot
    decide about it.  An empty plan is omitted.
    """
    facts: dict[str, Any] = {"now": shown(now())}
    if plan:
        facts["plan"] = [dict(item) for item in plan]
    return run_prompt_note(facts)


def failure_text(failure: BaseException) -> str:
    """One failure, in the words every reader of it shares.

    **One spelling for the three places a failure is written down**: the
    operator's `run_done` line, the `[RUN-FAILED:…]` note the run ends with, and
    a context decision's answer name why it did not happen.
    """
    return f"{type(failure).__name__}: {failure}"


def run_failed_note(error: str) -> str:
    """The note a run ends with when it could not go on, and why.

    **A capitals marker in the harness's voice**, so a model reading its own
    history does not take it for something it said.  It is written as the
    result of the `_check_new_answer` pair that closes the run.
    """
    return wrap(RUN_FAILED_PREFIX, {"by": "harness", "error": error})


def _marker_field(content: Any, prefix: str, field: str) -> str | None:
    """One string field of a harness marker message, or `None`."""
    if not isinstance(content, str) or not content.startswith(prefix):
        return None
    payload = content[len(prefix) :]
    if not payload.endswith(RUN_SUFFIX):
        return None
    try:
        found = json.loads(payload[: -len(RUN_SUFFIX)])
    except json.JSONDecodeError:
        return None
    value = found.get(field) if isinstance(found, dict) else None
    return value if isinstance(value, str) else None


def run_failed_error(content: Any) -> str | None:
    """The error a `[RUN-FAILED:…]` note carries, or `None`."""
    return _marker_field(content, RUN_FAILED_PREFIX, "error")


def run_interrupted_note(reason: str, *, by: str = "caller") -> str:
    """The note a run ends with when it was cut short before its answer.

    `by` names who stopped it: `caller` for a cancellation, `harness` for
    another interruption of the run itself.  `reason` is the stable word the
    `run_done` log line uses (`cancelled`).
    """
    return wrap(RUN_INTERRUPTED_PREFIX, {"by": by, "reason": reason})


def run_interrupted_reason(content: Any) -> str | None:
    """The reason a `[RUN-INTERRUPTED:…]` note carries, or `None`."""
    return _marker_field(content, RUN_INTERRUPTED_PREFIX, "reason")


def with_note(content: Any, note: str) -> Any:
    """A message's content with the note appended.

    Two shapes, because content is a string or a list of parts: text is
    appended to text, and a part-list gains a text part.
    """
    if isinstance(content, str):
        return f"{content} {note}" if content.strip() else note
    if isinstance(content, list):
        return [*content, {"type": "text", "text": note}]
    return note


def with_lead(content: Any, note: str) -> Any:
    """A message's content with a leading note — the inverse of `without_lead`.

    Two shapes for `with_note`'s reason, and one rule of its own: the note is
    joined by a single space that `without_lead` takes back, so the person's own
    leading whitespace survives the round trip.
    """
    if isinstance(content, str):
        return f"{note} {content}" if content.strip() else note
    if isinstance(content, list):
        return [{"type": "text", "text": note}, *content]
    return note


def without_lead(content: Any, note: str) -> Any:
    """`with_lead`'s inverse, and the reason it is a pair rather than a strip.

    **Exactly the note and its one joining space**, not `lstrip`: the person's
    text is not trimmed.  A content that does not start with the note is
    returned unchanged.
    """
    if isinstance(content, str):
        if content == note:
            return ""
        lead = f"{note} "
        return content[len(lead) :] if content.startswith(lead) else content
    if isinstance(content, list):
        if not content:
            return content
        first = content[0]
        if not isinstance(first, dict) or first.get("type") != "text":
            return content
        text = first.get("text")
        if not isinstance(text, str):
            return content
        if text == note:
            return content[1:]
        joined = f"{note} "
        if not text.startswith(joined):
            return content
        rest = text[len(joined) :]
        if not rest:
            return content[1:]
        trimmed = dict(first)
        trimmed["text"] = rest
        return [trimmed, *content[1:]]
    return content
