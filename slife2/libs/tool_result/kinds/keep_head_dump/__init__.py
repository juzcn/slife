"""The `keep_head_dump` tool-result kind: keep the head, truncate, dump the whole."""

from __future__ import annotations

from slife2.libs.tool_result.kinds.keep_head_dump.policy import (
    KEEP_HEAD_DUMP,
    KeepHeadDumpPolicy,
)
from slife2.libs.tool_result.kinds.keep_head_dump.settings import KeepHeadDumpSettings

__all__ = ["KEEP_HEAD_DUMP", "KeepHeadDumpPolicy", "KeepHeadDumpSettings"]
