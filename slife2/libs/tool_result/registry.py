"""The `messages.tool_result` kinds, by name, and the builder a definition goes through.

**A kind is code; a definition is config.**  `context.yaml` names a kind and its
settings; this module is the one place a kind's name becomes an implementation.
Each kind is lazy: the import happens when a definition selects it, so a home
running `keep_head_tail_dump` never imports another kind's package and a kind
that is not registered is refused by name, with the known ones listed.

One kind lives in one package under `kinds/`: its policy class, its fitting
rule, its settings class and definition fields.  Shared code imports this
registry and the contract (`contract.py`), never a kind package directly.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from slife2.libs.host.section import Field
from slife2.libs.tool_result.contract import ToolResultPolicy, ToolResultSettings


@dataclass(frozen=True)
class KindSpec:
    """What one kind gives the config surface: its settings, fields and builder."""

    kind: str
    #: The settings dataclass — called with no arguments, its defaults.
    settings: Callable[[], ToolResultSettings]
    #: The fields a definition of this kind may write.
    fields: tuple[Field, ...]
    build: Callable[[str, Any], ToolResultPolicy]


def _keep_head_dump() -> KindSpec:
    """The head-only kind: keep the head, truncate, dump the whole."""
    from slife2.libs.tool_result.kinds.keep_head_dump import KeepHeadDumpPolicy
    from slife2.libs.tool_result.kinds.keep_head_dump.settings import (
        FIELDS,
        KeepHeadDumpSettings,
    )

    return KindSpec(
        kind="keep_head_dump",
        settings=KeepHeadDumpSettings,
        fields=FIELDS,
        build=lambda name, settings: KeepHeadDumpPolicy(name=name, settings=settings),
    )


def _keep_head_tail_dump() -> KindSpec:
    """The head-and-tail kind: keep both ends, omit the middle."""
    from slife2.libs.tool_result.kinds.keep_head_tail_dump import (
        KeepHeadTailDumpPolicy,
    )
    from slife2.libs.tool_result.kinds.keep_head_tail_dump.settings import (
        FIELDS,
        KeepHeadTailDumpSettings,
    )

    return KindSpec(
        kind="keep_head_tail_dump",
        settings=KeepHeadTailDumpSettings,
        fields=FIELDS,
        build=lambda name, settings: KeepHeadTailDumpPolicy(
            name=name, settings=settings
        ),
    )


_KINDS: dict[str, Callable[[], KindSpec]] = {
    "keep_head_dump": _keep_head_dump,
    "keep_head_tail_dump": _keep_head_tail_dump,
}

#: The kind the surface ships with, and the two definitions the shipped file carries.
SHIPPED_TOOL_RESULT_KIND = "keep_head_tail_dump"
SHIPPED_TOOL_RESULT_KINDS = ("keep_head_dump", "keep_head_tail_dump")


def tool_result_policy_kinds() -> tuple[str, ...]:
    """The registered `tool_result` kinds, sorted — what an unknown kind is refused with."""
    return tuple(sorted(_KINDS))


def kind_spec(kind: str) -> KindSpec:
    """The registered kind *kind*; an unknown one is refused with the known ones."""
    loader = _KINDS.get(kind)
    if loader is None:
        known = ", ".join(tool_result_policy_kinds())
        raise ValueError(
            f"messages.tool_result: unknown policy kind {kind!r}; known kinds: {known}"
        )
    return loader()


def build_tool_result_policy(
    name: str, kind: str, settings: ToolResultSettings
) -> ToolResultPolicy:
    """One named `messages.tool_result` policy definition."""
    return kind_spec(kind).build(name, settings)


def shipped_tool_result_policies() -> tuple[ToolResultPolicy, ...]:
    """The surface's shipped definitions, for the in-memory base a config with no file gets."""
    built: list[ToolResultPolicy] = []
    for kind in SHIPPED_TOOL_RESULT_KINDS:
        spec = kind_spec(kind)
        built.append(spec.build(spec.kind, spec.settings()))
    return tuple(built)
