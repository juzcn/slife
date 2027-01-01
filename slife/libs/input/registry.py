"""The `input` kinds, by name, and the builder a definition goes through.

**A kind is code; a definition is config.**  `context.yaml` names a kind and
its settings; this module is the one place a kind's name becomes an
implementation.  Each kind is lazy: the import happens when a definition
selects it, so a home that only runs one strategy never imports the other's
package and an unknown kind is refused by name, with the known ones listed.

One kind lives in one package under `kinds/`: its policy class, its settings
class and definition fields.  Shared code imports this registry and the contract
(`contract.py`), never a kind package directly.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from slife.libs.host.section import Field
from slife.libs.input.contract import InputPolicy


@dataclass(frozen=True)
class KindSpec:
    """What one kind gives the config surface: its settings, fields and builder."""

    kind: str
    #: The settings dataclass — called with no arguments, its defaults.
    settings: Callable[[], Any]
    #: The fields a definition of this kind may write.
    fields: tuple[Field, ...]
    build: Callable[[str, Any], InputPolicy]


def _basic() -> KindSpec:
    """The non-folding kind: inputs are user messages, answers are assistant."""
    from slife.libs.input.kinds.basic import BasicPolicy, BasicSettings
    from slife.libs.input.kinds.basic.settings import FIELDS

    return KindSpec(
        kind="basic",
        settings=BasicSettings,
        fields=FIELDS,
        build=lambda name, settings: BasicPolicy(name=name, settings=settings),
    )


def _as_tool_pairs() -> KindSpec:
    """The shipped kind: inputs and answers are harness tool pairs."""
    from slife.libs.input.kinds.as_tool_pairs import (
        AsToolPairsPolicy,
        AsToolPairsSettings,
    )
    from slife.libs.input.kinds.as_tool_pairs.settings import FIELDS

    return KindSpec(
        kind="as_tool_pairs",
        settings=AsToolPairsSettings,
        fields=FIELDS,
        build=lambda name, settings: AsToolPairsPolicy(name=name, settings=settings),
    )


_KINDS: dict[str, Callable[[], KindSpec]] = {
    "basic": _basic,
    "as_tool_pairs": _as_tool_pairs,
}

#: The kind the surface ships with.
SHIPPED_INPUT_KIND = "as_tool_pairs"


def input_policy_kinds() -> tuple[str, ...]:
    """The registered `input` kinds, sorted — what an unknown kind is refused with."""
    return tuple(sorted(_KINDS))


def kind_spec(kind: str) -> KindSpec:
    """The registered kind *kind*; an unknown one is refused with the known ones."""
    loader = _KINDS.get(kind)
    if loader is None:
        known = ", ".join(input_policy_kinds())
        raise ValueError(f"input: unknown policy kind {kind!r}; known kinds: {known}")
    return loader()


def build_input_policy(name: str, kind: str, settings: Any) -> InputPolicy:
    """One named `input` policy definition."""
    return kind_spec(kind).build(name, settings)


def shipped_input_policy() -> InputPolicy:
    """The surface's shipped definition, for the in-memory base a config with no file gets."""
    spec = kind_spec(SHIPPED_INPUT_KIND)
    return spec.build(SHIPPED_INPUT_KIND, spec.settings())
