"""The `keep_head_tail_dump` tool-result kind: keep both ends, omit the middle."""

from __future__ import annotations

from dataclasses import dataclass, field

from slife2.libs.tool_result.kinds.keep_head_tail_dump import fit
from slife2.libs.tool_result.kinds.keep_head_tail_dump.settings import (
    KeepHeadTailDumpSettings,
)


@dataclass(frozen=True)
class KeepHeadTailDumpPolicy:
    """The head-and-tail tool-result kind: keep both ends, omit the middle.

    The same bound, dump and `[DUMP:…]` address as `keep_head_dump`; the
    conversation's bytes are split between the output's head and tail, and a
    bracketed sentence says how many characters were omitted between them.
    """

    name: str = "keep_head_tail_dump"
    settings: KeepHeadTailDumpSettings = field(default_factory=KeepHeadTailDumpSettings)

    @property
    def kind(self) -> str:
        return "keep_head_tail_dump"

    def fit(self, *, call: str, text: str, where: str, size: int, budget: int) -> str:
        return fit.head_tail(
            call=call, text=text, where=where, size=size, budget=budget
        )


#: Production's shipped `tool_result` definition (the head and tail).
KEEP_HEAD_TAIL_DUMP = KeepHeadTailDumpPolicy()
