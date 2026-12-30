"""The db's storage — a conversation's messages.

**The messages** are one SQLite file per agent (`agents/<agent>/messages.db`):
a conversation's history, which cannot be derived from anything and would be a
loss.  The tool catalogue is `slife.libs.store.catalogue`, and the two are
separate: one is a history nothing else can reconstruct, the other a set of rows
the servers can be asked again.

**One row is one context message** — the shapes the model was sent and received:
an assistant message with its tool calls, a tool result, a user input delivered
as the result of `_check_new_input`, a run's answer delivered as the result of
`_check_new_answer`.  Messages are independent — no run grouping, no lifecycle.
Nothing here deletes one.

**The schema separates what a message is from what it is found by.**  The
`message` column holds the native LLM message (`Message.to_record()`) and
nothing else; `kind` is the derived semantic class (`input`, `answer`,
`tool_call`, `assistant`, `thinking`, `result`) and `created_at`/`channel` the
derived write time and origin — the row's columns, never fields of the body;
`summary` and `tags` are the retrieval hooks `message_summarize` writes; the
remaining columns are metadata of the run the row was written in.

**Agents are isolated by file.**  `agents/<agent>/messages.db` — there is no
agent column and no query that can reach another agent's messages, because there
is no other agent's messages in the file.  **A subagent's is one directory
further in** (`agents/<agent>/subagents/<subagent>/messages.db`).

**No migration layer.**  This is a decision, not an omission: schema changes
land in `_SCHEMA` for fresh databases, and an old one is refused at open
(`StaleSchema`) rather than upgraded.  A file that is missing one of the columns
this build declares names the column and the file.

**The search indexes are derived, not migrated.**  Finding a message by what it
was about needs a keyword index over its text and a vector index over what it
was about, and both are built from rows that are already here — so neither is a
thing this schema has to carry forward.  They are three tables added beside
`message` — `message_fts`, `message_vec`, `index_meta` — and not one column of
`message` changed.  `index_meta` records the identity each index was built
with: the rules the text was normalized by (`slife.libs.store.textindex`), and
the embedding provider, model, endpoint and width.  An index whose identity no
longer matches the configuration is dropped and rebuilt rather than read.

**A run's messages are written together, with their vectors, in one
transaction.**  `save_messages` is async because the embedding is a call to a
model, and its writes are atomic because the alternative is a run that is half
indexed — and because a save that raises has to be a save that stored nothing.
That is the one property that makes the failure honest, and it is why the
embedding model is a hard dependency of the plugin: an endpoint that cannot be
reached fails the save, where an endpoint that silently degraded would store
messages nothing could ever find.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlite_vec

from slife.helpers.clock import now, shown
from slife.helpers.fs import WINDOWS_RESERVED_NAMES
from slife.helpers.threads import off_loop
from slife.libs.agent import attachments
from slife.libs.agent.context import normalise_ids
from slife.libs.agent.messages import Usage
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    HARNESS_CALL_PREFIX,
    is_harness_call,
)
from slife.libs.host.paths import MESSAGES_DB, work_path
from slife.libs.paging import MAX_SQLITE_INT, page_window
from slife.libs.store import textindex
from slife.libs.store.index import (
    MAX_PAGE,
    SYNC_BATCH,
    Embedder,
    _marks,
    _rowid,
    as_similarity,
    checked_vectors,
    chunks,
    connection_to,
    embed_rows,
    filter_clause,
    fuse_ranked,
    index_meta,
    page_limit,
    place_vectors,
    rebuild_vector_index,
    set_index_meta,
    storable,
    time_window,
    vector_identity,
    vector_table_gone,
    where_clause,
)

logger = logging.getLogger(__name__)


class MissingMessages(LookupError):
    """A caller named messages the store has no row for.

    **Damage, not a shorter conversation.**  The live context and the index name
    rows; a name with no row means the file was pruned or rebuilt underneath,
    and the caller that was about to run on it must fail rather than continue on
    a hole.  The ids are the repair's address.
    """

    def __init__(self, ids: Sequence[int]) -> None:
        self.ids = [int(message_id) for message_id in ids]
        super().__init__(
            "the store has no row for message(s) "
            + ", ".join(str(message_id) for message_id in self.ids)
            + "; repair the message store (restore a backup, or delete it and "
            "start afresh)"
        )


class UnreadableMessages(LookupError):
    """A caller named messages whose stored body cannot be read.

    The row exists and its body is damage — a torn write, a hand edit, a file
    from another build.  Reading it as an empty message would put a value the
    damage did not make into a conversation, so the caller fails and names the
    rows to repair.
    """

    def __init__(self, ids: Sequence[int]) -> None:
        self.ids = [int(message_id) for message_id in ids]
        super().__init__(
            "the stored body of message(s) "
            + ", ".join(str(message_id) for message_id in self.ids)
            + " cannot be read; repair the message store (restore a backup, or "
            "delete it and start afresh)"
        )


#: Characters an agent name may keep when it becomes a filename.  Everything
#: else is replaced, because the name arrives from `--agent` on a command line
#: and a path is not something a command line should be able to reach.
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

#: Database files whose old schema has already been named.
_legacy_reported: set[Path] = set()

#: How much of a message a listing shows.  The browse is for *choosing* a
#: message to read, and a preview long enough to choose from is not the same
#: thing as the message — which is what `message_read` is for.
PREVIEW_CHARS = 400


#: How long an agent name may be as a path component.  Most filesystems stop at
#: 255, so this is a house limit rather than one anybody hits by accident.
MAX_AGENT_NAME = 64

#: How much of the digest survives truncation, plus the `-` in front of it.
_DIGEST_CHARS = 9


def safe_agent_name(name: str) -> str:
    """An agent name fit to be a filename, **and still naming one agent**.

    `--agent` comes from a command line, and a name that reaches a path
    component must not be able to reach outside it.  Anything outside a
    conservative set is replaced rather than escaped, and a name that reduces to
    nothing — or to `.` or `..` — is refused, because silently writing to a
    surprising path is worse than saying no.

    **Replacement alone is many-to-one, so a changed name carries a digest of
    itself.**  `my agent` and `my_agent` are two agents; without the digest both
    would become `my_agent`: one `messages.db` between two conversations, one
    cabinet, one schedule ledger — isolation lost with nothing said.  A name already fit to
    be a file is returned untouched; every other one keeps its readable cleaned
    form with a digest of the original appended, so two names that clean alike
    differ in the digest.

    **The answer is a fixed point of this function**, and that is load-bearing
    rather than tidy: a subagent's directory name *is* its identity, so it is
    handed back to `agent_dir` and `subagent_file` on every later call — a
    reduced name that changed again there would address a directory nobody
    created.  The digest is made of characters the cleaned form can hold and the
    result never begins or ends with one `strip` removes, so the second pass
    returns it as it is.

    **A name that is too long keeps a digest.**  Truncating alone would be a
    many-to-one function, and this one names a *directory*: two long names
    sharing their first 64 characters would be two agents with one `messages.db`
    between them, which is the isolation `database_path` exists to provide.  The
    digest is taken of the cleaned name, so two raw spellings that already
    collide here still collide — this narrows the collisions it can fix to the
    one it introduces.

    Raises:
        ValueError: If the name has no characters that can be kept.
    """
    cleaned = _SAFE_NAME.sub("_", name).strip("._-")
    if not cleaned:
        raise ValueError(f"agent name {name!r} cannot name a database file")
    # **A Windows device name is not a file, however it is spelled.**  `NUL`
    # and `NUL.txt` are the null device, so `agents/NUL` is not a directory and
    # its `messages.db` cannot open.  It is treated like every other name the
    # sanitiser must change: prefixed so the device base is gone, and given the
    # digest that keeps `NUL` distinct from an agent somebody really called
    # `_NUL`.
    reserved = cleaned.split(".", 1)[0].casefold() in WINDOWS_RESERVED_NAMES
    if cleaned != name or reserved:
        digest = hashlib.sha256(storable(name).encode("utf-8")).hexdigest()[
            :_DIGEST_CHARS
        ]
        if reserved:
            head, dot, tail = cleaned.partition(".")
            room = MAX_AGENT_NAME - _DIGEST_CHARS - 1 - len(dot) - len(tail)
            if room >= 1:
                return f"{head[:room]}-{digest}{dot}{tail}"
            return f"{head[: MAX_AGENT_NAME - _DIGEST_CHARS - 1]}-{digest}"
        keep = MAX_AGENT_NAME - _DIGEST_CHARS - 1
        return f"{cleaned[:keep]}-{digest}"
    if len(cleaned) <= MAX_AGENT_NAME:
        return cleaned
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:_DIGEST_CHARS]
    keep = MAX_AGENT_NAME - _DIGEST_CHARS - 1
    return f"{cleaned[:keep]}-{digest}"


def database_path(agent: str, subagent: str = "") -> Path:
    """The database for one conversation id.

    **One file per id, not a column.**  Isolation as a property of the filesystem
    beats isolation as a `WHERE` clause somebody can forget to write.

    **A subagent's store is its own directory**,
    `agents/<agent>/subagents/<subagent>/`, because a subagent is an agent that
    belongs to whoever made it.  `work_path` resolves the two cases; who lays
    the directory out is `slife.libs.host.paths.agent_dir`.

    **A path and not a directory**: this asks where the file *would* be, and a
    caller that wants one that exists opens it through `store_for` or
    `read_store_for`.
    """
    return work_path(agent, subagent) / MESSAGES_DB


@dataclass(frozen=True)
class MessageRecord:
    """One context message as it is stored."""

    #: The SQLite rowid, which is the message's id.
    message_id: int
    #: The message as `Message.to_record()` JSON: the native LLM message.
    message: dict[str, Any] = field(default_factory=dict)
    #: Whether `message` is empty because the stored body could not be read.
    body_unreadable: bool = False
    #: The derived semantic class: input / answer / tool_call / assistant /
    #: thinking / result.
    kind: str = ""
    #: A retrieval hook the model writes through `message_summarize`.
    summary: str = ""
    tags: str = ""
    #: When the message was written — the message's own `at`, or the run's
    #: start for an input row and its end for the rest.
    created_at: str = ""
    #: Where an input message came from: `tui`, or the key of whoever sent it.
    channel: str = ""
    who_helped: str = ""
    what_model: str = ""
    #: The run's bill and its last measured context size, kept on the row
    #: that closed the run.
    token_count: int = 0
    context_tokens: int = 0
    usage: Usage | None = None

    def to_listing(self, chars: int = PREVIEW_CHARS) -> dict[str, Any]:
        """One row of a browse: enough to choose from, and not the message.

        The cut is **announced** (`…`): a message that reads as short is a
        message the caller has no reason to `message_read`, so a silent cut
        runs one wrong answer into a wrong answer nobody looks up.
        """
        return {
            "message_id": self.message_id,
            "created_at": shown(self.created_at),
            "role": str(self.message.get("role") or ""),
            "kind": self.kind or message_kind(self.message),
            "channel": self.channel,
            "preview": _cut(preview_text(self.message), chars),
            # A browse must be able to say "this row's body is damaged" rather
            # than show an empty line as what was said.
            "unreadable": self.body_unreadable,
        }

    def to_wire(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "message": self.message,
            "kind": self.kind,
            "unreadable": self.body_unreadable,
            "summary": self.summary,
            "tags": self.tags,
            "created_at": self.created_at,
            "channel": self.channel,
            "who_helped": self.who_helped,
            "what_model": self.what_model,
            "token_count": self.token_count,
            "context_tokens": self.context_tokens,
            "usage": self.usage.to_wire() if self.usage is not None else None,
        }


@dataclass(frozen=True)
class RowMeta:
    """A stored row's own columns a decision document renders: the class the
    store wrote it as, and when it was written."""

    kind: str = ""
    created_at: str = ""


@dataclass(frozen=True)
class _Stored:
    """One message row, ready to be written — everything but its vectors."""

    document: str
    kind: str
    search: str
    summary: str
    tags: str
    created_at: str
    channel: str
    who_helped: str
    what_model: str
    token_count: int
    context_tokens: int
    usage: str | None
    #: The text this row's vectors are built from; empty means keyword-only.
    embed: str = ""


_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS message (
    -- One context message as OpenAI-shaped message JSON (`Message.to_record`).
    -- An attachment arrives as a base64 data URL and leaves as an
    -- `[Image:…]` reference to the cabinet copy the agent server wrote before
    -- the save; a part that reached here without being kept leaves as a note
    -- instead (see `strip_images`).
    message        TEXT    NOT NULL DEFAULT '{{}}',

    -- The derived semantic class: input / answer / tool_call / assistant /
    -- thinking / result.  Written with the row; a body that will not read has
    -- an empty kind.
    kind           TEXT             DEFAULT '',

    -- Retrieval hooks.  `message_summarize` writes them for a message the model
    -- annotated, and they join the text the keyword index holds; the vector
    -- index deliberately keeps only the message's own voice.
    summary        TEXT             DEFAULT '',
    tags           TEXT             DEFAULT '',

    created_at     TEXT    NOT NULL,
    channel        TEXT             DEFAULT '',
    who_helped     TEXT             DEFAULT '',
    what_model     TEXT             DEFAULT '',

    token_count    INTEGER NOT NULL DEFAULT 0,
    context_tokens INTEGER NOT NULL DEFAULT 0,
    usage          TEXT
);

CREATE INDEX IF NOT EXISTS idx_message_created ON message(created_at);

-- The keyword index: one row per message, holding the derived text it is found
-- by and carrying the message's own rowid so a hit *is* a message id.
CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
    search,
    {textindex.FTS_TOKENIZE}
);

-- Which chunks belong to which message.  The vector table's rowid is a *chunk*
-- and not a message — a message has as many rows there as it has chunks — so
-- this is what runs a hit back into a message, and what a rebuild deletes by.
CREATE TABLE IF NOT EXISTS message_chunk (
    id          INTEGER PRIMARY KEY,
    message_id  INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_message_chunk_message ON message_chunk(message_id);

-- What each derived index was built with.  An index is only readable by the
-- rules and the model that produced it, so its identity is kept beside it and
-- compared before use: a mismatch is a rebuild, never a migration.
CREATE TABLE IF NOT EXISTS index_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- The **live context**: an opaque JSON value describing which of this file's
-- messages the conversation is currently made of.  It is a selection over the
-- message log, not a property of any message, which is why it is a second table
-- and not a column.
--
-- **`id` is pinned to 1, and that is the schema saying what a file is.**  There
-- is one conversation per file, so there is exactly one live context to record.
--
-- **The store is policy-transparent.**  `message_ids` holds one JSON value and
-- this module never reads its shape: the `messages.live_context` kind that
-- wrote it owns the codec that reads it.
--
-- An empty file, or one whose context has never been recorded, has no row: the
-- reader gets `None`, the honest answer for a conversation whose context has
-- never been recorded.
CREATE TABLE IF NOT EXISTS context (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    message_ids TEXT    NOT NULL DEFAULT '[]'
);
"""


#: The columns this build's `message` table declares, and so the ones any file
#: it serves must already have.  `CREATE TABLE IF NOT EXISTS` cannot add a
#: column to a table that exists, so a file from before one of these can neither
#: be read to its end nor written at all.
_MESSAGE_COLUMNS = frozenset(
    {
        "message",
        "kind",
        "summary",
        "tags",
        "created_at",
        "channel",
        "who_helped",
        "what_model",
        "token_count",
        "context_tokens",
        "usage",
    }
)


class StaleSchema(RuntimeError):
    """A store file whose table is missing a column this build declares.

    **A refusal, not a report.**  There is no migration layer, so a file this
    build cannot write is a file it must not serve.  The caller gets the
    sentence instead, and the operator deletes the file, whose rows are then
    recorded afresh.
    """


@dataclass(frozen=True)
class LiveAppend:
    """What one save does to the live-context state, in the save's transaction.

    `extend` decodes the stored JSON value (None for a conversation with no row
    yet) with the kind's codec and answers the new JSON value after *message_ids*
    joined the conversation with the saved messages.  The store calls it inside
    the write lock and never looks inside the value, so the message rows and the
    live context cannot disagree about whether the run is in the context.
    """

    extend: Callable[[Any, list[int], list[dict[str, Any]]], Any]


def strip_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace an attachment part that reached the store with a note saying it was there.

    **The fallback, not the usual path.**  The agent server keeps every image a
    recorded run carried in the cabinet and replaces the part in the row with
    an `[Image:…]` reference before calling here (`record`'s `keep_images`), so a
    kept picture never reaches this function.  What does is a part from a caller
    that did not keep it — a failed run whose provider refused it, a document
    or audio part, or a direct caller of this store.

    Announced, never silent: a placeholder that reads as the real thing is a lie
    a model reasons from.  Returns new dicts; the caller's list is untouched,
    because the live conversation is still using the image.
    """
    stripped: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            stripped.append(message)
            continue
        parts: list[dict[str, Any]] = []
        for part in content:
            if attachments.attachment_kind(part) is not None:
                parts.append(
                    {"type": "text", "text": attachments.attachment_note(part)}
                )
            else:
                parts.append(part)
        stripped.append({**message, "content": parts})
    return stripped


# --- reading a message back ---------------------------------------------------


def message_text(content: Any) -> str:
    """The text of one message's content, whatever shape it arrived in.

    Two shapes, because a provider's wire has two: a plain string, and the list
    of parts an attachment forces.  A part that is not text is *named* rather
    than dropped — `[image]` — for the reason `slife.clients.gateway.flatten`
    describes: a reader can act on knowing an image was there, and cannot act on
    silence.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        else:
            parts.append(f"[{part.get('type') or 'attachment'}]")
    return " ".join(parts)


def _calls_text(message: Mapping[str, Any]) -> str:
    """The tool calls of one assistant message as `call name(arguments)` lines."""
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return ""
    lines: list[str] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        function = function if isinstance(function, dict) else {}
        name = str(function.get("name") or "")
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            arguments = "" if arguments is None else str(arguments)
        if name or arguments:
            lines.append(f"call {name}({arguments})")
    return "\n".join(lines)


def preview_text(message: Mapping[str, Any]) -> str:
    """The text a listing shows for one message.

    A message's prose content, or — when it wrote none — its tool calls as
    `call name(arguments)` lines, or its thinking.  That is what a reader
    recognises the message by in a browse.
    """
    text = message_text(message.get("content"))
    if text.strip():
        return text
    calls = _calls_text(message)
    if calls:
        return calls
    thinking = message.get("thinking")
    return thinking if isinstance(thinking, str) else ""


def _cut(text: str, chars: int) -> str:
    """Truncate for a listing, saying so with `…`.

    The same two lines as `slife.libs.agent.events.preview`, and deliberately
    not the same ellipsis: that one writes `"..."` because its string reaches a
    Windows console through the server's log and U+2026 is not in every
    codepage.  A message that reads as short is one the caller has no reason to
    `message_read`.
    """
    if len(text) <= chars:
        return text
    return text[:chars] + "…"


def _harness_tool(call_id: str) -> str:
    """The tool name a harness call id was minted for, or `""`."""
    if not is_harness_call(call_id):
        return ""
    rest = call_id[len(HARNESS_CALL_PREFIX) :]
    name, separator, _hex = rest.rpartition("_")
    return name if separator else rest


#: The semantic classes a stored message can carry.
KIND_INPUT = "input"
KIND_ANSWER = "answer"
KIND_TOOL_CALL = "tool_call"
KIND_ASSISTANT = "assistant"
KIND_THINKING = "thinking"
KIND_RESULT = "result"


def message_kind(message: Mapping[str, Any]) -> str:
    """The semantic class of one message.

    `input` and `answer` are the two harness pairs: the result of an auto-invoked
    `_check_new_input` is a message delivered to the conversation (from any
    channel), the result of `_check_new_answer` is the run's answer.  A model's
    own call to either tool keeps its own call id (`is_harness_call`) and is an
    ordinary tool result.  The pair's call id carries the tool name, so a lone
    row classifies without its sibling.
    """
    role = message.get("role")
    if role == "user":
        return KIND_INPUT
    if role == "system":
        return "system"
    if role == "assistant":
        if message.get("tool_calls"):
            return KIND_TOOL_CALL
        if message_text(message.get("content")).strip():
            return KIND_ASSISTANT
        thinking = message.get("thinking")
        if isinstance(thinking, str) and thinking.strip():
            return KIND_THINKING
        return KIND_ASSISTANT
    if role == "tool":
        tool = _harness_tool(str(message.get("tool_call_id") or ""))
        if tool == CHECK_NEW_INPUT.removeprefix("_"):
            return KIND_INPUT
        if tool == CHECK_NEW_ANSWER.removeprefix("_"):
            return KIND_ANSWER
        return KIND_RESULT
    return "other"


def message_kinds(messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """The semantic class of each message in one run."""
    return [message_kind(message) for message in messages]


# --- what a message is found by, and what it is about -------------------------


#: The keyword text's own contract, separate from the tokenizer rules.
#:
#: `textindex.RULES_VERSION` says what a term is; it does not say which fields
#: `searchable_text` composes into a row.  A row built from other fields cannot
#: be found by a term only the new ones hold, so the recorded `text_version`
#: carries this constant too and a startup rebuilds the rows instead of leaving
#: half the log unsearchable.  Bump it with any change to what
#: `searchable_text` returns.
#:
#: `1` was the run-level composition (the two halves, the summary and the
#: tags); `2` added tool calls and their results; `3` is one message per row.
SEARCH_TEXT_VERSION = "3"


#: The vector text's own contract, separate from the keyword rules.
#:
#: `textindex.RULES_VERSION` governs `normalize` and `terms`, the keyword
#: grammar, and says nothing about which messages `embed_text` chooses.  A
#: vector is a function of the text it was made from, so a change here has to
#: invalidate every stored vector the way a changed model does;
#: `_vector_identity` folds this constant in for exactly that reason.  Bump it
#: with any change to what `embed_text` returns.
#:
#: `1` was the run-level composition; `2` was the run's own voice; `3` is the
#: message's own voice.
EMBED_TEXT_VERSION = "3"


def searchable_text(
    message: Mapping[str, Any], summary: str = "", tags: str = ""
) -> str:
    """The text a message is *found* by — everything worth looking for it with.

    The message's prose, its tool calls (names and arguments), and the two
    retrieval hooks `message_summarize` writes.  **The tools are here because
    this is the exact leg**: a path, an error string, a command, an identifier or
    a hash is named literally by the query that wants it, and an embedding of a
    machine output is a poor handle on any of them; the vector keeps the
    message's own voice instead (`embed_text`).

    Normalized here rather than at the index, because a query has to be
    normalized by the same rule (`slife.libs.store.textindex`).  Through
    `storable` like the message itself: this string is bound to SQLite too, so a
    lone surrogate arriving in an answer would fail the insert.
    """
    calls = _calls_text(message)
    parts = [message_text(message.get("content")), calls, summary, tags]
    return storable(textindex.normalize("\n".join(part for part in parts if part)))


def embed_text(message: Mapping[str, Any]) -> str:
    """The text a message is *about*: its own words, chunked for the vector index.

    **Every row is embedded** — the user's words, the model's reasoning and
    prose, its tool calls, and tool results — because a semantic recall may
    look for anything a row said.  Summaries and tags are out: they are written
    after the row, and a vector index that depended on them would have to be
    rebuilt every time one was added.

    Through `storable` for the reason `searchable_text` gives: this string goes
    out as JSON on its way to a model, and a lone surrogate cannot be encoded.
    """
    parts: list[str] = []
    text = message_text(message.get("content"))
    if text.strip():
        parts.append(text)
    calls = _calls_text(message)
    if calls.strip():
        parts.append(calls)
    thinking = message.get("thinking")
    if isinstance(thinking, str) and thinking.strip():
        parts.append(thinking)
    return storable("\n\n".join(parts))


def _vector_identity(embedder: Embedder) -> str:
    """The identity the message vector index is built with.

    The shared identity names the model, the endpoint and the width; this corpus
    adds its text contract, because changing what `embed_text` returns changes
    every vector in the table and takes the same rebuild.
    """
    return f"{EMBED_TEXT_VERSION}|{vector_identity(embedder)}"


def _search_text_version() -> str:
    """The stamp the keyword index records: the fields and the tokenizer."""
    return f"{SEARCH_TEXT_VERSION}|{textindex.RULES_VERSION}"


def _excluded_table(
    connection: sqlite3.Connection, excluded: set[int] | frozenset[int]
) -> None:
    """Materialise the messages a search already holds, for a `NOT IN` subquery.

    **A temp table rather than a bound list.**  A live context can name more
    messages than one statement may bind.  Every leg uses this one table, at any
    length, and each call owns its connection so the temp table lives exactly as
    long as the query.
    """
    connection.execute("CREATE TEMP TABLE excluded_message (id INTEGER PRIMARY KEY)")
    connection.executemany(
        "INSERT INTO excluded_message (id) VALUES (?)",
        [(message_id,) for message_id in excluded],
    )


def _fuse_questions(
    keyword: Sequence[int],
    questions: Sequence[Sequence[int]],
    keyword_weight: float = 1.0,
) -> list[int]:
    """Fuse the words into each question, then keep each message's best question.

    **The keyword leg is evidence *about a question*.**  A message is kept once,
    at the score of its best question, so another question can only add a
    message or raise one — the same rule the measured similarity follows.
    `keyword_weight` is weighted RRF's one knob on this leg: the meaning leg is
    always 1.0, and a sparse leg that over-recalls is turned down rather than
    removed (`slife.libs.store.index.fuse_ranked`).

    Ties fall to the newer message, the order `fuse_ranked` uses.  The words are
    one list and the same for every question; an empty keyword leg is a question
    with one leg, not an error.
    """
    best: dict[int, float] = {}
    for question in questions:
        for message_id, score in fuse_ranked(
            {"keyword": list(keyword), "sentence": list(question)},
            weights={"keyword": keyword_weight},
        ):
            if score > best.get(message_id, 0.0):
                best[message_id] = score
    return [
        message_id
        for message_id, _ in sorted(best.items(), key=lambda pair: (-pair[1], -pair[0]))
    ]


def _row_id(message_id: Any) -> int | None:
    """One rowid a caller named, or None for one no row in SQLite can have.

    **SQLite binds a signed 64-bit integer, and a larger Python int raises
    `OverflowError` at the bind** — an internal error where the store's contract
    is `None` for an id that does not resolve.  A message id is a model-supplied
    number, so a larger one is simply an id that is not there; a `bool` is
    excluded because `True == 1` would name message 1, and text is not a rowid at
    all.  The upper bound is `MAX_SQLITE_INT`, the same one `page_window` clamps
    an offset to.
    """
    if isinstance(message_id, bool) or not isinstance(message_id, int):
        return None
    if not 0 <= message_id <= MAX_SQLITE_INT:
        return None
    return message_id


class MessageStore:
    """Reads and writes one agent's messages, and the two indexes over them.

    A connection per call rather than one held open, **and closed when the call
    ends** — `connection_to` is the one place that is decided.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._ensure_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One connection for this call — `connection_to`'s lifetime."""
        with connection_to(self.path) as connection:
            yield connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            self._refuse_old_schema(connection)
            self._refuse_legacy_file(connection)
            connection.executescript(_SCHEMA)

    def _refuse_old_schema(self, connection: sqlite3.Connection) -> None:
        """Refuse a file whose `message` table is older than this build's columns.

        **Checked before the DDL, so a file this build will not serve is not
        touched.**  Reported once per process per file, and raised every time.
        """
        columns = {
            str(row["name"]) for row in connection.execute("PRAGMA table_info(message)")
        }
        if columns:  # an existing `message` table is held to the declared columns
            missing = sorted(_MESSAGE_COLUMNS - columns)
            if missing:
                message = (
                    f"{self.path} predates this build's `message` columns (no "
                    f"{', '.join(missing)}); there is no migration — delete the file and "
                    f"its messages are recorded afresh"
                )
                if self.path not in _legacy_reported:
                    _legacy_reported.add(self.path)
                    logger.error("%s", message)
                raise StaleSchema(message)

    def _refuse_legacy_file(self, connection: sqlite3.Connection) -> None:
        """Refuse a file that keeps another schema's `turn` or `run` table.

        **Refused, not rebuilt beside itself.**  Creating an empty `message` table
        in that file would leave the old rows on disk and every read afterwards
        honestly reporting no history — messages invisible while nothing looks
        wrong.  This store does not half-use it.
        """
        legacy = sorted(
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('turn', 'run')"
            )
        )
        if not legacy:
            return
        message = (
            f"{self.path} holds an older log's `{legacy[0]}` table, which this "
            f"version does not read; delete it and its messages are recorded afresh"
        )
        if self.path not in _legacy_reported:
            _legacy_reported.add(self.path)
            logger.error("%s", message)
        raise StaleSchema(message)

    async def save_messages(
        self,
        *,
        messages: list[dict[str, Any]],
        embedder: Embedder,
        channel: str = "",
        summary: str = "",
        tags: str = "",
        who_helped: str = "",
        what_model: str = "",
        token_count: int = 0,
        context_tokens: int = 0,
        usage: Usage | None = None,
        created_at: str | None = None,
        completed_at: str | None = None,
        live: LiveAppend | None = None,
    ) -> list[int]:
        """Append a run's messages as one row each, with both indexes, atomically.

        Every message becomes its own row; the run's rows and the live-context
        state are written in one transaction, so a process that dies mid-save
        leaves either all of them or none of them.

        `summary` and `tags` are the annotation a `message_summarize` call made
        in flight; they are written on the run's **answer** row (or its last
        row).  The bill fields ride the run's last row.  **Only the native LLM
        message is stored as the body.**  The derived fields a live hop carries
        beside it (`_at`, `_channel`, leading `_`) are taken out of the body
        and written to the row's own columns: a row's `created_at` is the
        message's `_at` when it carries one — every message the loop writes is
        stamped as it is written — and otherwise the run's start time for an
        input row and its end time for the rest; its `channel` is the message's
        `_channel`, or the run's channel for an input row.

        The record keeps the whole of what happened: a tool result is not
        trimmed on the way in, and the document is passed through `storable`
        first.  `ensure_indexes` and the embedding happen before the
        transaction opens — a write lock held across a call to a model blocks
        every other writer.

        **`live` advances the stored live-context state in the same
        transaction.**  A caller with no live context (a maintenance write)
        leaves the row untouched.
        """
        stripped = strip_images(messages)
        kinds = message_kinds(stripped)
        start = storable(created_at or now())
        end = storable(completed_at or created_at or now())
        last = len(stripped) - 1
        answer_index = next(
            (i for i in range(last, -1, -1) if kinds[i] == KIND_ANSWER), last
        )
        has_input = any(kind == KIND_INPUT for kind in kinds)
        rows: list[_Stored] = []
        bodies: list[dict[str, Any]] = []
        for index, (message, kind) in enumerate(zip(stripped, kinds, strict=True)):
            row_summary = storable(summary) if index == answer_index and summary else ""
            row_tags = storable(tags) if index == answer_index and tags else ""
            row_channel = storable(
                str(message.get("_channel") or (channel if kind == KIND_INPUT else ""))
            )
            is_input = kind == KIND_INPUT or (index == 0 and not has_input)
            at = str(message.get("_at") or "")
            body = {
                key: value for key, value in message.items() if not key.startswith("_")
            }
            bodies.append(body)
            rows.append(
                _Stored(
                    document=storable(json.dumps(body, ensure_ascii=False)),
                    kind=kind,
                    search=searchable_text(message, row_summary, row_tags),
                    summary=row_summary,
                    tags=row_tags,
                    created_at=at or (start if is_input else end),
                    channel=row_channel,
                    who_helped=storable(who_helped) if index == last else "",
                    what_model=storable(what_model) if index == last else "",
                    token_count=int(token_count) if index == last else 0,
                    context_tokens=int(context_tokens) if index == last else 0,
                    usage=(
                        json.dumps(usage.to_wire())
                        if usage is not None and index == last
                        else None
                    ),
                    embed=embed_text(message),
                )
            )
        # **Awaited on the loop**: the embedding is a model call, not a disk
        # write, and must not block every other call this server answers.
        documents = [
            (index, row.embed) for index, row in enumerate(rows) if row.embed.strip()
        ]
        vectors = (
            await embed_rows(documents, embedder, noun="message") if documents else {}
        )
        await off_loop(self.ensure_indexes, embedder)
        return await off_loop(self._write_messages, rows, vectors, bodies, live)

    def _write_messages(
        self,
        rows: list[_Stored],
        vectors: Mapping[int, list[list[float]]],
        messages: list[dict[str, Any]],
        live: LiveAppend | None,
    ) -> list[int]:
        """The writes, in one transaction, on a thread of their own."""
        with self._connect() as connection:
            ids: list[int] = []
            for index, record in enumerate(rows):
                cursor = connection.execute(
                    "INSERT INTO message (message, kind, summary, tags, created_at,"
                    " channel, who_helped, what_model, token_count,"
                    " context_tokens, usage)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.document,
                        record.kind,
                        record.summary,
                        record.tags,
                        record.created_at,
                        record.channel,
                        record.who_helped,
                        record.what_model,
                        record.token_count,
                        record.context_tokens,
                        record.usage,
                    ),
                )
                message_id = _rowid(cursor, what="a message")
                ids.append(message_id)
                connection.execute(
                    "INSERT INTO message_fts (rowid, search) VALUES (?, ?)",
                    (message_id, record.search),
                )
                _write_vectors(connection, message_id, vectors.get(index, []))
            if live is not None:
                append_context(connection, live, ids, messages)
            return ids

    def update_summary(
        self,
        message_id: int,
        *,
        summary: str | None = None,
        tags: str | None = None,
    ) -> bool:
        """Write a summary and/or tags, and the text the message is found by.

        **Two writes in one transaction, because the keyword index is a copy.**
        `message_fts.search` holds `searchable_text` for the row, so updating
        `message` alone would leave the new words unfindable.  The vector is not
        touched: `embed_text` keeps the message's own voice, and a summary is a
        retrieval hook for the keyword leg.

        `False` means no row has that id, which the caller reports.  A call that
        names neither field is the caller's mistake and writes nothing.
        """
        if summary is None and tags is None:
            return False
        rowid = _row_id(message_id)
        if rowid is None:
            return False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT message, summary, tags FROM message WHERE rowid = ?",
                (rowid,),
            ).fetchone()
            if row is None:
                return False
            message = _body(row["message"], what=f"message {rowid}")[0]
            new_summary = storable(
                str(row["summary"] or "") if summary is None else summary
            )
            new_tags = storable(str(row["tags"] or "") if tags is None else tags)
            connection.execute(
                "UPDATE message SET summary = ?, tags = ? WHERE rowid = ?",
                (new_summary, new_tags, rowid),
            )
            connection.execute(
                "UPDATE message_fts SET search = ? WHERE rowid = ?",
                (searchable_text(message, new_summary, new_tags), rowid),
            )
        return True

    def messages(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> tuple[list[MessageRecord], int]:
        """Messages within a time window, newest first, as `(records, total)`.

        `total` counts the *window*, not the table, which lets a caller tell
        whether there is another page.  **Ordered by `rowid`, not by
        `created_at`**: rowid is the message id and is monotonic with creation,
        so a page boundary can never fall inside a group sharing a timestamp.
        The window filters on `created_at`, which has an index.

        Raises:
            InvalidTimeBound: If a bound is in no known grammar.
        """
        limit, offset = page_window(limit, offset, unset=1, cap=MAX_PAGE)
        clauses, params = time_window(since, until)
        where = filter_clause(clauses)
        with self._connect() as connection:
            connection.execute("BEGIN")
            total = connection.execute(
                f"SELECT COUNT(*) FROM message {where}", params
            ).fetchone()[0]
            rows = connection.execute(
                f"SELECT rowid AS message_id, * FROM message {where} "
                f"ORDER BY rowid DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [_row_to_record(row) for row in rows], int(total)

    def message(self, message_id: int) -> MessageRecord | None:
        """One message by id, or `None` if there is no such row.

        `None` rather than an exception: an id that does not resolve is a value
        the caller has something useful to say about — `message_read` names the
        id it could not find.
        """
        rowid = _row_id(message_id)
        if rowid is None:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT rowid AS message_id, * FROM message WHERE rowid = ?",
                (rowid,),
            ).fetchone()
        return _row_to_record(row) if row else None

    # --- the live context -----------------------------------------------------

    def context(self) -> Any | None:
        """The persisted live-context value (parsed JSON), or None if none was recorded."""
        with self._connect() as connection:
            return read_context(connection)

    def set_context(self, value: Any) -> Any:
        """Replace the live-context value; answers with what was written."""
        with self._connect() as connection:
            return write_context(connection, value)

    def fetch_messages(
        self, message_ids: Sequence[int]
    ) -> tuple[list[MessageRecord], list[int]]:
        """Those messages in the order asked for, and the ids no row has.

        The order is not decoration: the live-context list *is* an ordering
        (a rebuild keeps and recalls in time order), so this replays the list
        rather than re-sorting it, and applies no ceiling.  The missing ids are
        returned, not dropped; `messages_by_ids` is the strict form.
        """
        wanted = normalise_ids(message_ids)
        bindable = [
            message_id for message_id in wanted if _row_id(message_id) is not None
        ]
        found: dict[int, MessageRecord] = {}
        with self._connect() as connection:
            for chunk in chunks(bindable):
                marks = _marks(chunk)
                rows = connection.execute(
                    f"SELECT rowid AS message_id, * FROM message WHERE rowid IN ({marks})",
                    chunk,
                ).fetchall()
                for row in rows:
                    found[int(row["message_id"])] = _row_to_record(row)
        return (
            [found[message_id] for message_id in wanted if message_id in found],
            [message_id for message_id in wanted if message_id not in found],
        )

    def meta(self, message_ids: Sequence[int]) -> dict[int, RowMeta]:
        """The `kind` and `created_at` columns of those rows, by id; an id with
        no row is absent.

        A saved message's rendered class and write time are the row's own — the
        kind the store classified when it was written and its `created_at` —
        not a second derivation over the message body.
        """
        wanted = normalise_ids(message_ids)
        bindable = [
            message_id for message_id in wanted if _row_id(message_id) is not None
        ]
        found: dict[int, RowMeta] = {}
        with self._connect() as connection:
            for chunk in chunks(bindable):
                marks = _marks(chunk)
                rows = connection.execute(
                    f"SELECT rowid AS message_id, kind, created_at FROM message "
                    f"WHERE rowid IN ({marks})",
                    chunk,
                ).fetchall()
                for row in rows:
                    found[int(row["message_id"])] = RowMeta(
                        kind=str(row["kind"] or ""),
                        created_at=str(row["created_at"] or ""),
                    )
        return found

    def messages_by_ids(self, message_ids: Sequence[int]) -> list[MessageRecord]:
        """Those messages, strictly — a missing row or a damaged body fails.

        **A conversation is not built on a hole.**  A live-context id with no row
        means the file was pruned or rebuilt underneath, and a row whose body
        cannot be read means the file is damaged; either one needs repairing.
        """
        records, missing = self.fetch_messages(message_ids)
        if missing:
            raise MissingMessages(missing)
        unreadable = [record.message_id for record in records if record.body_unreadable]
        if unreadable:
            raise UnreadableMessages(unreadable)
        return records

    def exchange_partners(self, message_ids: Sequence[int]) -> list[MessageRecord]:
        """Every member of the tool exchanges *message_ids* belong to, in rowid order.

        An exchange is an assistant message with tool calls and the tool
        results answering them.  A recalled message may be one row of an
        exchange — a text recall finds the tool result and not the call — and
        a rebuilt context may never carry half an exchange, so the recall
        closure asks this for the partners of what it found.  A message that is
        no exchange member comes back as itself; an id with no row contributes
        nothing.
        """
        wanted = [
            rowid for value in message_ids if (rowid := _row_id(value)) is not None
        ]
        if not wanted:
            return []
        found: dict[int, MessageRecord] = {}
        with self._connect() as connection:
            for chunk in chunks(wanted):
                rows = connection.execute(
                    f"SELECT rowid AS message_id, * FROM message WHERE rowid IN ({_marks(chunk)})",
                    chunk,
                ).fetchall()
                for row in rows:
                    record = _row_to_record(row)
                    found[record.message_id] = record
            call_ids: set[str] = set()
            for record in found.values():
                if record.body_unreadable:
                    continue
                message = record.message
                if message.get("role") == "assistant":
                    for call in message.get("tool_calls") or []:
                        if isinstance(call, dict) and isinstance(call.get("id"), str):
                            call_ids.add(call["id"])
                elif message.get("role") == "tool":
                    call = message.get("tool_call_id")
                    if isinstance(call, str) and call:
                        call_ids.add(call)
            if not call_ids:
                return [found[mid] for mid in sorted(found)]
            encoded = json.dumps(sorted(call_ids))
            for row in connection.execute(
                "SELECT rowid AS message_id, * FROM message"
                " WHERE json_valid(message) AND ("
                "  EXISTS (SELECT 1 FROM json_each(message, '$.tool_calls') AS call"
                "          WHERE json_extract(call.value, '$.id') IN"
                "                (SELECT value FROM json_each(?)))"
                "  OR json_extract(message, '$.tool_call_id') IN"
                "     (SELECT value FROM json_each(?)))",
                (encoded, encoded),
            ).fetchall():
                record = _row_to_record(row)
                found[record.message_id] = record
        return [found[mid] for mid in sorted(found)]

    def _time_ranked(
        self,
        since: str | None,
        until: str | None,
        limit: int,
        newest_first: bool,
        excluded: set[int] | frozenset[int] = frozenset(),
    ) -> list[tuple[int, float | None]]:
        """Message ids in a window, from the end `anchor` named, with no similarity.

        `None` and not zero: there is no query, so nothing was measured, and
        "no number" is a different fact from "measured as zero" — which is what
        lets the caller exempt these from a similarity floor rather than drop
        them all (see `recall`).
        """
        clauses, params = time_window(since, until)
        conditions = list(clauses)
        if excluded:
            conditions.append("m.rowid NOT IN (SELECT id FROM excluded_message)")
        where = filter_clause(conditions)
        order = "DESC" if newest_first else "ASC"
        with self._connect() as connection:
            if excluded:
                _excluded_table(connection, excluded)
            rows = connection.execute(
                f"SELECT m.rowid AS message_id FROM message m {where}"
                f" ORDER BY m.rowid {order} LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [(int(row["message_id"]), None) for row in rows]

    async def recall(
        self,
        *,
        query: str = "",
        sentences: Sequence[str] = (),
        embedder: Embedder | None = None,
        since: str | None = None,
        until: str | None = None,
        anchor: str | None = None,
        limit: int = 20,
        exclude: Sequence[int] = (),
        keyword_weight: float = 1.0,
    ) -> list[tuple[int, float | None]]:
        """Messages a rebuild may add, best first — the *ranking*, and no policy.

        One of the store's three shapes, chosen by what the caller asked for:

        * **a question** — the two legs fused by rank, windowed, ranked by
          relevance.  `anchor` is not consulted here.
        * **no question, a window or an anchor** — ranked by *time* instead,
          from the end `anchor` named (`newest` when it says nothing).
        * **neither** — nothing, which is not an error.

        **`sentences` are the meaning questions; `query` is the words.**  Each
        sentence is embedded on its own and a message keeps its best similarity
        across them.  `query` is the keyword leg's AND — names, paths,
        identifiers, an exact string — and it is also the meaning query when no
        sentence is given.  `keyword_weight` is weighted RRF's lever on the
        sparse leg (`_fuse_questions`).

        **`limit` is each leg's page, and the answer is their fusion.**  The
        similarity floor, the rerank floor and the token budget are the
        *caller's*.  The similarity is `None` for a message only the keyword leg
        found.

        **`exclude` is what the caller already holds** — each leg filters those
        ids in SQL, and the semantic leg's exclusion rides in the KNN's rowid
        restriction (a temp table, because the live list can name more messages
        than one statement may bind).  The time window is inside every leg,
        including the semantic one.

        Raises:
            EmptyQuery: If no sentence is given and the query holds no term.
            InvalidTimeBound: If a bound is in no known grammar.
        """
        limit = page_limit(limit)
        excluded = {
            rowid
            for value in normalise_ids(exclude)
            if (rowid := _row_id(value)) is not None
        }
        meaning = [sentence for sentence in sentences if sentence.strip()]
        words = query.strip()
        if not meaning and not words:
            if not since and not until and not anchor:
                return []
            return await off_loop(
                self._time_ranked,
                since,
                until,
                limit,
                anchor != "oldest",
                excluded,
            )

        if embedder is None:
            raise ValueError(
                "a recall with a question has to be ranked by meaning, and no "
                "embedder was given"
            )
        clauses, params = time_window(since, until)
        over = limit
        keyword: list[int] = []
        if words:
            try:
                expression = textindex.match_expression(words)
            except textindex.EmptyQuery:
                if not meaning:
                    raise
            else:
                keyword = await off_loop(
                    self._keyword_hits,
                    expression,
                    over,
                    clauses,
                    params,
                    excluded,
                )
        lists = await self._semantic_lists(
            meaning or [words], embedder, over, clauses, params, excluded
        )
        nearest: dict[int, float] = {}
        for found in lists:
            for message_id, similarity in found:
                if similarity > nearest.get(message_id, float("-inf")):
                    nearest[message_id] = similarity
        fused = [
            message_id
            for message_id in _fuse_questions(
                keyword,
                [[message_id for message_id, _ in found] for found in lists],
                keyword_weight=keyword_weight,
            )
            if message_id not in excluded
        ]
        return [(message_id, nearest.get(message_id)) for message_id in fused]

    def matched_words(self, query: str, message_ids: Sequence[int]) -> set[int]:
        """Which of *message_ids* the keyword leg finds for *query*.

        Raises `textindex.EmptyQuery` when the query has no term; the caller has
        already dropped words that carry none (`message_search`).
        """
        expression = textindex.match_expression(query)
        wanted = [
            message_id
            for message_id in normalise_ids(message_ids)
            if _row_id(message_id) is not None
        ]
        found: set[int] = set()
        with self._connect() as connection:
            for chunk in chunks(wanted):
                rows = connection.execute(
                    "SELECT f.rowid AS message_id FROM message_fts f"
                    f" WHERE message_fts MATCH ? AND f.rowid IN ({_marks(chunk)})",
                    (expression, *chunk),
                ).fetchall()
                found |= {int(row["message_id"]) for row in rows}
        return found

    def count(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("SELECT COUNT(*) FROM message").fetchone()[0])

    # --- the derived indexes --------------------------------------------------

    async def sync_indexes(self, embedder: Embedder) -> None:
        """Make both indexes agree with `embedder`, rebuilding what does not.

        The four things that can leave an index unreadable — text written by
        other normalization rules, a different embedding model, a different
        width, a different endpoint — all arrive here as "the recorded identity
        is not the current one", and all take the same answer: build it again
        from the messages.  Run at startup; it is the only thing that re-embeds
        messages which lost their vectors, because a save embeds the rows it is
        saving and nothing else.

        **A batch at a time, and the loop is what finishes the index.**  The
        store bounds a call and the caller finishes the index.

        It terminates because every row selected here is one `_place_vectors`
        then writes a chunk row for — `_messages_without_vectors` selects rows
        with none, and a message with nothing to embed is not selected at all.
        """
        await off_loop(self._sync_text_index)
        await off_loop(self.ensure_indexes, embedder)
        while True:
            missing = await off_loop(self._messages_without_vectors, SYNC_BATCH)
            if not missing:
                break
            vectors = await embed_rows(missing, embedder, noun="message")
            await off_loop(self._place_vectors, vectors)

    def _place_vectors(self, vectors: Mapping[int, list[list[float]]]) -> None:
        """Write a batch of vectors, in one transaction."""
        with self._connect() as connection:
            for message_id, rows in vectors.items():
                _write_vectors(connection, message_id, rows)

    def ensure_indexes(self, embedder: Embedder) -> None:
        """Create the vector index, or rebuild it if its identity has changed.

        Cheap when the index is current: one read of `index_meta`.  A rebuild
        here **drops the vectors** without re-embedding anything, because the
        caller is a save that is embedding one run — putting the rest back is
        `sync_indexes`, which startup runs before anything is served.
        """
        with self._connect() as connection:
            rebuild_vector_index(
                connection,
                vec_table="message_vec",
                chunk_table="message_chunk",
                dimension=embedder.dimension,
                identity=_vector_identity(embedder),
            )

    def _sync_text_index(self) -> None:
        """Rebuild the keyword index when the text or the rules built it changed."""
        with self._connect() as connection:
            if (
                self.index_meta(connection).get("text_version", "")
                == _search_text_version()
            ):
                return
            connection.execute("DELETE FROM message_fts")
            rows = connection.execute(
                "SELECT rowid, message, summary, tags FROM message"
            ).fetchall()
            connection.executemany(
                "INSERT INTO message_fts (rowid, search) VALUES (?, ?)",
                [
                    (
                        int(row["rowid"]),
                        searchable_text(
                            _body(
                                row["message"],
                                what=f"message {row['rowid']}'s body",
                            )[0],
                            str(row["summary"] or ""),
                            str(row["tags"] or ""),
                        ),
                    )
                    for row in rows
                ],
            )
            self.set_index_meta(connection, text_version=_search_text_version())

    def _messages_without_vectors(self, limit: int = 0) -> list[tuple[int, str]]:
        """Every message with a vector still owed, oldest first.

        **A message with nothing to embed owes no vector, and is not one of
        these.**  `embed_text` is empty for tool results and any blank message,
        and no model can be asked for a vector of nothing.  The bound is applied
        after the filter, because what a message is about is composed in Python.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT rowid, message, kind FROM message "
                "WHERE rowid NOT IN (SELECT DISTINCT message_id FROM message_chunk) "
                "ORDER BY rowid"
            ).fetchall()
        found = [
            (int(row["rowid"]), text)
            for row in rows
            if (
                text := embed_text(
                    _body(row["message"], what=f"message {row['rowid']}'s body")[0]
                )
            ).strip()
        ]
        return found[:limit] if limit else found

    def index_status(self, embedder: Embedder) -> dict[str, Any]:
        """Whether a search can actually run on both legs, and what is missing.

        **Looked at rather than remembered.**  Both halves of the plugin that
        owns this store ask it before they serve and refuse to if the answer is
        not clean.  A message with nothing to embed is the one exception — see
        `_messages_without_vectors`.

        `problems` is written to be read by a person looking at a startup
        failure, so each entry names what is wrong rather than which check ran.
        The keyword rules are deliberately not one of these facts: they can only
        change when this code changes, and a restart runs `sync_indexes`.
        """
        with self._connect() as connection:
            messages = int(
                connection.execute("SELECT COUNT(*) FROM message").fetchone()[0]
            )
            vectors = int(
                connection.execute("SELECT COUNT(*) FROM message_chunk").fetchone()[0]
            )
            keyword = int(
                connection.execute("SELECT COUNT(*) FROM message_fts").fetchone()[0]
            )
            meta = self.index_meta(connection)
            vector_gone = vector_table_gone(connection, vec_table="message_vec")
        pending = len(self._messages_without_vectors())

        problems: list[str] = []
        if meta.get("vector_identity", "") != _vector_identity(embedder):
            problems.append(
                "the vector index was built by a different model or a different "
                "text contract than the configured one"
            )
        if vector_gone:
            problems.append(
                "the vector index is recorded in this file but its table "
                "`message_vec` is gone — restart to rebuild the derived index"
            )
        if pending:
            problems.append(f"{pending} of {messages} messages have no vector")
        if keyword != messages:
            problems.append(
                f"{messages - keyword} of {messages} messages are not in the keyword "
                f"index and there is no migration — delete the file and let it "
                f"be recorded afresh"
            )

        return {
            "messages": messages,
            "vectors": vectors,
            "keyword": keyword,
            "pending": pending,
            "ready": not problems,
            "problems": problems,
        }

    @staticmethod
    def index_meta(connection: sqlite3.Connection) -> dict[str, str]:
        """What each index was built with, as recorded in the file itself."""
        return index_meta(connection)

    @staticmethod
    def set_index_meta(connection: sqlite3.Connection, **values: str) -> None:
        set_index_meta(connection, **values)

    # --- the two legs a recall is ranked by -----------------------------------

    def _keyword_hits(
        self,
        expression: str,
        limit: int,
        clauses: list[str],
        params: Sequence[Any],
        excluded: set[int] | frozenset[int] = frozenset(),
    ) -> list[int]:
        """Message ids by `bm25`, best first.

        The window is applied here in SQL rather than to the fused answer,
        because `rank` orders *all* the matches, so limiting after the window
        still returns the best messages inside it.  The excluded messages are
        left out here too, through the same temp table the semantic leg uses.
        """
        conditions = list(clauses)
        if excluded:
            conditions.append("m.rowid NOT IN (SELECT id FROM excluded_message)")
        with self._connect() as connection:
            if excluded:
                _excluded_table(connection, excluded)
            rows = connection.execute(
                "SELECT f.rowid AS message_id FROM message_fts f"
                " JOIN message m ON m.rowid = f.rowid"
                f" WHERE message_fts MATCH ? {where_clause(conditions)}"
                " ORDER BY rank LIMIT ?",
                (expression, *params, limit),
            ).fetchall()
        return [int(row["message_id"]) for row in rows]

    async def _semantic_lists(
        self,
        queries: Sequence[str],
        embedder: Embedder,
        k: int,
        clauses: list[str],
        params: Sequence[Any],
        excluded: set[int],
    ) -> list[list[tuple[int, float]]]:
        """One ranked list per question, out of **one** `embed`, nearest first.

        **The questions are asked in a batch.**  `k` counts **chunks**, not
        messages, so a message with several chunks can occupy several of the k
        places and the answer holds fewer messages than the caller asked for;
        `_nearest_messages` deduplicates.  **The window is applied inside the
        KNN**, not to the fused answer.  The **raw** questions, not
        `textindex.normalize(...)`, are embedded; the text goes through
        `storable`.
        """
        asked = [storable(query) for query in queries if query.strip()]
        if not asked:
            return []
        vectors = await checked_vectors(
            embedder,
            asked,
            unit="questions",
            so="this search cannot say what a message was about",
        )
        lists: list[list[tuple[int, float]]] = []
        for vector in vectors:
            found = await off_loop(
                self._nearest_messages,
                sqlite_vec.serialize_float32(vector),
                k,
                clauses,
                params,
                excluded,
            )
            lists.append(sorted(found, key=lambda pair: (-pair[1], pair[0])))
        return lists

    def _nearest_messages(
        self,
        query_vector: bytes,
        k: int,
        clauses: list[str],
        params: Sequence[Any],
        excluded: set[int],
    ) -> list[tuple[int, float]]:
        """The KNN, the dedup it cannot do itself, and the similarity.

        **The *best* chunk of a message stands for the message.**  **A window is
        a `rowid IN (…)` subquery, and the KNN honours it.**  **The excluded
        messages ride in that same restriction.**  `1 - distance` is a similarity
        only because the DDL says `cosine`.
        """
        conditions = list(clauses)
        if excluded:
            conditions.append("c2.message_id NOT IN (SELECT id FROM excluded_message)")
        window = (
            " AND v.rowid IN ("
            "SELECT c2.id FROM message_chunk c2"
            " JOIN message m ON m.rowid = c2.message_id"
            f" {filter_clause(conditions)})"
            if conditions
            else ""
        )
        with self._connect() as connection:
            if excluded:
                _excluded_table(connection, excluded)
            rows = connection.execute(
                "SELECT c.message_id AS message_id, v.distance AS distance"
                " FROM message_vec v JOIN message_chunk c ON c.id = v.rowid"
                f" WHERE v.embedding MATCH ? AND k = ?{window} ORDER BY v.distance",
                (query_vector, k, *params),
            ).fetchall()
        nearest: dict[int, float] = {}
        for row in rows:
            nearest.setdefault(int(row["message_id"]), as_similarity(row["distance"]))
        return list(nearest.items())


def _write_vectors(
    connection: sqlite3.Connection, message_id: int, vectors: list[list[float]]
) -> None:
    """Place a message's chunks, one vector each, under ids of their own.

    No clear comes first: a message is appended and never rewritten, so there is
    no old row's rowids to collide with.
    """
    place_vectors(
        connection,
        chunk_table="message_chunk",
        vec_table="message_vec",
        key_column="message_id",
        row_key=message_id,
        vectors=vectors,
        what="a message chunk",
    )


# --- the live context ---------------------------------------------------------


def read_context(connection: sqlite3.Connection) -> Any | None:
    """The persisted live-context value, or `None` when none has been recorded.

    **Policy-transparent.**  The column holds one JSON value; the kind that
    wrote it owns its shape and its codec, and this module only refuses what
    does not parse as JSON or is JSON `null`.  A damaged value is refused rather
    than read as absent, and a stored `null` is refused for the same reason.
    """
    row = connection.execute("SELECT message_ids FROM context WHERE id = 1").fetchone()
    if row is None:
        return None
    parsed = _structural(row["message_ids"], what="context.message_ids")
    if parsed is None:
        raise ValueError(
            "a stored value did not read as a live context: context.message_ids (None)"
        )
    return parsed


def write_context(connection: sqlite3.Connection, value: Any) -> Any:
    """Replace the live-context value, and answer with what was written.

    **One operation, not four.**  Any JSON value but `null` is legitimate; the
    store never reads the value's shape.  `None` is refused because it is
    `read_context`'s "nothing recorded" answer.
    """
    if value is None:
        raise ValueError(
            "a live-context value cannot be null: None means no context has "
            "been recorded (context.message_ids)"
        )
    payload = json.dumps(value, ensure_ascii=False)
    connection.execute(
        "INSERT INTO context (id, message_ids) VALUES (1, ?)"
        " ON CONFLICT(id) DO UPDATE SET message_ids = excluded.message_ids",
        (payload,),
    )
    return json.loads(payload)


def append_context(
    connection: sqlite3.Connection,
    live: LiveAppend,
    message_ids: list[int],
    messages: list[dict[str, Any]],
) -> Any:
    """Advance the live-context value on a save, read inside the write.

    Read-modify-write inside the caller's transaction rather than by the caller,
    because the two halves have to be atomic: a caller that read the value and
    wrote it back would lose whatever a second writer appended in between, and a
    second writer is the ordinary case — a queued run's save can land while
    the next run is being built.
    """
    value = live.extend(read_context(connection), list(message_ids), messages)
    return write_context(connection, value)


def _row_to_record(row: sqlite3.Row) -> MessageRecord:
    """Rebuild a record, carrying the damage of a body that will not read."""
    message, unreadable = _body(
        row["message"], what=f"message {int(row['message_id'])}'s body"
    )
    return MessageRecord(
        message_id=int(row["message_id"]),
        message=message,
        body_unreadable=unreadable,
        kind=str(row["kind"] or ""),
        summary=str(row["summary"] or ""),
        tags=str(row["tags"] or ""),
        created_at=str(row["created_at"]),
        channel=str(row["channel"] or ""),
        who_helped=str(row["who_helped"] or ""),
        what_model=str(row["what_model"] or ""),
        token_count=int(row["token_count"]),
        context_tokens=int(row["context_tokens"]),
        usage=_usage(row["usage"], what=f"message {int(row['message_id'])}"),
    )


#: The four keys `Usage.to_wire()` writes, derived from the writer rather than
#: copied.
_USAGE_KEYS = tuple(Usage().to_wire())


def _usage(raw: Any, *, what: str) -> Usage | None:
    """The stored breakdown, or None when this row carries none.

    None is the honest answer twice over: no split was stored, and a value that
    will not read as one.  The totals beside it are still the row's own, so a
    damaged breakdown costs the split and not the bill.  A foreign object that
    parses is damage too: the shape is checked against the keys the writer
    writes, and the split is dropped with the warning.
    """
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("usage is not a JSON object")
        broken = [
            key
            for key in _USAGE_KEYS
            if not isinstance(parsed.get(key), int) or isinstance(parsed.get(key), bool)
        ]
        if broken:
            raise ValueError(
                f"usage has no readable {', '.join(broken)} — it is not this "
                f"build's breakdown"
            )
        return Usage.from_wire(parsed)
    except (TypeError, ValueError) as exc:
        logger.warning("%s: %s; the totals are kept", what, exc)
        return None


def _readable_message(message: Mapping[str, Any]) -> bool:
    """Whether `Message.from_wire` can read this message without raising.

    The fields checked are exactly the ones that reader assumes: a known role,
    `tool_calls` absent or a list, each entry a mapping whose `function` is a
    mapping with a non-empty string `name`.
    """
    if message.get("role") not in ("system", "user", "assistant", "tool"):
        return False
    calls = message.get("tool_calls")
    if calls is None:
        return True
    if not isinstance(calls, list):
        return False
    for call in calls:
        if not isinstance(call, Mapping):
            return False
        function = call.get("function")
        if not isinstance(function, Mapping):
            return False
        name = function.get("name")
        if not isinstance(name, str) or not name:
            return False
    return True


def _body(raw: Any, *, what: str) -> tuple[dict[str, Any], bool]:
    """A stored message body, and whether it is damage rather than an empty message.

    A body that parses to a mapping `_readable_message` accepts is the message;
    anything else is refused and named, and the damage travels beside the empty
    value so the live context can refuse the row and a browse can flag it.
    """
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict) and _readable_message(parsed):
        return parsed, False
    logger.warning("%s did not read as a message; it is unreadable", what)
    return {}, True


def _structural(raw: Any, *, what: str) -> Any:
    """A stored value whose damage the caller cannot carry on past."""
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"a stored value did not parse: {what}") from exc


def store_for(agent: str, subagent: str = "") -> MessageStore:
    """The store for one conversation id, creating its file if needed."""
    path = database_path(agent, subagent)
    path.parent.mkdir(parents=True, exist_ok=True)
    return MessageStore(path)


def read_store_for(agent: str, subagent: str = "") -> MessageStore | None:
    """The store for one conversation id, or `None` when it was never written.

    **A read does not create a conversation.**  `store_for` makes the directory
    and the file, which is right for a write and wrong for a read: a transcript
    or a search against a stale name would recreate its directory.  A
    conversation that has genuinely never run is the same absent file, and the
    honest answer for both is the empty one its reader already gives.
    """
    path = database_path(agent, subagent)
    if not path.exists():
        return None
    return MessageStore(path)
