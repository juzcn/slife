"""The `message_granularity` kind's settings: what one of its definitions may write.

The kind's own definition fields; `compact_at` is the `messages.live_context`
surface's shared parameter, not a policy's.
"""

from __future__ import annotations

from dataclasses import dataclass

from slife.libs.harness.async_tasks import CHANNEL as ASYNC_TOOL_CHANNEL
from slife.libs.host.section import Field, bound, read_int, read_list, read_number
from slife.libs.plugin.vocabulary import AGENT_TASK_CHANNEL


@dataclass(frozen=True)
class MessageGranularitySettings:
    """The `message_granularity` kind's settings.

    * `ceiling` — the fraction of the prompt budget the live context may take.
    * `recall_page_limit` — how many candidates each leg of a recall retrieves.
    * `min_similarity` — the similarity floor a measured candidate must reach.
    * `rerank_min_score` — the cross-encoder floor.
    * `decision_output` — the decision model's answer allowance per page: the
      most tokens one decision call may generate (the model server's per-call
      `max_tokens`), and what paging reserves for that answer out of the page
      budget.  A message-granularity page can show hundreds of messages, so the
      keep-list can be a few thousand tokens; `1024` was sized for turn-sized
      pages.
    * `exclude_channels` — the channels whose delivery is a background result
      (a one-shot result), not new input: a folded delivery on one of them
      leaves the boundary's selection standing.  Each entry matches the channel
      exactly or as its `name:` prefix (`async-tool:<tool>` for `async-tool`).
    * `exclude_types` — the `type` values of a leading `[Name:{…}]` marker whose
      message is a result or a notice rather than new input: a folded delivery
      carrying one leaves the boundary's selection standing.  Shipped:
      `task_response` (a task's result), `cancel_task` (a task withdrawn) and
      `broadcast` (a fire-and-forget event); a task request, task input,
      approval or ordinary message still re-decides.

    Document rows always carry the full message; paging is by the message — a
    message is never split, an over-budget one gets its own page.
    """

    ceiling: float = 0.8
    recall_page_limit: int = 80
    min_similarity: float = 0.52
    rerank_min_score: float = 0.3
    decision_output: int = 4096
    exclude_channels: tuple[str, ...] = (ASYNC_TOOL_CHANNEL, AGENT_TASK_CHANNEL)
    exclude_types: tuple[str, ...] = ("task_response", "cancel_task", "broadcast")


#: The fields a `message_granularity` definition may write.
FIELDS: tuple[Field, ...] = (
    Field(
        "ceiling",
        read_number,
        check=bound(
            lambda fraction: 0 < fraction <= 1,
            "{value} is not a window fraction (0 < ceiling <= 1)",
        ),
    ),
    Field(
        "recall_page_limit",
        read_int,
        check=bound(lambda page: page >= 1, "{value} recalls nothing"),
    ),
    Field(
        "min_similarity",
        read_number,
        check=bound(
            lambda score: 0 <= score <= 1,
            "{value} is not a similarity (0-1)",
        ),
    ),
    Field(
        "rerank_min_score",
        read_number,
        check=bound(
            lambda score: 0 <= score <= 1,
            "{value} is not a score (0-1)",
        ),
    ),
    Field(
        "decision_output",
        read_int,
        check=bound(lambda tokens: tokens >= 0, "{value} is negative"),
    ),
    Field(
        "exclude_channels",
        read_list,
        check=bound(
            lambda names: all(name.strip() == name and name for name in names),
            "{value!r} is not a list of channel names",
        ),
    ),
    Field(
        "exclude_types",
        read_list,
        check=bound(
            lambda types: all(kind.strip() == kind and kind for kind in types),
            "{value!r} is not a list of marker types",
        ),
    ),
)
