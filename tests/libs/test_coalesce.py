"""Delta coalescing: a burst merges, order holds, the tail flushes or drops."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from slife2.helpers import timeouts as _T
from slife2.libs.coalesce import DeltaCoalescer
from slife2.libs.model.base import Chunk
from slife2.libs.model.wire import coalesce_chunks
from slife2.libs.turn.events import (
    TextDelta,
    ThinkingDelta,
    TurnEvent,
    UsageReported,
    coalesce_turn_events,
)
from slife2.libs.turn.messages import Usage

pytestmark = pytest.mark.unit


def turn_recorder() -> tuple[list[TurnEvent], Callable[[TurnEvent], Awaitable[None]]]:
    sent: list[TurnEvent] = []

    async def send(event: TurnEvent) -> None:
        sent.append(event)

    return sent, send


async def settle(sent: list[TurnEvent], wanted: int, *, timeout: float = 5.0) -> None:
    """Wait until *sent* holds *wanted* events, or fail naming what arrived."""
    for _ in range(int(timeout / 0.01)):
        if len(sent) >= wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"only {len(sent)} of {wanted} arrived: {sent!r}")


@pytest.mark.asyncio
async def test_the_leading_delta_goes_out_at_once_and_the_burst_merges(
    monkeypatch,
) -> None:
    monkeypatch.setattr(_T.timeouts.pacing, "delta_coalesce", 0.02)
    sent, send = turn_recorder()
    coalescer: DeltaCoalescer[TurnEvent] = coalesce_turn_events(send)

    for piece in "abcd":
        await coalescer.on_event(TextDelta(piece))

    assert sent == [TextDelta("a")], "the leading delta is not delayed by the window"
    await settle(sent, 2)
    assert sent == [TextDelta("a"), TextDelta("bcd")]
    coalescer.close()


@pytest.mark.asyncio
async def test_other_events_flush_what_is_held_before_going_out(monkeypatch) -> None:
    """A kind change is a boundary, and any non-delta event is one too."""
    monkeypatch.setattr(_T.timeouts.pacing, "delta_coalesce", 60.0)
    sent, send = turn_recorder()
    coalescer = coalesce_turn_events(send)

    await coalescer.on_event(TextDelta("a"))
    await coalescer.on_event(TextDelta("b"))
    await coalescer.on_event(ThinkingDelta("t"))
    await coalescer.on_event(TextDelta("c"))
    await coalescer.on_event(UsageReported(Usage()))

    assert sent == [
        TextDelta("a"),
        TextDelta("b"),
        ThinkingDelta("t"),
        TextDelta("c"),
        UsageReported(Usage()),
    ]
    coalescer.close()


@pytest.mark.asyncio
async def test_flush_sends_the_held_tail(monkeypatch) -> None:
    monkeypatch.setattr(_T.timeouts.pacing, "delta_coalesce", 60.0)
    sent, send = turn_recorder()
    coalescer = coalesce_turn_events(send)

    await coalescer.on_event(TextDelta("a"))
    await coalescer.on_event(TextDelta("b"))
    await coalescer.flush()

    assert sent == [TextDelta("a"), TextDelta("b")]
    coalescer.close()


@pytest.mark.asyncio
async def test_close_drops_what_is_held_and_stops_the_timer(monkeypatch) -> None:
    monkeypatch.setattr(_T.timeouts.pacing, "delta_coalesce", 0.02)
    sent, send = turn_recorder()
    coalescer = coalesce_turn_events(send)

    await coalescer.on_event(TextDelta("a"))
    await coalescer.on_event(TextDelta("b"))
    coalescer.close()
    await asyncio.sleep(0.05)

    assert sent == [TextDelta("a")], "nothing held is reported after close"


@pytest.mark.asyncio
async def test_chunks_merge_only_pure_text_and_thinking(monkeypatch) -> None:
    monkeypatch.setattr(_T.timeouts.pacing, "delta_coalesce", 60.0)
    sent: list[Chunk] = []

    async def send(chunk: Chunk) -> None:
        sent.append(chunk)

    coalescer = coalesce_chunks(send)
    await coalescer.on_event(Chunk(text="h"))
    await coalescer.on_event(Chunk(text="e"))
    await coalescer.on_event(Chunk(text="llo"))
    await coalescer.on_event(Chunk(usage=Usage(prompt_tokens=1)))
    await coalescer.on_event(Chunk(thinking="th"))
    await coalescer.on_event(Chunk(thinking="ink"))
    await coalescer.flush()

    assert sent == [
        Chunk(text="h"),
        Chunk(text="ello"),
        Chunk(usage=Usage(prompt_tokens=1)),
        Chunk(thinking="th"),
        Chunk(thinking="ink"),
    ]
    coalescer.close()
