"""The `keep_head_tail_dump` kind's settings: what one of its definitions may write.

Each kind owns its own settings class and the fields its `context.yaml`
definition takes; shared code reads only the attribute in
`slife2.libs.tool_result.contract.ToolResultSettings`.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife2.libs.host.section import Field, SectionError, bound, read_int
from slife2.libs.tool_result.contract import (
    DEFAULT_TOOL_RESULT_BYTES,
    MIN_TOOL_RESULT_BYTES,
)


@dataclass(frozen=True)
class KeepHeadTailDumpSettings:
    """The `keep_head_tail_dump` kind's settings.

    **This is a bound on what enters a context, and not a judgement about what
    a tool returned.**  Whether an output is the right length is the tool
    designer's business; what the harness owns is the context that has to carry
    it and the whole of what was returned, and the two are answered separately —
    the whole is kept where there is a cabinet (a dump) and over the bound the
    model is handed a fixed window of it with the call id that reads the rest.
    An agent task writes no dumps and records no messages, so its over-size
    result is cut instead, with a marker that promises no file (§5.2.4).

    Each definition holds its own `bytes`: a field name two kinds happen to
    write is each kind's own, not a parameter shared between policies.
    """

    bytes: int = DEFAULT_TOOL_RESULT_BYTES


def _migrated_to_bytes(value: object, where: str) -> object:
    """`tokens:` — the key's old name, with the sentence that says so."""
    raise SectionError(
        f"{where} is now `bytes` — the bound is a size, not a token budget; "
        f"32 KiB is 32768, or leave the key out"
    )


#: The fields a `keep_head_tail_dump` definition may write.
FIELDS: tuple[Field, ...] = (
    # `tokens` first, so a definition that still says it gets the migration
    # sentence rather than a bound about `bytes`.
    Field("tokens", _migrated_to_bytes),
    Field(
        "bytes",
        read_int,
        # A budget below the window's own address is a reader that can return no
        # line at all and a truncation that can keep no head.
        check=bound(
            lambda size: size >= MIN_TOOL_RESULT_BYTES,
            "{value} is smaller than the window's own address — set at least "
            f"{MIN_TOOL_RESULT_BYTES} (the default is "
            f"{DEFAULT_TOOL_RESULT_BYTES}), or leave the key out",
        ),
    ),
)
