"""The `as_tool_pairs` input kind: channel inputs and answers as harness pairs."""

from __future__ import annotations

from slife.libs.input.kinds.as_tool_pairs.policy import (
    AS_TOOL_PAIRS,
    AsToolPairsPolicy,
)
from slife.libs.input.kinds.as_tool_pairs.settings import AsToolPairsSettings

__all__ = ["AS_TOOL_PAIRS", "AsToolPairsPolicy", "AsToolPairsSettings"]
