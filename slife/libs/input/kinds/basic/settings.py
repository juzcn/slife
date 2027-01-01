"""The `basic` input kind's settings: the non-folding strategy has no parameters.

Every channel input enters as a `user` message and a run's answer closes as the
plain final `assistant` message; the fixed `user.j2` opening and the
`_check_new_input` / `_check_new_answer` harness tools are absent.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.host.section import Field


@dataclass(frozen=True)
class BasicSettings:
    """The `basic` kind's settings (none)."""


#: The fields a `basic` definition may write.
FIELDS: tuple[Field, ...] = ()
