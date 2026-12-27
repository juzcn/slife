"""The address of a dumped tool result, and the shared measure of its window.

**What this is for.**  A tool can return more text than a conversation can
carry, and that text is then carried by *every* request the conversation makes
afterwards.  Nothing here decides whether an output is the right length — that
is the tool designer's business — so the whole of it is kept (a `dump`, in the
cabinet) and what the conversation gets is a **window** of it, fitted to
`messages.tool_result.bytes` by the selected policy, and an address: the
`[DUMP:…]` marker names the call, the file's size and its path, and the model
reads the rest with `dump_read` or finds a part of it with `dump_grep`.

**The two fits are their surface's kinds.**  `window` keeps the largest prefix
of the output (`keep_head_dump`) and `head_tail` keeps the largest prefix and
suffix, omitting the middle (`keep_head_tail_dump`); each lives in its kind's
package under `slife2.libs.tool_result.kinds`.  What is shared here is the
address both write and the byte measure both count in.

**The bound is bytes, not tokens.**  This is a size cap on one result, not a
token accounting of the conversation; the recall's `ceiling` is the token guard.
Bytes need no vocabulary and cost one expression to measure, and a UTF-8 byte
tracks text volume across scripts better than a character does.

**Why a fixed window and not a selection.**  Choosing the *interesting* lines
is what a model call used to do here.  It was expensive — every shortened
result paid a second model call carrying the result and the conversation — and
it was unreliable in the way that matters: its input could itself be the whole
output, so the step meant to protect the context could overflow it.  A
truncation is a fixed rule with a fixed cost, and the model can undo it by
reading the file.  The window is also what tells a model what kind of output it
is: text, JSON, a log, or bytes that are not text at all.  A model that sees
the latter has no reason to read on, and if it does, the readers are bounded.

**The address is the tool call id**, which both sides already carry: the
conversation's own tool message holds it and the cabinet's dump is keyed by it.
Nothing has to be invented or kept in step.

Every turn with a cabinet gets the dump — the agent's own and an agent task's
alike, because a task stands in for the conversation that started it and its
cabinet is that conversation's.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from slife2.libs.turn.messages import ToolCall

#: How the harness fits one tool result into a conversation: the call it came
#: from and the text the tool answered with.  **A callback rather than a
#: method**, for the reason `approve` and `deliver` are: the loop does not know
#: which cabinet holds the dump.  A loop with no callback passes the result
#: through unchanged, which is its answer to "nobody said otherwise".
Compress = Callable[[ToolCall, str], Awaitable[str]]

#: The harness's own annotation.  **A name in capitals is the harness's**, by the
#: convention SDD §5.5 states and `[TURN:{…}]` wears — nothing reads the
#: case, and what the capitals are for is a reader telling an annotation from
#: something somebody said.  Nothing goes inside the brackets but the payload,
#: because the payload is the part a model copies out.
MARKER = "[DUMP:"
MARKER_END = "]"


def text_size(text: str) -> int:
    """`text`'s size as the model receives it, in UTF-8 bytes.

    `backslashreplace` is the same rule `as_tool_text` applies: a lone surrogate
    cannot be encoded at all, and it travels as the `\\uXXXX` escape it would
    have been.  The measure and the message therefore count the same bytes.
    """
    return len(text.encode("utf-8", "backslashreplace"))


#: The sentence that names the readers, shared by both fits.
READ_BACK = (
    "The whole output is saved at the file path in the marker; read it with "
    "`dump_read` (mode line or char) or find text with `dump_grep`."
)


def address(call: str, size: int, where: str) -> str:
    """The `[DUMP:{"call": …, "bytes": …, "file": …}]` address of one output."""
    return (
        f"{MARKER}"
        f"{json.dumps({'call': call, 'bytes': size, 'file': where}, ensure_ascii=False, separators=(',', ':'))}"
        f"{MARKER_END}"
    )
