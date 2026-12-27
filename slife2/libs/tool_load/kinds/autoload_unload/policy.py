"""The `autoload_unload` tool-load kind: autoload names, then unload past the cap."""

from __future__ import annotations

from dataclasses import dataclass, field

from slife2.libs.tool_load.contract import ToolLoadTool
from slife2.libs.tool_load.kinds.autoload_unload import tools as load_tools
from slife2.libs.tool_load.kinds.autoload_unload.settings import (
    AutoloadUnloadSettings,
)


@dataclass(frozen=True)
class AutoloadUnloadPolicy:
    """The shipped tool-load kind: autoload names, then unload past the cap.

    A tool starts loaded when its name is in `autoload`; past `threshold` the
    least recently used are evicted by a load, and `func_tool_unload` is the
    model's own unload.  The names in `autoload` are neither evicted nor
    unloadable.
    """

    name: str = "default"
    settings: AutoloadUnloadSettings = field(default_factory=AutoloadUnloadSettings)

    @property
    def kind(self) -> str:
        return "autoload_unload"

    def tools(self) -> tuple[ToolLoadTool, ...]:
        return load_tools.TOOLS


#: Production's shipped `tool_load` definition.
AUTOLOAD_UNLOAD = AutoloadUnloadPolicy()
