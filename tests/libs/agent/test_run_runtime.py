"""The run runtime: the middle both run-running servers are built on.

Everything is driven by doubles at the runtime's protocol seams — the context
store's `call_tool`, and `open_server`/`open_backend` — so the claims are about
how an answer is read and how the caches are keyed, not about a live daemon.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fakes import FakeBackend, text_turn

from slife.clients.model import MCPBackend
from slife.libs.agent.messages import Message, Usage
from slife.libs.agent.runtime import ModelRef, RunRuntime
from slife.libs.agent.tools import ToolRegistry
from slife.libs.host.config import (
    CONTEXT_SERVER_NAME,
    TOOLHUB_SERVER_NAME,
    default_config,
)
from slife.libs.live_context.contract import measured_tokens
from slife.libs.plugin.protocol import UnreadableAnswer

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

IDENTITY = ("jack", "")
REF = ModelRef(
    "deepseek/deepseek-flash",
    "deepseek",
    "openai-completions",
    "deepseek-flash",
)


class Store:
    """A context plugin answering by tool name, and remembering what it asked."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        return SimpleNamespace(data=self.answers[name])


def wired(store: Store) -> RunRuntime:
    return RunRuntime(default_config(), context_client=store)


# ── restore ─────────────────────────────────────────────────────────────────


async def test_restore_dispatches_to_the_selected_kind_and_reads_its_answer() -> None:
    stored = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "protocol"},
        {
            "role": "tool",
            "content": "hello",
            "tool_call_id": "_harness_check_new_input_1",
            "_mid": "3",
        },
    ]
    store = Store(
        restore={
            "messages": stored,
            "state": {"kept": [3]},
            "rows": [{"message_id": 3, "context_tokens": 42}],
            "missing": [],
            "unreadable": [],
        }
    )
    runtime = wired(store)
    head = [Message(role="system", content="sys"), Message(role="user", content="protocol")]

    restored = await runtime.restore(IDENTITY, head)

    name, arguments = store.calls[0]
    assert name == "restore"
    assert arguments == {
        "agent": "jack",
        "subagent": "",
        "messages": [message.to_wire() for message in head],
    }
    assert [m.role for m in restored.messages] == ["system", "user", "tool"]
    assert restored.messages[-1].mid == "3"
    assert restored.state.kept == [3]
    assert restored.context_tokens == 42


async def test_restore_refuses_an_answer_it_cannot_read() -> None:
    store = Store(restore={"messages": "not a list", "state": {"kept": []}})
    with pytest.raises(UnreadableAnswer):
        await wired(store).restore(
            IDENTITY, [Message(role="system", content="sys")]
        )


async def test_the_context_figure_falls_back_to_the_saved_measurement() -> None:
    """A run with no completed call yet has no figure of its own."""
    live = SimpleNamespace(last_usage=Usage(prompt_tokens=300, completion_tokens=50))
    empty = SimpleNamespace(last_usage=Usage())

    assert measured_tokens(live, 999) == 350
    assert measured_tokens(empty, 999) == 999
    assert measured_tokens(None, 999) == 999


# ── the model ────────────────────────────────────────────────────────────────


async def test_the_cache_shares_a_client_and_keys_each_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One connection per model server, one backend per reference, one key per
    conversation — and the key is a view, not a split of the cache."""
    import slife.libs.agent.runtime as runtime_module

    opened: list[tuple[str, str]] = []
    client = SimpleNamespace(name="client")

    async def fake_open(
        url: str,
        model: str,
        *,
        provider: str = "",
        name: str = "mcp",
        server_name: str = "",
    ) -> tuple[Any, MCPBackend]:
        opened.append((url, name))
        return client, MCPBackend(client, model, provider=provider, name=name)

    monkeypatch.setattr(runtime_module, "open_backend", fake_open)
    runtime = RunRuntime(default_config())

    first = await runtime.model(("jack", ""), REF)
    again = await runtime.model(("jack", ""), REF)
    other = await runtime.model(("jill", ""), REF)

    assert len(opened) == 1, "one connection for one model server"
    assert first._client is again._client is other._client  # type: ignore[attr-defined]
    assert first is not again, "each conversation gets its own view"
    assert first._key == ("jack", "")  # type: ignore[attr-defined]
    assert other._key == ("jill", "")  # type: ignore[attr-defined]

    elsewhere = ModelRef("deepseek/other", "deepseek", "openai-completions", "other")
    another = await runtime.model(("jack", ""), elsewhere)
    assert len(opened) == 1, "one connection per model server, even for a second model"
    assert another._client is first._client  # type: ignore[attr-defined]
    assert another is not first, "a second reference is a second backend"
    assert another.name == elsewhere.reference  # type: ignore[attr-defined]
    assert first.name == REF.reference  # type: ignore[attr-defined]


async def test_an_injected_backend_is_returned_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test's backend has no model server to name a conversation to."""
    import slife.libs.agent.runtime as runtime_module

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the model cache must not be reached")

    monkeypatch.setattr(runtime_module, "open_backend", refuse)
    backend = FakeBackend(text_turn("ok"))
    runtime = RunRuntime(default_config(), backend=backend)

    assert await runtime.model(IDENTITY, REF) is backend


# ── the peers, and the loop's construction ───────────────────────────────────


async def test_each_endpoint_gets_its_own_context_and_hub_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**The address is read per call, and the cache is keyed by it.**"""
    import slife.libs.agent.runtime as runtime_module

    opened: list[tuple[str, str]] = []

    async def fake_open(url: str, *, name: str, **_kwargs: Any) -> Any:
        opened.append((url, name))
        return SimpleNamespace(name=name, url=url)

    monkeypatch.setattr(runtime_module, "open_server", fake_open)

    def home(port: int) -> Any:
        return SimpleNamespace(
            server=lambda name: SimpleNamespace(url=f"http://127.0.0.1:{port}/{name}")
        )

    current = [home(1)]
    runtime = RunRuntime(default_config(), source=lambda: current[0])

    first = await runtime.memory()
    assert first is await runtime.memory()
    first_hub = await runtime.hub()

    current[0] = home(2)
    second = await runtime.memory()
    second_hub = await runtime.hub()

    assert first is not second
    assert first_hub is not second_hub
    assert [url for url, _name in opened] == [
        "http://127.0.0.1:1/context",
        "http://127.0.0.1:1/toolhub",
        "http://127.0.0.1:2/context",
        "http://127.0.0.1:2/toolhub",
    ]
    assert [name for _url, name in opened] == [
        CONTEXT_SERVER_NAME,
        TOOLHUB_SERVER_NAME,
        CONTEXT_SERVER_NAME,
        TOOLHUB_SERVER_NAME,
    ]


async def test_close_lets_its_peers_reopen_and_leaves_injected_ones_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A closed client must also be forgotten, or the next session is handed
    one already shut; an injected client belongs to whoever handed it in."""
    import slife.libs.agent.runtime as runtime_module

    opened: list[str] = []
    closed: list[Any] = []

    async def fake_open(url: str, *, name: str, **_kwargs: Any) -> Any:
        opened.append(name)
        return SimpleNamespace(name=name)

    async def fake_close(client: Any) -> None:
        closed.append(client)

    monkeypatch.setattr(runtime_module, "open_server", fake_open)
    monkeypatch.setattr(runtime_module, "close_server", fake_close)
    runtime = RunRuntime(default_config())

    memory = await runtime.memory()
    hub = await runtime.hub()
    await runtime.close()

    assert opened == [CONTEXT_SERVER_NAME, TOOLHUB_SERVER_NAME]
    assert closed == [memory, hub]

    again = await runtime.memory()
    assert again is not memory
    assert opened.count(CONTEXT_SERVER_NAME) == 2

    injected_context = SimpleNamespace(name="injected-context")
    injected_hub = SimpleNamespace(name="injected-hub")
    given = RunRuntime(
        default_config(),
        context_client=injected_context,
        hub_client=injected_hub,
    )
    assert await given.memory() is injected_context
    assert await given.hub() is injected_hub
    closed.clear()
    await given.close()
    assert closed == [], "an injected client is not this runtime's to close"


async def test_make_loop_opens_the_model_before_tools_and_refreshes_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The initial list and the per-call refresh are two asks."""
    import slife.libs.agent.runtime as runtime_module

    client = SimpleNamespace(name="client")

    async def fake_open(
        url: str,
        model: str,
        *,
        provider: str = "",
        name: str = "mcp",
        server_name: str = "",
    ) -> tuple[Any, MCPBackend]:
        return client, MCPBackend(client, model, provider=provider, name=name)

    monkeypatch.setattr(runtime_module, "open_backend", fake_open)
    asked: list[str] = []

    def factory(label: str):
        async def build() -> ToolRegistry:
            asked.append(label)
            return ToolRegistry([])

        return build

    runtime = RunRuntime(default_config(), backend=FakeBackend(text_turn("done")))
    loop = await runtime.make_loop(
        IDENTITY,
        REF,
        factory("first"),
        refresh=factory("again"),
    )

    assert asked == ["first"]
    result = await loop.run([])
    assert result.text == "done"
    assert asked == ["first", "again"]
