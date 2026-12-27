"""The `tool_schema.tool_load` kinds, by name, and the builder a definition goes through.

**A kind is code; a definition is config.**  `context.yaml` names a kind and its
settings; this module is the one place a kind's name becomes an implementation.
Each kind is lazy: the import happens when a definition selects it, so a home
running `autoload_unload` never imports another kind's package and a kind that
is not registered is refused by name, with the known ones listed.

One kind lives in one package under `kinds/`: its policy class, its settings
class and definition fields.  Shared code imports this registry and the
contract (`contract.py`), never a kind package directly.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from slife2.libs.host.section import Field
from slife2.libs.tool_load.contract import ToolLoadPolicy, ToolLoadSettings


@dataclass(frozen=True)
class KindSpec:
    """What one kind gives the config surface: its settings, fields and builder."""

    kind: str
    #: The settings dataclass — called with no arguments, its defaults.
    settings: Callable[[], ToolLoadSettings]
    #: The fields a definition of this kind may write.
    fields: tuple[Field, ...]
    build: Callable[[str, Any], ToolLoadPolicy]


def _autoload_unload() -> KindSpec:
    """The shipped kind: autoload names, then unload past the cap."""
    from slife2.libs.tool_load.kinds.autoload_unload import AutoloadUnloadPolicy
    from slife2.libs.tool_load.kinds.autoload_unload.settings import (
        FIELDS,
        AutoloadUnloadSettings,
    )

    return KindSpec(
        kind="autoload_unload",
        settings=AutoloadUnloadSettings,
        fields=FIELDS,
        build=lambda name, settings: AutoloadUnloadPolicy(name=name, settings=settings),
    )


_KINDS: dict[str, Callable[[], KindSpec]] = {
    "autoload_unload": _autoload_unload,
}

#: The kind the surface ships with, and its definition name in the shipped file.
SHIPPED_TOOL_LOAD_KIND = "autoload_unload"
SHIPPED_TOOL_LOAD_NAME = "default"


def tool_load_policy_kinds() -> tuple[str, ...]:
    """The registered `tool_load` kinds, sorted — what an unknown kind is refused with."""
    return tuple(sorted(_KINDS))


def kind_spec(kind: str) -> KindSpec:
    """The registered kind *kind*; an unknown one is refused with the known ones."""
    loader = _KINDS.get(kind)
    if loader is None:
        known = ", ".join(tool_load_policy_kinds())
        raise ValueError(
            f"tool_schema.tool_load: unknown policy kind {kind!r}; known kinds: {known}"
        )
    return loader()


def build_tool_load_policy(
    name: str, kind: str, settings: ToolLoadSettings
) -> ToolLoadPolicy:
    """One named `tool_schema.tool_load` policy definition."""
    return kind_spec(kind).build(name, settings)


def shipped_tool_load_policy(autoload: tuple[str, ...] | None = None) -> ToolLoadPolicy:
    """The surface's shipped definition, for the in-memory base a config with no file gets.

    *autoload* overrides the definition's list — the in-memory base defaults it
    to the required set of the selected `messages.live_context` policy.
    """
    spec = kind_spec(SHIPPED_TOOL_LOAD_KIND)
    settings: Any = spec.settings()
    if autoload is not None:
        settings = replace(settings, autoload=autoload)
    return spec.build(SHIPPED_TOOL_LOAD_NAME, settings)
