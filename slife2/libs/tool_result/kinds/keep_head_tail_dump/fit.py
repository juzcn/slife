"""The `keep_head_tail_dump` kind's fitting rule: both ends, the address and the dump.

**Nothing here decides whether an output is the right length** — that is the
tool designer's business.  Over the bound the whole output is the cabinet's
file and the conversation carries the largest prefix and suffix that leave room
for the `[DUMP:…]` address, with a bracketed line naming the characters omitted
between them.  The model reads the rest with `dump_read` or `dump_grep`.
"""

from __future__ import annotations

from slife2.libs.harness.dumps import READ_BACK, address, text_size
from slife2.libs.store.index import storable


def head_tail(*, call: str, text: str, where: str, size: int, budget: int) -> str:
    """The head and the tail of one output, with the path of the whole.

    The same window as `keep_head_dump`'s, split between the two ends: the
    largest prefix and the largest suffix whose UTF-8 bytes fit, each in half of
    what the address leaves, with a bracketed line in the middle saying how many
    characters were omitted.  The head and the tail are the output's own words
    — exact slices, nothing rewritten — and the sentence names both lengths, so
    the tail's character offset is `total - tail`.  The tail is capped at the
    characters the head left, so the two slices never overlap.  The whole
    output is the dump the marker names, as for the head-only fit.

    **Why the address is measured at its widest.**  The sentence states three
    counts whose decimal digits vary with the lengths kept; sizing the address
    at `0/0/total` could undercount when `head` and `tail` both gain a digit.
    So the overhead is measured with every count at `total_chars`'s digit
    width, an upper bound on any answer's address, and the remaining bytes are
    split evenly.  The answer then fits the budget by construction: two slices
    of at most half the room each, plus an address no wider than measured.
    """
    # The same file-units rule `keep_head_dump` states: the announced offsets
    # are the ones `dump_read(mode="char")` and `dump_read(mode="line")` use.
    text = storable(text)
    total_chars = len(text)
    head = address(call, size, where)

    def render(head_chars: int, tail_chars: int) -> str:
        omitted = total_chars - head_chars - tail_chars
        said = (
            f" Too large for the conversation: the first {head_chars} "
            f"characters and the last {tail_chars} characters of the output "
            f"text follow, with {omitted} characters omitted in the middle. "
            f"{READ_BACK}"
        )
        tail = text[total_chars - tail_chars :] if tail_chars else ""
        return (
            f"{head}{said}\n\n"
            f"{text[:head_chars]}\n"
            f"[... {omitted} characters omitted ...]\n"
            f"{tail}"
        )

    # The widest decimal any of the three counts can take: each is at most
    # `total_chars`, so no answer's address exceeds this frame.
    widest = 10 ** len(str(total_chars)) - 1
    frame = (
        f"{head}"
        f" Too large for the conversation: the first {widest} characters and "
        f"the last {widest} characters of the output text follow, with "
        f"{widest} characters omitted in the middle. {READ_BACK}\n\n\n"
        f"[... {widest} characters omitted ...]\n"
    )
    room = budget - text_size(frame)
    if room < 0:
        raise ValueError(
            f"a `messages.tool_result.bytes` window of {budget} cannot hold the "
            f"window's own address ({text_size(frame)} bytes), so the output "
            f"could not be read back — raise it"
        )
    share = room // 2

    def longest(*, from_end: bool, chars: int) -> int:
        # Every character is at least one UTF-8 byte, so `share` is a safe
        # character bound and every probe slices at most `share` characters of
        # the end being fitted — never the whole output.  *chars* caps the
        # slice further so the two ends can never overlap.
        low, high = 0, min(chars, share)
        while low < high:
            middle = (low + high + 1) // 2
            piece = text[total_chars - middle :] if from_end else text[:middle]
            if text_size(piece) <= share:
                low = middle
            else:
                high = middle - 1
        return low

    head_chars = longest(from_end=False, chars=total_chars)
    tail_chars = longest(from_end=True, chars=total_chars - head_chars)
    return render(head_chars, tail_chars)
