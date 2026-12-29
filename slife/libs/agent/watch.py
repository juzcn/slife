"""What a watcher is handed: a conversation's history, then its runs.

The vocabulary is `slife.libs.agent.events`' for everything a run produces.  What is
added here is the four things a *watcher* needs that a run's own caller
already knows or never sees:

* **`Snapshot`** — the runs the store already holds.  It is sent once, first,
  so a screen that has just opened draws the same history `transcript` would
  have given it, and so the live events that follow have a defined place to
  start from.  A watcher that skipped it would show a conversation beginning in
  the middle of somebody else's work.
* **`RunStarted`** — the message that opened a run.  A run's caller sent
  that message and has it on its own screen; a watcher did not, so without this
  frame the first thing it would see is an answer to a question it never read.
* **`TaskBrief`** — what opened an agent task's run.  A task has no incoming
  message and no stored conversation: its description is the whole of what it
  was given, and it is the one thing a watcher could not otherwise see.  It is a
  frame of its own rather than a `RunStarted` because a description has no
  sender — drawing it as a message would put words in somebody's mouth.
* **`Closed`** — the conversation is not watchable any more (the subagent was
  removed, the task stopped), and this is the last frame.  The call ends with it
  rather than hanging on a stream nothing will ever write to again.

**The encode and decode halves live here, together, for `events`' reason**: one
round trip is the whole contract, and a decoder in the TUI with an encoder in
the agent server is how the two come to disagree about a key.  The run events
themselves are encoded by `events.encode`, unchanged — a second spelling of a
`TextDelta` would be a second vocabulary for one thing.

**The frames are progress notifications on a held-open call**, exactly as a
run's events are (`slife.plugins.tui.server._push` is the same arrangement from
the other direction).  Nothing here knows about FastMCP, a transport, or a
queue; it is the bytes and their meaning.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from slife.libs.agent import plan
from slife.libs.agent.events import RunEvent
from slife.libs.agent.events import decode as decode_event
from slife.libs.agent.events import encode as encode_event


@dataclass(frozen=True)
class Snapshot:
    """The stored message rows a conversation is made of, sent once and first.

    `messages` is the shape `slife.plugins.agent.core.transcript` returns — the
    same list a window draws when it opens — so a watcher and a restarted
    window cannot show different histories for one conversation.

    `plan` is the conversation's current plan for the same reason: a plan is
    read with the history (`slife.libs.agent.plan`), and a watcher that opened
    beside a window must start from the same list, or the two screens would
    describe one conversation two ways.  Empty is a real answer — no plan — and
    a plan this build cannot read is a frame this decoder drops, like every
    other line it has no word for.
    """

    messages: list[dict[str, Any]]
    plan: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class RunStarted:
    """A run began, with the message that opened it.

    Carried because a watcher did not send the message: the words are the
    caller's, and the channel is where they arrived.  Empty for a run whose
    caller named no channel, which is the same spelling `Pending` uses.
    """

    text: str
    channel: str = ""


@dataclass(frozen=True)
class TaskBrief:
    """What opened an agent task's run, for the screen watching it.

    A task is one run of the agent's own, run on a description — it has no
    incoming message and no stored conversation to read first.  The description
    is the whole of what it was given, and a watcher that did not see it would
    be reading an answer to a question nobody showed it.

    `status` is the task's state when the frame was built (`running` while the
    watch opens).  It is a string because this frame crosses the wire: a reader
    that does not know a status still has words to show rather than a word this
    build invented.
    """

    name: str
    description: str
    status: str = ""


#: The frame that opens a run for a watcher: the message for a conversation,
#: the description for an agent task.
StartFrame = RunStarted | TaskBrief


@dataclass(frozen=True)
class Closed:
    """The conversation stopped being watchable, and this is the last frame.

    `reason` is the server's sentence, written for a person to read; a window
    that has its own wording for the known cases may ignore it, and one that
    does not has something to draw rather than a stream that simply stopped.
    """

    reason: str = ""


#: Everything that can travel on a watch stream.  The run events are the loop's
#: own vocabulary, not new variants: the four above are the frames a watcher
#: needs *around* a run, and adding them to `RunEvent` would make every other
#: observer of a run answer for words it never sees.
WatchItem = Snapshot | RunStarted | TaskBrief | Closed | RunEvent

#: The control frames' tags.  They are `t` values on the wire, like a run
#: event's, and they are deliberately words no run event uses.
SNAPSHOT = "snapshot"
RUN_STARTED = "run_start"
TASK_BRIEF = "task_brief"
CLOSED = "closed"


def encode(item: WatchItem) -> str:
    """Encode one watch item for a progress notification's `message` field.

    Same convention as `slife.libs.agent.events.encode`: compact JSON,
    `ensure_ascii=True`, because the payload crosses a UTF-8 boundary but the
    same string can reach a console whose codepage is not UTF-8.
    """
    if isinstance(item, Snapshot):
        return json.dumps(
            {"t": SNAPSHOT, "messages": item.messages, "plan": item.plan},
            ensure_ascii=True,
            separators=(",", ":"),
        )
    if isinstance(item, RunStarted):
        return json.dumps(
            {"t": RUN_STARTED, "d": item.text, "c": item.channel},
            ensure_ascii=True,
            separators=(",", ":"),
        )
    if isinstance(item, TaskBrief):
        return json.dumps(
            {
                "t": TASK_BRIEF,
                "n": item.name,
                "d": item.description,
                "s": item.status,
            },
            ensure_ascii=True,
            separators=(",", ":"),
        )
    if isinstance(item, Closed):
        return json.dumps(
            {"t": CLOSED, "d": item.reason},
            ensure_ascii=True,
            separators=(",", ":"),
        )
    # Everything left is a run event; the branches above have narrowed the
    # union for the checker as well as for a reader.
    return encode_event(item)


def decode(message: str) -> WatchItem | None:
    """Decode a progress notification's `message`, or None if it is not ours.

    None rather than an exception, for `slife.libs.agent.events.decode`'s reason:
    a notification this build has no word for is a line not read, and the caller
    is a display that should stay up rather than a run that should die.  A
    control frame whose payload is damaged is such a line — read as absent, not
    guessed at, which is `SDD Appendix C's rule for a value that cannot be
    read.
    """
    try:
        payload = json.loads(message)
    except (json.JSONDecodeError, TypeError):
        return None

    if isinstance(payload, dict):
        kind = payload.get("t")
        if kind == SNAPSHOT:
            messages = payload.get("messages")
            raw_plan = payload.get("plan")
            if isinstance(messages, list) and isinstance(raw_plan, list):
                try:
                    items = plan.from_wire(raw_plan, where="the snapshot's plan")
                except plan.PlanError:
                    return None
                return Snapshot(messages, items)
            return None
        if kind == RUN_STARTED:
            text = payload.get("d")
            channel = payload.get("c")
            if isinstance(text, str) and isinstance(channel, str):
                return RunStarted(text, channel)
            return None
        if kind == TASK_BRIEF:
            name = payload.get("n")
            description = payload.get("d")
            status = payload.get("s")
            if (
                isinstance(name, str)
                and isinstance(description, str)
                and isinstance(status, str)
            ):
                return TaskBrief(name, description, status)
            return None
        if kind == CLOSED:
            reason = payload.get("d")
            if isinstance(reason, str):
                return Closed(reason)
            return None
    return decode_event(message)
