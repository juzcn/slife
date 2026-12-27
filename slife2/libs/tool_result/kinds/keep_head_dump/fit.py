"""The `keep_head_dump` kind's fitting rule: the head, the address and the dump.

**Nothing here decides whether an output is the right length** — that is the
tool designer's business.  Over the bound the whole output is the cabinet's
file and the conversation carries the largest prefix that leaves room for the
`[DUMP:…]` address and the sentence that names the readers.  The model reads
the rest with `dump_read` or `dump_grep`.
"""

from __future__ import annotations

from slife2.libs.harness.dumps import READ_BACK, address, text_size
from slife2.libs.store.index import storable


def window(*, call: str, text: str, where: str, size: int, budget: int) -> str:
    """The head of one output, with the path of the whole.

    The marker is `[DUMP:{"call": …, "bytes": …, "file": …}]` and the sentence
    after it says how much was cut and which tools read the rest.  The path is
    the file the cabinet wrote, **relative to the agent's data directory** (the
    working directory its own tools run in), so a marker stays true when the
    home is moved, and a reader can open it or pass it to another tool.
    **The whole answer is measured against the budget and the head is what
    gives way**: the marker and the sentence are the address, and an answer
    whose marker was clipped is a conversation that has given up the bound
    *and* broken the address while looking like success.  A budget too small to
    hold the address is therefore a failure, not a shorter window.

    **Nothing in the marker is counted.**  `bytes` is the size of the file the
    cabinet wrote, read with one `stat`; a character count would be O(1) but is
    not needed to read the file, and a line count would mean scanning the whole
    output — work the marker does not need.  So the marker carries no counts:
    the head length says where this window stops, and `dump_read` answers how
    many lines and characters there are when a model asks to read them.
    """
    # **The head is measured in the units the file holds.**  The cabinet writes
    # `storable(body)`, and a surrogate pair is two code units in the raw string
    # but one character in the file — so slicing before the normalization made
    # the announced "first N characters" name a different offset than
    # `dump_read(mode="char")` uses, and an odd cut could leave half a pair.
    text = storable(text)
    total_chars = len(text)
    head = address(call, size, where)

    def render(shown: int) -> str:
        said = (
            f" Too large for the conversation: the first {shown} characters of "
            f"the output text follow. {READ_BACK}"
        )
        body = text[:shown]
        return f"{head}{said}" + (f"\n\n{body}" if body else "")

    if text_size(render(0)) > budget:
        raise ValueError(
            f"a `messages.tool_result.bytes` window of {budget} cannot hold the "
            f"window's own address ({text_size(render(0))} bytes), so the "
            f"output could not be read back — raise it"
        )
    # A byte budget bounds the character count too (every character is at least
    # one byte), so `budget` is a safe upper bound for the search; every probe
    # is a slice of the head, never the whole output.
    low, high = 0, min(total_chars, budget)
    while low < high:
        middle = (low + high + 1) // 2
        if text_size(render(middle)) <= budget:
            low = middle
        else:
            high = middle - 1
    return render(low)
