"""Coalescing consecutive display deltas before one progress notification.

Both streaming hops push output as one `notifications/progress` message per
increment — the model server's chunk stream (`slife2.libs.model.wire`) and the
agent servers' turn-event stream (`slife2.libs.turn.events`).  A fast local
model produces hundreds of increments a second, and each one costs a
notification, a decode and a display update for a few characters.  One buffer
serves both: consecutive deltas of the same kind are merged, while any other
event flushes what is held and goes out at once, so order against every other
event is preserved.

**The leading delta is never delayed.**  The first delta of a run is sent
immediately and opens the window; only the deltas after it are held, and they
leave together when the window ends or an event that is not their kind
arrives.  A slow stream therefore pays no latency at all, and a burst costs one
immediate notification plus one per window.

**A lost delta is display, not conversation.**  The call result is
authoritative (SDD §5.1, §6.3): a coalesced send that fails is logged and
dropped, and a stream that ends early drops what it held.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from slife2.helpers import timeouts as _T

logger = logging.getLogger(__name__)


class DeltaCoalescer[E]:
    """Holds consecutive deltas of one kind and sends them merged.

    The caller names what a delta is (`kind`: an opaque label, or `None` for an
    event that is not a mergeable delta) and how two of one kind combine
    (`merge`).  `send` is awaited for every event, in order — it is the
    caller's progress report or publish, so a coalescer never touches the wire
    itself.

    `on_event` is called sequentially by the producer (the loop awaits each
    emit).  The window is `pacing.delta_coalesce`, read at call time.
    `close()` is the owner's to call when the stream it fed is over: it stops
    the timer and drops what was held.
    """

    def __init__(
        self,
        send: Callable[[E], Awaitable[None]],
        *,
        kind: Callable[[E], str | None],
        merge: Callable[[E, E], E],
    ) -> None:
        self._send = send
        self._kind = kind
        self._merge = merge
        self._pending: list[tuple[str, E]] = []
        self._timer: asyncio.Task[None] | None = None
        # One send at a time: the leading edge, a flush and a direct event can
        # otherwise interleave across the awaited report and reorder the stream.
        self._sending = asyncio.Lock()

    async def on_event(self, event: E) -> None:
        """Take one event; a delta may be held, anything else goes out now."""
        kind = self._kind(event)
        if kind is None:
            async with self._sending:
                await self._flush_locked(swallow=True)
                self._stop_timer()
                await self._send(event)
            return
        async with self._sending:
            if self._timer is None or self._timer.done():
                # Leading edge: the first delta of a run is never delayed, and
                # opens the window the rest of the run is held for.
                await self._send(event)
                self._timer = asyncio.create_task(self._cooldown())
                return
            if self._pending and self._pending[-1][0] == kind:
                held_kind, held = self._pending[-1]
                self._pending[-1] = (held_kind, self._merge(held, event))
            else:
                self._pending.append((kind, event))

    async def flush(self) -> None:
        """Send what is held now and end the window; an error propagates."""
        async with self._sending:
            await self._flush_locked(swallow=False)
            self._stop_timer()

    def close(self) -> None:
        """Stop the timer and drop what it held."""
        self._pending.clear()
        self._stop_timer()

    async def _flush_locked(self, *, swallow: bool) -> None:
        batch, self._pending = self._pending, []
        for _, event in batch:
            try:
                await self._send(event)
            except Exception:  # noqa: BLE001 - display is allowed to be lost
                if not swallow:
                    raise
                logger.warning(
                    "observer failed on %s", type(event).__name__, exc_info=True
                )

    async def _cooldown(self) -> None:
        try:
            await asyncio.sleep(_T.timeouts.pacing.delta_coalesce)
            async with self._sending:
                await self._flush_locked(swallow=True)
        finally:
            if self._timer is asyncio.current_task():
                self._timer = None

    def _stop_timer(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None and not timer.done():
            timer.cancel()
