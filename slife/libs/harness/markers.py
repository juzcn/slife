"""`[Name:{…}]` — the marker a plugin puts in front of a message it delivers,
how one is built, and how a screen takes one back off.

A marker is **content**: it goes into the run's row along with the message and
comes back out of it verbatim, which is what its word-shaped spelling says and
`[RUN-FAILED:…]`'s capitals do not (SDD §5.5).  Its reader is the model — for
WeChat it carries the two ids a reply needs, and for an agent task it says which
task an answer came from — and a screen has the channel already, as the bubble's
own prefix, so it removes one before drawing.

**This module holds the shape and no name.**  Which prefixes exist is each
writer's own fact (`slife.plugins.wechat.server.MARKER_PREFIX`,
`slife.plugins.agent_task.server.MARKER_PREFIX`) and the caller hands them in.  A table
of markers here would be the second place a marker is spelled, and the comment
in `slife.tui.widgets` says why that is the failure: the module that writes a
marker is the one that knows what it looks like, and a copy drifts into printing
the raw marker at somebody.

Nothing here compares two markers or reads the case — the case is a
convention about *where* a marker lives and no code has ever read it (SDD
§5.5).  This is the shape itself: `wrap` builds a marker, `strip` takes it off
and `payload` reads the object it carries — none of them knows a name or what
a field means; a caller asking for a field is the one that knows it.

**Where a marker ends is a shape question, and it is asked as one.**  The end is
the `]` that closes the payload's own braces, found by a scan of quoting and
brace depth — `[Name:{…}]` is the shape both writers build, and a `]` inside a
JSON string is a character of somebody's words rather than the end of anything
(see `_marker_end`).  Nothing inside is read: no field is looked up and no value
is interpreted, which is all "nothing here parses a marker" means.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

#: The characters the shape is made of: a brace-delimited payload between the
#: brackets, and the two that quote and escape a string inside it.  Named because
#: the scan below is about *this* shape rather than about brackets in general.
_PAYLOAD_OPEN = "{"
_PAYLOAD_CLOSE = "}"
_MARKER_END = "]"
_QUOTE = '"'
_ESCAPE = "\\"


def wrap(prefix: str, payload: Mapping[str, Any] | str) -> str:
    """One marker: the writer's prefix, the payload, the closing bracket.

    **The envelope is built here so the shape is written once.**  A writer that
    spells `prefix + json.dumps(payload) + "]"` by hand is another place the
    shape can drift — the closing bracket is the same character `_marker_end`
    scans for, so one builder keeps the writer and the reader in agreement by
    construction.  The *name* stays with each writer (the module docstring's
    rule): `prefix` is handed in, never chosen here.

    `payload` is what goes inside the brackets: a mapping this serialises, or
    the JSON text a writer already built — `note` is also a screen's
    reader, so its serialisation is shared rather than repeated.

    **`ensure_ascii` off**, unlike the run-event codec: a marker is content in
    a conversation rather than a payload on a progress channel, and a name that
    is not ASCII should read as itself in a transcript.
    """
    body = (
        payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    )
    return f"{prefix}{body}{_MARKER_END}"


def _marker_end(content: str, start: int) -> int:
    """The index just past a marker's closing bracket, or -1 if it is torn.

    **A payload's own brackets must not end the marker.**  The first `]` after
    the prefix cannot be the end, because writers put a `json.dumps` object
    there: an agent task's name is model-chosen free text and `json.dumps` does
    not escape `]`, so a task named `parse [draft] config` produces a marker
    that stops inside its own payload and draws the raw JSON tail over the
    message.  The same line breaks the promise the docstring above makes — a `]`
    inside the *message body* ends a torn marker early and eats the first words
    the person wrote.  Both callers are display paths, so neither is data loss;
    both are a wrong line, which is the kind nothing reports.

    So the end is found by the shape rather than by the next bracket: the payload
    is one brace-delimited object, a `"` opens a string that may hold any bracket
    at all, and `\\` escapes the character after it.  A marker whose braces never
    balance — a torn row, a hand-edited file — answers -1, and the caller shows
    it whole, which is what the docstring above promises.
    """
    if start >= len(content) or content[start] != _PAYLOAD_OPEN:
        return -1
    depth = 0
    quoted = False
    escaped = False
    for index in range(start, len(content)):
        character = content[index]
        if escaped:
            escaped = False
        elif quoted:
            if character == _ESCAPE:
                escaped = True
            elif character == _QUOTE:
                quoted = False
        elif character == _QUOTE:
            quoted = True
        elif character == _PAYLOAD_OPEN:
            depth += 1
        elif character == _PAYLOAD_CLOSE:
            depth -= 1
        elif character == _MARKER_END and depth == 0:
            return index + 1
    return -1


def payload(content: str) -> Mapping[str, Any] | None:
    """The JSON object a leading marker carries, or None.

    **The shape, not a name or a field.**  A marker is `[Name:{…}]`: the name
    between the bracket and the colon is not read and the object's fields are
    not interpreted — a caller that asks for a field is the one that knows
    what it means.  Text that does not open with a marker, or whose payload is
    torn or not a JSON object, answers None.
    """
    if not content.startswith("["):
        return None
    colon = content.find(":", 1)
    if colon <= 1:
        return None
    name = content[1:colon]
    if any(character.isspace() or character in "[]{}" for character in name):
        return None
    start = colon + 1
    end = _marker_end(content, start)
    if end == -1:
        return None
    try:
        found = json.loads(content[start : end - 1])
    except ValueError:
        return None
    return found if isinstance(found, Mapping) else None


def strip(content: str, *prefixes: str) -> str:
    """*content* as a person reads it: one of *prefixes* taken back off.

    **A leader, and a leader that closes.**  A marker is a prefix by
    construction, so text that merely *mentions* one is left alone — and so is a
    bracket that never closes, which is a torn row or a hand-edited file: a
    display that eats the rest of a message is worse than one that shows a
    marker it could not read.

    **A prefix with a payload that is not the shape is left alone too**, for the
    same reason: a row nobody's writer built is one this function cannot say the
    end of, and showing it whole is the mistake that costs a reader least.

    A prefix that is not there changes nothing, so a caller may hand in every
    marker it knows about without first asking which one it has — which is what
    the window does, and what keeps adding a third from being a change here.
    """
    for prefix in prefixes:
        if not content.startswith(prefix):
            continue
        end = _marker_end(content, len(prefix))
        if end != -1:
            return content[end:].lstrip()
    return content
