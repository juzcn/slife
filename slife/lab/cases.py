"""The eval lane's case format: a task, an optional history, a success check.

**A case is one scripted evaluation run.**  It names a conversation history
(optional), the user runs the task sends, what the final answer must satisfy
for the case to count as a success, and — optionally — which historical runs
the rebuilt context should hold for the recall metric.  The runner in
`slife.lab.eval` executes the same cases under each named
`messages.live_context` policy.

**History vs context.**  `history` is written to the run store as ordinary
runs (ids 1..N in order).  `context` is the starting live-context list: omitted
it is every history run (a conversation continuing with its history in hand),
an explicit list names the runs in hand (so `[]` leaves the whole history
archived and retrievable by recall only).  This lets a case probe both
continuation and recall with one format.  An exchange may carry `at`, the
write time its messages are stored with (`YYYY-MM-DDTHH:MM+HH:MM` or any
timestamp the store accepts); omitted, each exchange is stamped when it is
seeded, so a suite built from real conversations keeps their real timeline.

**Success is explicit and deterministic.**  `expect` carries any of `contains`,
`not_contains` (every / no string is a substring of the final answer) and
`regex` (a search match); `ignore_case` defaults to true.  There is no model
judge: a paper's success figure should be reproducible from the answers alone.

A malformed case file is refused with the case and field named — a silently
defaulted criterion would change the success denominator without saying so.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

#: The case-file format version this build reads.
CASES_VERSION = 1

_CASE_KEYS = ("id", "history", "context", "messages", "expect", "relevant", "tags")
_EXPECT_KEYS = ("contains", "not_contains", "regex", "ignore_case")
_EXCHANGE_KEYS = ("user", "assistant", "at")


class CaseError(ValueError):
    """A case file is missing, unreadable, or says something refused."""


def _harness_pair(name: str, result: str, call_id: str) -> list[dict[str, Any]]:
    """One harness pair as wire messages: an assistant call and its tool result."""
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"_harness_{name.removeprefix('_')}_{call_id}",
                    "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "content": result,
            "tool_call_id": f"_harness_{name.removeprefix('_')}_{call_id}",
        },
    ]


@dataclass(frozen=True)
class Exchange:
    """One historical user/assistant pair, with the time it was written (`at`)."""

    user: str
    assistant: str
    at: str = ""

    def rows(self, index: int) -> list[dict[str, Any]]:
        """The exchange in the message protocol: an input pair and an answer pair."""
        return [
            *_harness_pair("_check_new_input", self.user, f"{index}i"),
            *_harness_pair("_check_new_answer", self.assistant, f"{index}a"),
        ]


@dataclass(frozen=True)
class Expectation:
    """What the final answer must satisfy for the case to succeed."""

    contains: tuple[str, ...] = ()
    not_contains: tuple[str, ...] = ()
    regex: str = ""
    ignore_case: bool = True


@dataclass(frozen=True)
class Case:
    """One evaluation case; see the module docstring for the field meanings."""

    id: str
    history: tuple[Exchange, ...]
    #: History exchange ids to start in the live context; `None` means all.
    context: tuple[int, ...] | None
    #: The task's prompts, sent in order through `send_message`.
    messages: tuple[str, ...]
    expect: Expectation
    relevant: tuple[int, ...]
    tags: tuple[str, ...]

    @property
    def history_ids(self) -> tuple[int, ...]:
        return tuple(range(1, len(self.history) + 1))

    def initial_context(self) -> tuple[int, ...]:
        """The history exchange ids the live context starts with."""
        if self.context is not None:
            return self.context
        return self.history_ids


def _string_list(
    value: Any, where: str, *, allow_empty: bool = True
) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise CaseError(f"{where}: expected a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise CaseError(f"{where}: {item!r} is not a string")
        out.append(item)
    if not allow_empty and not out:
        raise CaseError(f"{where}: expected a non-empty list")
    return tuple(out)


def _message_ids(
    value: Any, where: str, *, history_size: int, allow_empty: bool = True
) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise CaseError(f"{where}: expected a list of history exchange ids")
    ids: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise CaseError(f"{where}: {item!r} is not an exchange id")
        if item > history_size:
            raise CaseError(
                f"{where}: exchange id {item} is not in the {history_size}-exchange history"
            )
        if item in ids:
            raise CaseError(f"{where}: exchange id {item} is repeated")
        ids.append(item)
    if not allow_empty and not ids:
        raise CaseError(f"{where}: expected at least one exchange id")
    return tuple(ids)


def _expectation(raw: Any, where: str) -> Expectation:
    if not isinstance(raw, Mapping):
        raise CaseError(f"{where}: expected a mapping")
    unknown = sorted(set(raw) - set(_EXPECT_KEYS))
    if unknown:
        raise CaseError(f"{where}: unknown key(s) {', '.join(unknown)}")
    contains = _string_list(raw.get("contains"), f"{where}.contains", allow_empty=False)
    not_contains = _string_list(raw.get("not_contains"), f"{where}.not_contains")
    regex = raw.get("regex", "")
    if not isinstance(regex, str):
        raise CaseError(f"{where}.regex: expected a string")
    if regex:
        try:
            re.compile(regex)
        except re.error as exc:
            raise CaseError(f"{where}.regex: {exc}") from exc
    ignore_case = raw.get("ignore_case", True)
    if not isinstance(ignore_case, bool):
        raise CaseError(f"{where}.ignore_case: expected true or false")
    if not contains and not not_contains and not regex:
        raise CaseError(
            f"{where}: needs at least one of contains, not_contains or regex"
        )
    return Expectation(
        contains=contains,
        not_contains=not_contains,
        regex=regex,
        ignore_case=ignore_case,
    )


def _history(raw: Any, where: str) -> tuple[Exchange, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise CaseError(f"{where}: expected a list of user/assistant exchanges")
    exchanges: list[Exchange] = []
    for index, item in enumerate(raw, start=1):
        spot = f"{where}[{index}]"
        if not isinstance(item, Mapping):
            raise CaseError(f"{spot}: expected a mapping with user and assistant")
        unknown = sorted(set(item) - set(_EXCHANGE_KEYS))
        if unknown:
            raise CaseError(f"{spot}: unknown key(s) {', '.join(unknown)}")
        user = item.get("user")
        assistant = item.get("assistant")
        if not isinstance(user, str) or not user.strip():
            raise CaseError(f"{spot}.user: expected a non-empty string")
        if not isinstance(assistant, str):
            raise CaseError(f"{spot}.assistant: expected a string")
        at = item.get("at", "")
        if not isinstance(at, str) or (at and not at.strip()):
            raise CaseError(f"{spot}.at: expected a non-empty timestamp string")
        exchanges.append(Exchange(user=user, assistant=assistant, at=at))
    return tuple(exchanges)


def _one_case(raw: Any, where: str) -> Case:
    if not isinstance(raw, Mapping):
        raise CaseError(f"{where}: expected a mapping")
    unknown = sorted(set(raw) - set(_CASE_KEYS))
    if unknown:
        raise CaseError(f"{where}: unknown key(s) {', '.join(unknown)}")
    identifier = raw.get("id")
    if not isinstance(identifier, str) or not identifier.strip():
        raise CaseError(f"{where}.id: expected a non-empty string")
    where = f"case {identifier!r}"
    history = _history(raw.get("history"), f"{where}.history")
    history_size = len(history)
    context_raw = raw.get("context")
    context: tuple[int, ...] | None
    if context_raw is None:
        context = None
    else:
        context = _message_ids(
            context_raw, f"{where}.context", history_size=history_size
        )
    messages = _string_list(raw.get("messages"), f"{where}.messages", allow_empty=False)
    for message in messages:
        if not message.strip():
            raise CaseError(f"{where}.messages: a task message is empty")
    if "expect" not in raw:
        raise CaseError(f"{where}.expect: is required")
    expect = _expectation(raw.get("expect"), f"{where}.expect")
    relevant_raw = raw.get("relevant")
    relevant = (
        ()
        if relevant_raw is None
        else _message_ids(relevant_raw, f"{where}.relevant", history_size=history_size)
    )
    tags = _string_list(raw.get("tags"), f"{where}.tags")
    return Case(
        id=identifier,
        history=history,
        context=context,
        messages=messages,
        expect=expect,
        relevant=relevant,
        tags=tags,
    )


def load_cases(path: Path) -> tuple[Case, ...]:
    """Read one YAML case file into validated cases.

    Raises:
        CaseError: If the file is missing or unreadable, the version is not
            this build's, or any case fails validation.
    """
    if not path.is_file():
        raise CaseError(f"no cases file at {path}")
    yaml = YAML(typ="safe")
    try:
        document = yaml.load(path.read_text(encoding="utf-8"))
    except (YAMLError, OSError) as exc:
        raise CaseError(f"cannot read {path}: {exc}") from exc
    if not isinstance(document, Mapping):
        raise CaseError(f"{path}: expected a mapping at the top level")
    unknown = sorted(set(document) - {"version", "cases"})
    if unknown:
        raise CaseError(f"{path}: unknown key(s) {', '.join(unknown)}")
    version = document.get("version", CASES_VERSION)
    if isinstance(version, bool) or version != CASES_VERSION:
        raise CaseError(
            f"{path}: version {version!r} is not this build's format ({CASES_VERSION})"
        )
    raw_cases = document.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise CaseError(f"{path}: cases must be a non-empty list")
    cases: list[Case] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_cases, start=1):
        case = _one_case(raw, f"cases[{index}]")
        if case.id in seen:
            raise CaseError(f"{path}: case id {case.id!r} is repeated")
        seen.add(case.id)
        cases.append(case)
    return tuple(cases)


def evaluate_expectation(expect: Expectation, text: str) -> tuple[bool, list[str]]:
    """Whether *text* satisfies *expect*, and the checks that failed."""
    haystack = text.casefold() if expect.ignore_case else text
    failed: list[str] = []
    for needle in expect.contains:
        wanted = needle.casefold() if expect.ignore_case else needle
        if wanted not in haystack:
            failed.append(f"missing {needle!r}")
    for needle in expect.not_contains:
        unwanted = needle.casefold() if expect.ignore_case else needle
        if unwanted in haystack:
            failed.append(f"contains {needle!r}")
    if expect.regex:
        flags = re.IGNORECASE if expect.ignore_case else 0
        if re.search(expect.regex, text, flags) is None:
            failed.append(f"does not match /{expect.regex}/")
    return (not failed), failed
