"""The `basic` input kind: every channel input is a `user` message, unfolded."""

from __future__ import annotations

from slife.libs.input.kinds.basic.policy import BASIC, BasicPolicy
from slife.libs.input.kinds.basic.settings import BasicSettings

__all__ = ["BASIC", "BasicPolicy", "BasicSettings"]
