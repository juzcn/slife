"""The `keep_head_tail_dump` tool-result kind: keep both ends, omit the middle."""

from __future__ import annotations

from slife2.libs.tool_result.kinds.keep_head_tail_dump.policy import (
    KEEP_HEAD_TAIL_DUMP,
    KeepHeadTailDumpPolicy,
)
from slife2.libs.tool_result.kinds.keep_head_tail_dump.settings import (
    KeepHeadTailDumpSettings,
)

__all__ = [
    "KEEP_HEAD_TAIL_DUMP",
    "KeepHeadTailDumpPolicy",
    "KeepHeadTailDumpSettings",
]
