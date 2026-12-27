"""The `messages.tool_result` surface: the policy contract and the registry of kinds.

**One kind, one library package.**  A kind lives under `kinds/<kind>/` and owns
its fitting rule, its settings class, its definition fields and its policy
class.  Shared code imports this package — the contract (`contract.py`) and the
registry (`registry.py`) — never a kind package directly; one kind never imports
another.  The registry imports a kind lazily, only when a `context.yaml`
definition selects it.
"""

from __future__ import annotations

from slife2.libs.tool_result.contract import (
    DEFAULT_TOOL_RESULT_BYTES,
    MIN_TOOL_RESULT_BYTES,
    ToolResultPolicy,
    ToolResultSettings,
)
from slife2.libs.tool_result.registry import (
    SHIPPED_TOOL_RESULT_KIND,
    SHIPPED_TOOL_RESULT_KINDS,
    build_tool_result_policy,
    kind_spec,
    shipped_tool_result_policies,
    tool_result_policy_kinds,
)

__all__ = [
    "DEFAULT_TOOL_RESULT_BYTES",
    "MIN_TOOL_RESULT_BYTES",
    "SHIPPED_TOOL_RESULT_KIND",
    "SHIPPED_TOOL_RESULT_KINDS",
    "ToolResultPolicy",
    "ToolResultSettings",
    "build_tool_result_policy",
    "kind_spec",
    "shipped_tool_result_policies",
    "tool_result_policy_kinds",
]
