"""The TUI probe: a message typed into a window, and the next run it ends.

The message goes through the TUI server's `submit` on the window's own channel —
exactly where a person's typing goes — and the window runs it as an ordinary
run, or folds it into the one already running.  The answer is the next stored
run that ends after the submission: its last assistant text.
"""

from __future__ import annotations

import asyncio
from typing import Any

from slife.clients.a2a import ProbeError, ProbeResult
from slife.helpers import timeouts as _T
from slife.libs.host.config import AGENT_SERVER_NAME, TUI_SERVER_NAME, Config
from slife.libs.plugin.audience import conversation_meta
from slife.libs.plugin.protocol import close_server, open_server, tool_payload
from slife.libs.plugin.vocabulary import (
    SUBMIT,
    TRANSCRIPT,
    WINDOW_CHANNEL,
    refused,
)
from slife.libs.store.db import message_text


def _last_message(rows: list[dict[str, Any]]) -> int:
    """The highest kept message id, or 0 for a conversation with no messages."""
    return max(
        (
            row["message_id"]
            for row in rows
            if isinstance(row, dict) and isinstance(row.get("message_id"), int)
        ),
        default=0,
    )


def _answer_after(rows: list[dict[str, Any]], since: int) -> tuple[str, int] | None:
    """The first answer row stored after *since*, as `(text, message_id)`."""
    for row in rows:
        if not isinstance(row, dict):
            continue
        message_id = row.get("message_id")
        if not isinstance(message_id, int) or message_id <= since:
            continue
        if row.get("kind") not in ("answer", "assistant"):
            continue
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return message_text(content), message_id
    return None


async def probe_tui(
    config: Config,
    agent: str,
    prompt: str,
    *,
    timeout: float | None = None,
) -> ProbeResult:
    """Type *prompt* into *agent*'s window, and answer with the next run.

    Raises:
        ProbeError: no window is showing *agent*, the agent server is
            unreachable, or no answer appears within *timeout*.
    """
    if timeout is None:
        timeout = _T.timeouts.deliver.probe
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    meta = conversation_meta(agent)
    window = None
    agent_server = None
    try:
        try:
            agent_server = await open_server(
                config.server("agent").url,
                name=AGENT_SERVER_NAME,
                fallback_tool=TRANSCRIPT,
                timeout=_T.timeouts.transport.window,
            )
            window = await open_server(
                config.server("tui").url,
                name=TUI_SERVER_NAME,
                fallback_tool=SUBMIT,
                timeout=_T.timeouts.transport.window,
            )
        except Exception as exc:  # noqa: BLE001 - the open is the whole gate
            raise ProbeError(
                f"the probe's servers could not be reached: {exc}"
            ) from exc

        server = agent_server

        async def runs() -> list[dict[str, Any]]:
            try:
                payload = tool_payload(
                    await server.call_tool(
                        TRANSCRIPT, {"agent": agent, "subagent": ""}, meta=meta
                    )
                )
            except Exception as exc:  # noqa: BLE001 - the read is the whole gate
                raise ProbeError(f"the transcript could not be read: {exc}") from exc
            found = payload.get("messages")
            if not isinstance(found, list):
                raise ProbeError("the agent server answered with no message list")
            return found

        # The last run before the submission is the mark: the answer is the
        # first stored run after it.  A refusal wrote nothing, so the mark is
        # read again for a retry — a run that ended while the window was
        # starting is not this probe's.
        since = 0
        while True:
            since = _last_message(await runs())
            try:
                await window.call_tool(
                    SUBMIT,
                    {"agent": agent, "text": prompt, "channel": WINDOW_CHANNEL},
                    meta=meta,
                )
                break
            except Exception as exc:  # noqa: BLE001 - the refused/unknown split
                if not refused(exc) or loop.time() >= deadline:
                    raise ProbeError(
                        f"the window showing {agent!r} could not be reached: {exc}"
                    ) from exc
                # **A window attaches a moment after its stack comes up.**  That
                # refusal proves nothing was written, so it is the one submit
                # worth repeating; the probe's timeout is the wait.
                await asyncio.sleep(_T.timeouts.pacing.reconnect)

        while True:
            answer = _answer_after(await runs(), since)
            if answer is not None:
                text, message_id = answer
                return ProbeResult(text=text, task_id=str(message_id))
            if loop.time() >= deadline:
                raise ProbeError(f"no answer from {agent!r} within {timeout:.0f}s")
            await asyncio.sleep(_T.timeouts.pacing.probe_poll)
    finally:
        if window is not None:
            await close_server(window)
        if agent_server is not None:
            await close_server(agent_server)
