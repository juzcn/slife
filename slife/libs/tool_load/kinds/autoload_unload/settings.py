"""The `autoload_unload` kind's settings: what one of its definitions may write.

The kind's own definition fields (a name another kind also writes is that
kind's own, not a shared parameter).
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.host.section import (
    Field,
    SectionError,
    bound,
    read_int,
    read_list,
)
from slife.libs.tool_load.contract import DEFAULT_TOOL_LOAD, REQUIRED_AUTOLOAD


def _autoload_names_are_entered(names: tuple[str, ...], where: str) -> None:
    """A tool name in the autoload list cannot be blank."""
    if any(not name.strip() for name in names):
        raise SectionError(f"{where}: a tool name cannot be blank")


@dataclass(frozen=True)
class AutoloadUnloadSettings:
    """The `tool_schema.tool_load` policy's parameters.

    **A cap, because the list goes out with every request.**  The tools the model
    has loaded are re-sent on every model call, so an unbounded loaded set is an
    unbounded prompt — and the thing that makes the bound bearable is that being
    evicted costs a `tool_search` and a `func_tool_load`, not a capability.

    **`autoload` is the list that starts loaded and is never evicted.**  It is a
    list of *tool names*, as the model calls them (`message_read`, or
    `serper__search` for somebody else's server).  Everything not named here is
    discoverable by `tool_search` and callable once found, and is a candidate for
    the budget.  Taking a name off the list does not unload it: the loaded set
    is the model's once the list has seeded it.

    The names in `REQUIRED_AUTOLOAD` must be present in a written list: a
    configuration that leaves one out fails the start rather than quietly
    producing a model that cannot manage its own list.  The selected
    `messages.live_context` policy's own tools are added by the config loader
    from the policy; the operator's own entries are added to the working set
    the shipped `context.yaml` names every session.
    """

    threshold: int = DEFAULT_TOOL_LOAD
    autoload: tuple[str, ...] = REQUIRED_AUTOLOAD


#: The fields an `autoload_unload` definition may write.
FIELDS: tuple[Field, ...] = (
    Field(
        "threshold",
        read_int,
        # A threshold of zero is a tool list that is always empty, which is not
        # a configuration to accept quietly: the model would have `tool_search`
        # and no way to keep what it found.
        check=bound(
            lambda count: count >= 1,
            "{value} would evict every tool the model loads, leaving it a "
            "search it cannot keep",
        ),
    ),
    Field("autoload", read_list, check=_autoload_names_are_entered),
)
