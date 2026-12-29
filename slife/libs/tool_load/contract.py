"""The `tool_schema.tool_load` contract: the policy seam a kind implements.

**One kind, one library package.**  The surface's selected policy is a value
from `slife.libs.tool_load.registry`; a kind lives in its own package under
`kinds/` and owns its settings class, its definition fields and its policy
class.  Shared code imports this module and the registry, never a kind package.

**The policy owns the loaded set's autoload and unload.**  `autoload` names the
tools that start loaded and are never evicted or unloadable; past `threshold`
the least recently used are evicted by a load, and `func_tool_unload` is the
model's own unload.  The kind owns its load/unload tool descriptors
(`ToolLoadPolicy.tools()`); the hub's `tool_search` and `tool_list` are its
fixed discovery tools, not a kind's own.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from slife.libs.live_context.contract import MessagesPolicy

#: How many function tools the model's list may hold before the least recently
#: used are evicted.  The number came from watching a real tool set; nothing
#: about slife is a reason to differ.
DEFAULT_TOOL_LOAD = 100

#: How many names one `func_tool_load` call may carry.  Each name is its own
#: catalogue write and embedding call — the loop is a `for` over a hop rather
#: than a batch — and a load past the configured budget evicts the least
#: recently used tools, so one call asks for the names it needs now.
MAX_LOAD_NAMES = 50

#: The tools every configuration starts with in the model's list, **and the one
#: part of `tool_schema.tool_load.autoload` that is not the operator's choice**.
#: The selected `messages.live_context` policy adds its own required tools on
#: top (`required_autoload`, `MessagesPolicy.required_tools()`).
#:
#: Each is here because something *else* refers to it by name, or because a model
#: without it cannot reach what it can see — so a list without one would not be
#: a smaller list, it would be a broken one:
#:
#: * `tool_search` and `func_tool_load` are how a model reaches anything that is
#:   not already in front of it.  A model that has quietly lost them has no way
#:   to find the rest, which is the failure SDD §7.1 is built around.
#: * `tool_list` is the other way to reach the rest: what is installed, in
#:   pages, with no words needed.
#: * `func_tool_unload` is the model's own way to take tools out of its list.
#: * `_check_new_input` and `_check_new_answer` are written into conversations
#:   as tool pairs — a request that omitted them is a 400 the model could not
#:   have avoided.
#: * `skill_use` reads the playbooks every session is meant to reach for.
#: * `check_async` and `cancel_async` are the only tools that can use the task id
#:   an `_async` call returns.
#: * `context_usage` is the only read of how full the run's view is.
#:
#: **Spelled here rather than imported from the skills plugin**, because this
#: module is a library and `slife.plugins.skills.playbooks` is a plugin.  The
#: two spellings are held together by `tests/libs/host/test_config.py`; the hub
#: reads the list itself from the store (`ToolStore.autoload`), and refuses an
#: unload of any name on it, so the tools that start loaded, the tools the
#: budget may not evict and the tools the model may not unload are one list.
REQUIRED_AUTOLOAD: tuple[str, ...] = (
    "tool_search",
    "tool_list",
    "func_tool_load",
    "func_tool_unload",
    "_check_new_input",
    "_check_new_answer",
    "context_usage",
    "skill_use",
    "check_async",
    "cancel_async",
)


def required_autoload(policy: MessagesPolicy) -> tuple[str, ...]:
    """The names `tool_schema.tool_load.autoload` holds for this policy.

    The base set every configuration needs, followed by the selected
    `messages.live_context` policy's own required tools.  The base set is the
    operator's to write (an omitted `autoload` defaults to all of this); the
    policy's own tools are added by the config loader from the selected
    policy, so `context.yaml` never names a kind's harness tools.
    """
    return (*REQUIRED_AUTOLOAD, *policy.required_tools())


class ToolLoadSettings(Protocol):
    """The settings attributes shared code reads from any `tool_load` policy."""

    @property
    def threshold(self) -> int: ...

    @property
    def autoload(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class ToolLoadTool:
    """One model tool a `tool_load` kind owns.

    `role` is what the hub does with the call — `"load"` or `"unload"` — and is
    the stable handle the hub dispatches on; `name`, `description` and
    `parameters` are the model's.  The tools that find and page the catalogue
    (`tool_search`, `tool_list`) are the hub's fixed set-level tools, not a
    kind's own.
    """

    role: str
    name: str
    description: str
    parameters: Mapping[str, Any]


class ToolLoadPolicy(Protocol):
    """What a `tool_schema.tool_load` policy carries: its name, kind, settings and tools."""

    @property
    def name(self) -> str:
        """The definition's name, as `tool_load.policy` spells it."""
        ...

    @property
    def kind(self) -> str:
        """The implementation's name, as `kind:` in a definition spells it."""
        ...

    @property
    def settings(self) -> ToolLoadSettings:
        """The definition's parameters."""
        ...

    def tools(self) -> tuple[ToolLoadTool, ...]:
        """The model tools this kind owns, by role (`load`, `unload`)."""
        ...
