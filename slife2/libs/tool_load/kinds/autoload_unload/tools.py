"""The `autoload_unload` kind's model tools: load and unload, with their descriptions.

**The kind owns its tools.**  The hub serves `func_tool_load` and
`func_tool_unload` from the selected policy's descriptors; the fixed
`tool_search` and `tool_list` tools belong to the hub, not to a kind.
"""

from __future__ import annotations

from typing import Any

from slife2.libs.tool_load.contract import MAX_LOAD_NAMES, ToolLoadTool
from slife2.libs.turn.tools import FUNC_TOOL_LOAD, FUNC_TOOL_UNLOAD

FUNC_TOOL_LOAD_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "names": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": MAX_LOAD_NAMES,
            "description": (
                "The tool names, as `tool_search` reports them: bare for "
                "slife2's own tools, '{server}__{tool}' for a server's. One or "
                "several."
            ),
        }
    },
    "required": ["names"],
}

#: What loading is *for*: it is what puts a tool in the list the model is
#: *shown*.  A name can be called without being loaded — routing looks it up in
#: the catalogue and never asks `load_status` (`Catalogue.route`).  Loading past
#: the cap evicts the least recently used tool(s) and names them in `unloaded`.
FUNC_TOOL_LOAD_DESCRIPTION = (
    "Put tools into the list you are shown before each request. A name from "
    "`tool_search` can be called without loading; loading is what keeps it in "
    "that list. Send at most "
    f"{MAX_LOAD_NAMES} names per call. The answer names what was `loaded`, "
    "what was `refused` (with a reason for each refusal), and what was "
    "`unloaded`. Loading past the configured list budget evicts the least "
    "recently used tool(s) and names them in `unloaded`."
)

FUNC_TOOL_UNLOAD_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "names": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": (
                "The tools to take out of your list, as `tool_search` reports "
                "them. One or several."
            ),
        }
    },
    "required": ["names"],
}

FUNC_TOOL_UNLOAD_DESCRIPTION = (
    "Take tools out of your list. Name the ones you are done with; a tool the "
    "list always starts with is refused. The answer names what went."
)

#: The kind's model tools, by role.
TOOLS: tuple[ToolLoadTool, ...] = (
    ToolLoadTool(
        role="load",
        name=FUNC_TOOL_LOAD,
        description=FUNC_TOOL_LOAD_DESCRIPTION,
        parameters=FUNC_TOOL_LOAD_PARAMETERS,
    ),
    ToolLoadTool(
        role="unload",
        name=FUNC_TOOL_UNLOAD,
        description=FUNC_TOOL_UNLOAD_DESCRIPTION,
        parameters=FUNC_TOOL_UNLOAD_PARAMETERS,
    ),
)
