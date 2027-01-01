"""The `input` surface contract: how channel inputs and answers enter the messages.

**One kind, one library package.**  Each strategy for writing inputs and answers
into the conversation lives in its own package under `kinds/`; shared code
imports this contract and the registry, never a kind package directly.  The
selected policy owns every choice that folds or does not fold the message
stream:

* whether the conversation opens with the fixed `user.j2` user message;
* which harness tools the policy writes pairs with (`required_tools`), and so
  which names `tool_schema.tool_load.autoload` must hold and the catalogue lets
  through to the model;
* how a delivered input is written (`input_messages`) and whether it arrives as
  a harness tool call (`input_tool`) or as a message of its own;
* how a run's final answer closes (`answer_messages`) and how a failed or
  interrupted run's note closes it (`note_messages`).

The policies are pure values: they read no store, call no model and know no
clock.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from slife.libs.agent.messages import Message, ToolCall


class InputPolicy(Protocol):
    """One named `input` policy definition: how inputs and answers are folded."""

    @property
    def name(self) -> str:
        """The definition's name, as `input.policy` spells it."""
        ...

    @property
    def kind(self) -> str:
        """The implementation's name, as `kind:` in a definition spells it."""
        ...

    @property
    def settings(self) -> Any:
        """The definition's parameters — the kind's own settings dataclass."""
        ...

    def required_tools(self) -> tuple[str, ...]:
        """The harness tool names this policy owns: autoload, visible, served."""
        ...

    def model_visible_tools(self) -> tuple[str, ...]:
        """The harness tool names the catalogue must let through to the model."""
        ...

    def opening_user_message(self, *, task: bool = False) -> str | None:
        """The fixed opening user text, or None when the conversation has none.

        `task` asks for the agent-task variant: one task run whose input is the
        task description and whose final reply is the task result.
        """
        ...

    def input_tool(self) -> str | None:
        """The tool whose call delivers an input, or None for a direct message."""
        ...

    def input_messages(
        self,
        *,
        text: str,
        channel: str,
        lead: str = "",
        attach: Sequence[dict[str, Any]] = (),
        at: str,
        call: ToolCall | None = None,
    ) -> list[Message]:
        """The messages one delivered input is written as.

        `text` is the input itself and `lead` the per-run `[RUN-PROMPT:{…}]`
        prefix to put in front of it; `attach` are media content parts carried
        with the input; `at` stamps the written messages.  `call` is the harness
        call already executed for a delivery through `input_tool`, when there
        is one.
        """
        ...

    def answer_messages(
        self,
        *,
        text: str,
        thinking: str,
        reasoning: Mapping[str, Any] | None,
        at: str,
    ) -> list[Message]:
        """The messages a run's final answer closes with."""
        ...

    def note_messages(self, note: str, *, at: str) -> list[Message]:
        """The messages a failed or interrupted run closes with."""
        ...

    def is_input_message(self, message: Message) -> bool:
        """Whether *message* carries a delivered input (where the lead lives)."""
        ...

    def history_rows(self, user: str, assistant: str, tag: str) -> list[dict[str, Any]]:
        """One past exchange as message bodies seeded into a conversation's store."""
        ...

    def restored_messages(self, messages: Sequence[Message]) -> list[Message]:
        """Saved messages put into this strategy's shape for the model request.

        **`messages.db` is strategy-agnostic**: it stores native LLM messages
        whichever `input` policy wrote them.  When a conversation is rendered
        for the model under this policy — after a restart that switched
        strategies, or for rows left by the other strategy in a running
        conversation — the saved rows (those carrying a row id, `mid`) are put
        through this method: `basic` unwraps the other strategy's input/answer
        harness pairs into plain messages, `as_tool_pairs` folds the other
        strategy's plain user/assistant messages into pairs.  The fixed head
        and the running run's messages carry no row id and are not passed
        here.  Rows already in this strategy's shape come back unchanged.
        """
        ...


def adapt_saved(policy: InputPolicy, messages: Sequence[Message]) -> list[Message]:
    """*messages* with each contiguous run of saved (id-carrying) rows adapted.

    The projection a model call is sent: the fixed head and the running run's
    own messages carry no live id (`mid`) and pass through; every run of saved
    messages goes through `policy.restored_messages`.  Rendering is
    deterministic so repeated calls (and the provider's prompt cache) see the
    same request for the same history.
    """
    out: list[Message] = []
    block: list[Message] = []
    for message in messages:
        if message.mid:
            block.append(message)
            continue
        if block:
            out.extend(policy.restored_messages(block))
            block = []
        out.append(message)
    if block:
        out.extend(policy.restored_messages(block))
    return out
