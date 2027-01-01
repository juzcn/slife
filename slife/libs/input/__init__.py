"""The `input` surface: how channel inputs and answers enter the messages.

The surface's policies are the strategies for folding (or not folding) the
conversation's ingress: `as_tool_pairs` writes every input and answer as a
harness tool pair with `user.j2` as the only user message, and `basic` folds
nothing — channel inputs are `user` messages and answers are plain assistant
messages.  Shared code imports this package's contract and registry, never a
kind package directly.
"""

from __future__ import annotations

from slife.libs.input.contract import InputPolicy
from slife.libs.input.registry import (
    SHIPPED_INPUT_KIND,
    build_input_policy,
    input_policy_kinds,
    kind_spec,
    shipped_input_policy,
)

__all__ = [
    "SHIPPED_INPUT_KIND",
    "InputPolicy",
    "build_input_policy",
    "input_policy_kinds",
    "kind_spec",
    "shipped_input_policy",
]
