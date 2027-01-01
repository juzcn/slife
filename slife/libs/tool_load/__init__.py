"""The `tool_schema.tool_load` surface: the policy contract and the registry of kinds.

**One kind, one library package.**  A kind lives under `kinds/<kind>/` and owns
its settings class, its definition fields and its policy class.  Shared code
imports this package — the contract (`contract.py`) and the registry
(`registry.py`) — never a kind package directly; one kind never imports another.
The registry imports a kind lazily, only when a `context.yaml` definition
selects it.
"""

from __future__ import annotations

from slife.libs.tool_load.contract import (
    DEFAULT_TOOL_LOAD,
    REQUIRED_AUTOLOAD,
    ToolLoadPolicy,
    ToolLoadSettings,
    ToolLoadTool,
    nonblank_tool_names,
    required_autoload,
)
from slife.libs.tool_load.registry import (
    SHIPPED_TOOL_LOAD_KIND,
    SHIPPED_TOOL_LOAD_NAME,
    build_tool_load_policy,
    kind_spec,
    shipped_tool_load_policy,
    tool_load_policy_kinds,
)

__all__ = [
    "DEFAULT_TOOL_LOAD",
    "REQUIRED_AUTOLOAD",
    "SHIPPED_TOOL_LOAD_KIND",
    "SHIPPED_TOOL_LOAD_NAME",
    "ToolLoadPolicy",
    "ToolLoadSettings",
    "ToolLoadTool",
    "build_tool_load_policy",
    "kind_spec",
    "nonblank_tool_names",
    "required_autoload",
    "shipped_tool_load_policy",
    "tool_load_policy_kinds",
]
