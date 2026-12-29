"""One-off migration: old ``turns.db`` conversation logs to ``messages.db``.

The refactor moved the conversation store from one row per round (a ``turn``
row holding a JSON array of messages) to one row per message in ``messages.db``.
This script converts existing logs: every old turn is rewritten as its messages,
with the old round framing expressed in the new protocol:

* the opening ``user`` message becomes a ``_check_new_input`` harness pair
  (assistant call + tool result = the user's words);
* the closing assistant message (the round's answer) becomes a
  ``_check_new_answer`` harness pair (tool result = the answer; old
  ``[TURN-FAILED]``/``[TURN-INTERRUPTED]`` notes are rewritten to
  ``[RUN-…]``);
* every middle message stays a message row as it was.

The live context state is converted through the old-address → new-row-id map so
each conversation restores the same messages it had kept; the derived search
indexes are left for the context plugin's startup ``sync_indexes`` pass.

Run from the repository root (defaults migrate ``../slife2/agents`` into
``./agents``)::

    uv run python scripts/migrate_turns_to_messages.py

Existing ``messages.db`` targets are skipped unless ``--force`` is given.  Old
``turns.db`` files are left untouched.  Agents whose directory name starts with
``eval-`` are scratch data and are skipped unless ``--include-eval`` is given.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slife.libs.store.db import (  # noqa: E402
    _SCHEMA,
    message_kinds,
)

MUTED = ("TURN-FAILED:", "TURN-INTERRUPTED:")
REWRITTEN = ("RUN-FAILED:", "RUN-INTERRUPTED:")


def _call_id(name: str, turn_id: int, index: int) -> str:
    """A harness call id inside the providers' `[A-Za-z0-9_-]` alphabet."""
    return f"_harness_{name.removeprefix('_')}_{turn_id:x}-{index:x}"


def _pair(name: str, turn_id: int, index: int, content: Any) -> list[dict[str, Any]]:
    """A harness pair: an assistant tool call and its tool result."""
    call = _call_id(name, turn_id, index)
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call,
                    "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "content": content, "tool_call_id": call},
    ]


def _rewrite_marker(content: Any) -> Any:
    """Old `[TURN-…]` closing notes read as their round names."""
    if not isinstance(content, str):
        return content
    for old, new in zip(MUTED, REWRITTEN, strict=True):
        if content.startswith(f"[{old}"):
            return f"[{new}{content[len(old) + 1 :]}"
    return content


def _split_user(content: Any) -> tuple[str, dict[str, Any] | None]:
    """A user message as `(tool text, media message or None)`.

    Tool results are text on every wire, so image parts cannot ride one.  The
    text goes to the tool result; the non-text parts follow as a media `user`
    message (the delivery rule the agent server uses).
    """
    if isinstance(content, str) or content is None:
        return str(content or ""), None
    if isinstance(content, list):
        texts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
        others = [
            part
            for part in content
            if not (
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            )
        ]
        media = {"role": "user", "content": others} if others else None
        return "\n".join(text for text in texts if text), media
    return str(content), None


@dataclass
class _Row:
    message: dict[str, Any]
    kind: str
    created_at: str
    channel: str
    summary: str = ""
    tags: str = ""
    who_helped: str = ""
    what_model: str = ""
    token_count: int = 0
    context_tokens: int = 0
    usage: str | None = None


def _convert_turn(
    turn: dict[str, Any],
) -> tuple[list[_Row], dict[int, list[int]]]:
    """One old turn as message rows, plus old-index → new-row positions.

    The mapping values are positions into the returned list (0-based); the
    caller turns them into rowids after inserting.
    """
    turn_id = int(turn["turn_id"])
    messages = list(turn["messages"])
    start = str(turn["created_at"] or "")
    end = str(turn.get("completed_at") or turn["created_at"] or "")
    channel = str(turn.get("channel") or "")
    protocol: list[dict[str, Any]] = []
    address: dict[int, list[int]] = {}
    last = len(messages) - 1
    for index, message in enumerate(messages):
        role = message.get("role")
        if index == 0 and role == "user":
            text, media = _split_user(message.get("content"))
            pair = _pair("_check_new_input", turn_id, index, text)
            pair[1]["channel"] = channel
            base = len(protocol)
            protocol.extend(pair)
            address[index] = [base, base + 1]
            if media is not None:
                protocol.append(media)
            continue
        if (
            index == last
            and index > 0
            and role == "assistant"
            and not message.get("tool_calls")
        ):
            content = _rewrite_marker(message.get("content"))
            if content is None or (isinstance(content, str) and not content.strip()):
                protocol.append(message)
                address[index] = [len(protocol) - 1]
                continue
            pair = _pair("_check_new_answer", turn_id, index, content)
            base = len(protocol)
            protocol.extend(pair)
            address[index] = [base, base + 1]
            continue
        protocol.append(message)
        address[index] = [len(protocol) - 1]
    kinds = message_kinds(protocol)
    answer_at = next(
        (i for i in range(len(kinds) - 1, -1, -1) if kinds[i] == "answer"), -1
    )
    has_user = any(kind == "user" for kind in kinds)
    summary = str(turn.get("summary") or "")
    tags = str(turn.get("tags") or "")
    rows: list[_Row] = []
    for index, (message, kind) in enumerate(zip(protocol, kinds, strict=True)):
        is_input = kind == "user" or (index == 0 and not has_user)
        is_last = index == len(protocol) - 1
        rows.append(
            _Row(
                message=message,
                kind=kind,
                created_at=start if is_input else end,
                channel=str(message.get("channel") or (channel if kind == "user" else "")),
                summary=summary if index == answer_at else "",
                tags=tags if index == answer_at else "",
                who_helped=str(turn.get("who_helped") or "") if is_last else "",
                what_model=str(turn.get("what_model") or "") if is_last else "",
                token_count=int(turn.get("token_count") or 0) if is_last else 0,
                context_tokens=int(turn.get("context_tokens") or 0) if is_last else 0,
                usage=turn.get("usage") if is_last else None,
            )
        )
    return rows, address


def _old_state(raw: Any) -> tuple[str, list[Any]]:
    """`(shape, values)` of a stored live state: kept addresses or turn ids."""
    if raw is None:
        return "none", []
    value = json.loads(raw) if isinstance(raw, str) else raw
    if isinstance(value, dict) and set(value) == {"kind", "state"}:
        value = value["state"]
    if isinstance(value, list):
        return "turn_ids", value
    if isinstance(value, dict) and set(value) == {"turn_ids"}:
        return "turn_ids", list(value["turn_ids"] or [])
    if isinstance(value, dict) and set(value) == {"kept"}:
        return "kept", list(value["kept"] or [])
    raise ValueError(f"unrecognised stored live state: {raw!r}")


def migrate_file(source: Path, target: Path, *, force: bool = False) -> str:
    """Convert one `turns.db` to `messages.db`; answers a one-line report."""
    if target.exists() and not force:
        return f"skip {target} (already exists)"
    if target.exists():
        target.unlink()
    old = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    turns: list[dict[str, Any]] = []
    for row in old.execute(
        "SELECT rowid AS turn_id, messages, summary, tags, created_at, completed_at,"
        " channel, who_helped, what_model, token_count, context_tokens, usage"
        " FROM turn ORDER BY rowid"
    ):
        try:
            messages = json.loads(row["messages"])
        except (TypeError, ValueError):
            messages = []
        if not isinstance(messages, list):
            messages = []
        turns.append(
            {
                "turn_id": int(row["turn_id"]),
                "messages": [m for m in messages if isinstance(m, dict)],
                "summary": row["summary"] or "",
                "tags": row["tags"] or "",
                "created_at": row["created_at"],
                "completed_at": row["completed_at"],
                "channel": row["channel"] or "",
                "who_helped": row["who_helped"] or "",
                "what_model": row["what_model"] or "",
                "token_count": row["token_count"] or 0,
                "context_tokens": row["context_tokens"] or 0,
                "usage": row["usage"],
            }
        )
    stored: Any = None
    columns = {
        str(row["name"]) for row in old.execute("PRAGMA table_info(context)")
    }
    column = "turn_ids" if "turn_ids" in columns else "message_ids"
    if column in columns:
        stored_row = old.execute(f"SELECT {column} FROM context WHERE id = 1").fetchone()
        stored = stored_row[0] if stored_row is not None else None
    old.close()

    target.parent.mkdir(parents=True, exist_ok=True)
    new = sqlite3.connect(target)
    new.executescript(_SCHEMA)
    rows_total = 0
    addresses: dict[tuple[int, int], list[int]] = {}
    turn_rows: dict[int, list[int]] = {}
    for turn in turns:
        rows, address = _convert_turn(turn)
        ids: list[int] = []
        for row in rows:
            cursor = new.execute(
                "INSERT INTO message (message, kind, summary, tags, created_at,"
                " channel, who_helped, what_model, token_count, context_tokens,"
                " usage) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    json.dumps(row.message, ensure_ascii=False),
                    row.kind,
                    row.summary,
                    row.tags,
                    row.created_at,
                    row.channel,
                    row.who_helped,
                    row.what_model,
                    row.token_count,
                    row.context_tokens,
                    row.usage,
                ),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("an insert recorded no rowid")
            ids.append(int(cursor.lastrowid))
        turn_rows[turn["turn_id"]] = ids
        for old_index, positions in address.items():
            addresses[(turn["turn_id"], old_index)] = [ids[pos] for pos in positions]
        rows_total += len(ids)
    shape, values = _old_state(stored)
    kept: list[int] = []
    seen: set[int] = set()

    def add(message_id: int) -> None:
        if message_id not in seen:
            seen.add(message_id)
            kept.append(message_id)

    if shape == "kept":
        for address in values:
            turn_part, _, index_part = str(address).partition(".")
            try:
                turn_id, index = int(turn_part), int(index_part)
            except ValueError:
                continue
            for message_id in addresses.get((turn_id, index), []):
                add(message_id)
    elif shape == "turn_ids":
        for value in values:
            if isinstance(value, bool) or not isinstance(value, int):
                continue
            for message_id in turn_rows.get(int(value), []):
                add(message_id)
    if shape != "none":
        new.execute(
            "INSERT INTO context (id, message_ids) VALUES (1, ?)",
            (json.dumps({"kept": kept}),),
        )
    new.commit()
    # The keyword rows were not written; the startup index pass rebuilds them.
    new.close()
    return f"ok   {target} ({len(turns)} turn(s) -> {rows_total} message(s), kept {len(kept)})"


def _sources(root: Path, *, include_eval: bool) -> list[tuple[Path, Path]]:
    """`(source_db, relative_agent_path)` for every old turns.db under *root*."""
    agents = root / "agents"
    if not agents.is_dir():
        return []
    found: list[tuple[Path, Path]] = []
    for directory in sorted(agents.iterdir()):
        if not directory.is_dir():
            continue
        if directory.name.startswith("eval-") and not include_eval:
            continue
        old = directory / "turns.db"
        if old.is_file():
            found.append((old, Path(directory.name)))
        subagents = directory / "subagents"
        if subagents.is_dir():
            for sub in sorted(subagents.iterdir()):
                old = sub / "turns.db"
                if old.is_file():
                    found.append((old, Path(directory.name) / "subagents" / sub.name))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert old turns.db logs to per-message messages.db files."
    )
    parser.add_argument(
        "--from",
        dest="source",
        default="../slife2",
        help="source home holding agents/*/turns.db (default: ../slife2)",
    )
    parser.add_argument(
        "--to",
        dest="target",
        default=".",
        help="target home for agents/*/messages.db (default: .)",
    )
    parser.add_argument("--include-eval", action="store_true")
    parser.add_argument("--cabinet", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    source = Path(args.source).resolve()
    target = Path(args.target).resolve()
    pairs = _sources(source, include_eval=args.include_eval)
    if not pairs:
        print(f"no turns.db found under {source / 'agents'}")
        return 1
    failed = 0
    for old, relative in pairs:
        new = target / "agents" / relative / "messages.db"
        try:
            print(migrate_file(old, new, force=args.force))
        except Exception as exc:  # noqa: BLE001 - report and keep going
            failed += 1
            print(f"fail {new}: {type(exc).__name__}: {exc}")
        if args.cabinet:
            cabinet = source / "agents" / relative / "cabinet"
            if cabinet.is_dir():
                shutil.copytree(
                    cabinet,
                    target / "agents" / relative / "cabinet",
                    dirs_exist_ok=True,
                )
                print(f"     copied {cabinet}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
