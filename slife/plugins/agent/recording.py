"""The recording machinery: a run's messages written to the log, and the live
list kept in step with them.

**Every run is recorded however it ended**, cancelled ones included, and the
write maintains the *live-context list* the store persists — so this is not a
log append beside the conversation but the step that makes a run's messages
addressable.  The caller that owns the run hands in the write and the loop's
list; this module owns the order (images kept before the rows, the ids as one
act, a refused write rolled back).

The two peers are injected as callables because they are the core's: the
context store answers `remember`, and the cabinet keeps a run's images.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from fastmcp import Client

import slife.helpers.timeouts as _T
from slife.libs.agent import attachments
from slife.libs.agent.messages import Usage
from slife.libs.plugin.audience import conversation_meta
from slife.libs.plugin.protocol import describe, tool_payload, unreadable
from slife.libs.plugin.vocabulary import MESSAGE_SUMMARIZE

from .state import Loop, Outcome, Pending

logger = logging.getLogger(__name__)

Memory = Callable[[], Awaitable[Client]]
Cabinet = Callable[[], Awaitable[Client]]


def message_annotation(
    messages: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """The annotation a message-id-less `message_summarize` call carries.

    The model annotates the in-flight run by calling `message_summarize` with
    no `message_id`; the tool answers `captured` and writes nothing.  The values
    are applied here, at the one save point, so they land on exactly the run's
    answer message — no "latest row" race, no pending state, and a run whose
    save fails applies nothing.  A call with an explicit id is ignored: the
    tool wrote that one already.
    """
    summary: str | None = None
    tags: str | None = None
    for message in messages:
        for call in message.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            function = function if isinstance(function, dict) else {}
            # **The model-facing name is bare**, and matched whole: a
            # `server__message_summarize` — an external tool or a job that
            # happens to end in the same words — is not this tool, and its
            # arguments are not an annotation.
            if function.get("name") != MESSAGE_SUMMARIZE:
                continue
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError) as exc:
                logger.warning(
                    "a %s call's arguments could not be read; "
                    "the annotation is dropped: %s",
                    MESSAGE_SUMMARIZE,
                    exc,
                )
                continue
            if not isinstance(arguments, dict):
                continue
            if arguments.get("message_id") is not None:
                continue
            found = arguments.get("summary")
            if isinstance(found, str):
                summary = found.strip() or None
            found = arguments.get("tags")
            if isinstance(found, str):
                tags = found.strip() or None
    return summary, tags


class Recorder:
    """Runs written to the log, and the message ids they become addressable by."""

    def __init__(
        self,
        *,
        memory: Memory,
        cabinet: Cabinet,
        backend_name: str | None,
    ) -> None:
        self._memory = memory
        self._cabinet = cabinet
        self._backend_name = backend_name

    async def remember_run(
        self,
        agent: str,
        subagent: str,
        messages: list[dict],
        usage: Usage,
        last_usage: Usage,
        *,
        model: str,
        channel: str,
        created_at: str,
        completed_at: str,
    ) -> list[int]:
        """Persist a run's messages, and answer with the ids they were given.

        **This is called for every run of every conversation**, cancelled ones
        included — an agent's own and each of its subagents'.  The `usage` pair
        is taken from the loop rather than from a result, so a run that did not
        finish still reports the model calls that did.

        **A refusal is a failure of the run, not an empty list.**  A store that
        is gone fails the run, and so does a store that answered and refused
        *this* request or answered without ids.  The caller rolls the unrecorded
        run back and raises.
        """
        summary, tags = message_annotation(messages)
        client = await self._memory()

        payload = tool_payload(
            await client.call_tool(
                "remember",
                {
                    "agent": agent,
                    "subagent": subagent,
                    "messages": messages,
                    "token_count": usage.total_tokens,
                    "context_tokens": last_usage.total_tokens,
                    "usage": usage.to_wire(),
                    "who_helped": agent,
                    "what_model": model,
                    "channel": channel,
                    "summary": summary or "",
                    "tags": tags or "",
                    "created_at": created_at,
                    "completed_at": completed_at,
                },
            )
        )
        ids = payload.get("message_ids")
        if not isinstance(ids, list) or any(
            not isinstance(value, int) or isinstance(value, bool) for value in ids
        ):
            raise unreadable("the context store", "return message ids", payload)
        if len(ids) != len(messages):
            raise unreadable(
                "the context store",
                "return one id per saved message",
                payload,
            )
        return [int(value) for value in ids]

    def recorded_model(self, loop: Loop, outcome: Outcome) -> str:
        """What to write in the `what_model` column.

        The model the run *started* on, except when a backend was injected — in
        which case the thing that ran genuinely is not anything the config
        names.
        """
        return (
            self._backend_name
            if self._backend_name is not None
            else outcome.model or loop.model
        )

    async def keep_images(
        self, agent: str, subagent: str, messages: list[dict[str, Any]]
    ) -> dict[str, str]:
        """Replace every attachment part in *messages* for the record.

        Images become their cabinet `[Image:…]` reference; documents and audio
        have no cabinet row and become the note naming what was sent.  The
        record copies only, and new lists: the live `Message` objects are
        untouched.  The answer maps each part's source URL to the reference the
        row now holds.
        """
        kept: dict[str, str] = {}
        client: Client | None = None
        for message in messages:
            content = message.get("content")
            if not isinstance(content, list):
                continue
            parts: list[dict[str, Any]] = []
            changed = False
            for part in content:
                source = attachments.image_url(part)
                if source is None:
                    if attachments.attachment_kind(part) in ("document", "audio"):
                        parts.append(
                            {
                                "type": "text",
                                "text": attachments.attachment_note(part),
                            }
                        )
                        changed = True
                        continue
                    parts.append(part)
                    continue
                if client is None:
                    client = await self._cabinet()
                answer = await client.call_tool(
                    "image_save",
                    {"url": source},
                    meta=conversation_meta(agent, subagent),
                    timeout=_T.timeouts.work.hub,
                )
                saved = tool_payload(answer)
                key = saved.get("key")
                remote = saved.get("source")
                if not (isinstance(key, str) and key) and not (
                    isinstance(remote, str) and remote
                ):
                    raise unreadable("the cabinet", "return an image reference", saved)
                reference = attachments.image_reference(
                    key=str(key or ""),
                    source=str(remote or ""),
                    size=int(saved.get("size") or 0),
                    mime=str(saved.get("mime") or ""),
                )
                parts.append({"type": "text", "text": reference})
                kept[source] = reference
                changed = True
            if changed:
                message["content"] = parts
        return kept

    async def record(self, loop: Loop, item: Pending, outcome: Outcome) -> list[int]:
        """Write this run's messages to the log, and answer with their ids.

        **Images are kept before the rows are written.**  The record copy is
        handed to `keep_images`; a cabinet refusal raises and the caller treats
        the run as unrecorded.
        """
        if not outcome.messages:
            return []
        messages = [message.to_envelope() for message in outcome.messages]
        kept = await self.keep_images(loop.agent, loop.subagent, messages)
        if kept or loop.kept_images:
            _remember_kept(loop, kept)
        return await self.remember_run(
            loop.agent,
            loop.subagent,
            messages,
            outcome.usage,
            outcome.last_usage,
            model=self.recorded_model(loop, outcome),
            channel=item.channel,
            created_at=outcome.started_at or outcome.completed_at,
            completed_at=outcome.completed_at,
        )

    def roll_back(self, loop: Loop, outcome: Outcome) -> None:
        """Drop an unrecorded run's messages, leaving the backed prefix."""
        count = len(outcome.messages)
        if count == 0:
            return
        tail = loop.messages[-count:]
        if len(tail) != count or any(
            kept is not mine for kept, mine in zip(tail, outcome.messages, strict=True)
        ):
            logger.error(
                "the unrecorded run is not the tail of %s; not rolling it back",
                describe((loop.agent, loop.subagent)),
            )
            unanswer_folded(outcome)
            return
        del loop.messages[-count:]
        unanswer_folded(outcome)

    def address_run(
        self, loop: Loop, outcome: Outcome, message_ids: Sequence[int]
    ) -> None:
        """Make one recorded run addressable: its message ids join the live state.

        Each message of the run takes its saved id as `mid` (`str(message_id)`),
        the same spelling a restored or rebuilt list carries, and the kind's
        live state appends the ids to its keep-list.
        """
        from slife.libs.live_context.registry import kind_runtime

        kind_runtime(loop.policy).on_run_saved(loop.live_state, message_ids)
        for message, message_id in zip(outcome.messages, message_ids, strict=True):
            message.mid = str(message_id)


def unanswer_folded(outcome: Outcome) -> None:
    """Take back what a run told the messages it folded in.

    A record that is refused rolls the run's messages back, so an answer that
    was already handed to a parked caller would name a run the conversation no
    longer holds.  ``None`` sends that caller on to its own run.
    """
    for folded in outcome.folded:
        folded.result = None
        folded.delivered = False
        folded.model = ""


def _remember_kept(loop: Loop, kept: dict[str, str]) -> None:
    """Keep the loop's URL-to-reference map in step with its live list."""
    live = {
        url
        for message in loop.messages
        for part in (message.content if isinstance(message.content, list) else ())
        if (url := attachments.image_url(part)) is not None
    }
    for url in [one for one in loop.kept_images if one not in live]:
        loop.kept_images.pop(url, None)
    for url, reference in kept.items():
        if url in live:
            loop.kept_images[url] = reference
