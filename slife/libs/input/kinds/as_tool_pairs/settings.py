"""The `as_tool_pairs` input kind's settings: the folding strategy has no parameters.

Every delivered channel input enters as the `_check_new_input` tool pair and
every run's answer as the `_check_new_answer` pair; `user.j2` is the
conversation's only `user` message.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.host.section import Field


@dataclass(frozen=True)
class AsToolPairsSettings:
    """The `as_tool_pairs` kind's settings (none)."""


#: The fields an `as_tool_pairs` definition may write.
FIELDS: tuple[Field, ...] = ()
