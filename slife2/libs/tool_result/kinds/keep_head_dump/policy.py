"""The `keep_head_dump` tool-result kind: keep the head, truncate, dump the whole."""

from __future__ import annotations

from dataclasses import dataclass, field

from slife2.libs.tool_result.kinds.keep_head_dump import fit
from slife2.libs.tool_result.kinds.keep_head_dump.settings import (
    KeepHeadDumpSettings,
)


@dataclass(frozen=True)
class KeepHeadDumpPolicy:
    """The shipped tool-result kind: keep the head, truncate, dump the whole.

    An output over `bytes` is dumped whole to the cabinet and the conversation
    carries its head plus the `[DUMP:…]` address (`slife2.libs.harness.dumps`).
    """

    name: str = "keep_head_dump"
    settings: KeepHeadDumpSettings = field(default_factory=KeepHeadDumpSettings)

    @property
    def kind(self) -> str:
        return "keep_head_dump"

    def fit(self, *, call: str, text: str, where: str, size: int, budget: int) -> str:
        return fit.window(call=call, text=text, where=where, size=size, budget=budget)


#: The head-only `tool_result` definition, kept selectable beside the shipped one.
KEEP_HEAD_DUMP = KeepHeadDumpPolicy()
