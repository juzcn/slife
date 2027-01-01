"""The `messages.tool_result` contract: the policy seam a kind implements.

**One kind, one library package.**  The surface's selected policy is a value
from `slife.libs.tool_result.registry`; a kind lives in its own package under
`kinds/` and owns its settings class, its definition fields, its policy class
and its fitting rule.  Shared code imports this module and the registry, never
a kind package.

**The policy owns the fitting of an oversized result**: given the call's id,
the whole output, the dump's path and size, and the byte budget, it answers
what the conversation carries.  Both shipped kinds keep the address and the
dump; they differ only in which part of the output they keep inside the budget.

**This is a bound on what enters a context, and not a judgement about what a
tool returned.**  Whether an output is the right length is the tool designer's
business; what the harness owns is the context that has to carry it and the
whole of what was returned, and the two are answered separately — the whole is
kept where there is a cabinet (a dump) and over the bound the model is handed a
fixed window of it (its head, or its head and tail) with the call id that reads
the rest.  An agent task writes no dumps and records no messages, so its
over-size result is cut instead, with a marker that promises no file (§5.2.4).

There is deliberately no "off".  A window with no bound is the whole output,
which is the thing this exists to prevent.
"""

from __future__ import annotations

from typing import Protocol

from slife.libs.host.section import SectionError

#: How much of one tool result a model is handed, **in UTF-8 bytes**.  One
#: number for both sides: the harness spends it on the head it carries for a
#: result too large for the conversation, and the tools that hand text back —
#: the cabinet's readers and `dump_read`/`dump_grep` — cap themselves with it.
#: Two numbers would be two answers to "how much fits", and the failure is a
#: loop with this system's machinery at both ends.
#:
#: **A size bound, not a token accounting.**  The context rebuild's `ceiling` is
#: the token guard; this is the per-result cap that keeps one output from
#: carrying a conversation on its own.  Bytes are the unit because they need no
#: vocabulary, cost one expression to measure, and track text volume across
#: scripts (a CJK character is three bytes where an ASCII one is one).
DEFAULT_TOOL_RESULT_BYTES = 32_768

#: The smallest window that can hold the *address* and still show a head.  The
#: marker and the sentence that says where the rest is — about 400 bytes for a
#: long provider call id and the home-relative path — cannot give a model a
#: readable head below 2 KiB.
MIN_TOOL_RESULT_BYTES = 2_048


def migrated_to_bytes(value: object, where: str) -> object:
    """`tokens:` — the key's old name, with the sentence that says so."""
    raise SectionError(
        f"{where} is now `bytes` — the bound is a size, not a token budget; "
        f"32 KiB is 32768, or leave the key out"
    )


class ToolResultSettings(Protocol):
    """The settings attributes shared code reads from any `tool_result` policy."""

    @property
    def bytes(self) -> int: ...


class ToolResultPolicy(Protocol):
    """What a `messages.tool_result` policy carries: its name, kind and settings.

    The policy also owns the **fitting** of an oversized result: given the
    call's id, the whole output, the dump's path and size, and the byte budget,
    it answers what the conversation carries.  Both shipped kinds keep the
    address and the dump; they differ only in which part of the output they
    keep inside the budget.
    """

    @property
    def name(self) -> str:
        """The definition's name, as `messages.tool_result`'s `policy` spells it."""
        ...

    @property
    def kind(self) -> str:
        """The implementation's name, as `kind:` in a definition spells it."""
        ...

    @property
    def settings(self) -> ToolResultSettings:
        """The definition's parameters."""
        ...

    def fit(self, *, call: str, text: str, where: str, size: int, budget: int) -> str:
        """What the conversation carries for an over-budget result and its dump."""
        ...
