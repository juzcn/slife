"""The `model_managed` kind through the agent server and the context plugin.

One run over the real servers: the model calls `_context_view` with no
arguments, receives the view's index as the tool result, and answers.  The
advertised harness tools are the model-managed pair; the decision seams are
never called.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from fastmcp import Client

from slife.libs.agent.messages import StreamChatResult, ToolCall
from slife.libs.host.config import DEFAULT_AGENT, default_config
from slife.libs.host.paths import DATA_ENV_VAR
from slife.libs.live_context.kinds.model_managed import MODEL_MANAGED
from slife.plugins.agent.server import build_server as build_agent
from slife.plugins.context.server import build_server as build_context
from slife.plugins.toolhub.server import build_server as build_hub
from tests.fakes import (
    FakeBackend,
    ScriptedTurn,
    StubEmbedder,
    a_home,
    plugin_transports,
    wait_until_settled,
    with_tool_load,
)

pytestmark = pytest.mark.unit


class _NeverAsked:
    """A decision seam the model-managed kind must never call."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append(args)
        raise AssertionError("the decision model was asked by the model_managed kind")


def _config() -> Any:
    """The default config with model_managed selected at a small prompt window."""
    base = default_config()
    provider = base.providers["deepseek"]
    shipped = provider.models["deepseek-flash"]
    config = replace(
        base,
        providers={
            "deepseek": replace(
                provider,
                models={
                    "deepseek-flash": replace(
                        shipped, context_window=4000, max_tokens=None
                    )
                },
            )
        },
    )
    surface = config.context_config.surfaces["messages.live_context"]
    config = replace(
        config,
        context_config=replace(
            config.context_config,
            surfaces={
                **config.context_config.surfaces,
                "messages.live_context": replace(
                    surface,
                    selected=MODEL_MANAGED.name,
                    policies={**surface.policies, MODEL_MANAGED.name: MODEL_MANAGED},
                ),
            },
        ),
    )
    old = surface.policies[surface.selected].required_tools()
    load = config.tool_load_policy
    autoload = (
        tuple(name for name in load.settings.autoload if name not in old)
        + MODEL_MANAGED.required_tools()
    )
    return with_tool_load(config, autoload=autoload)


@pytest.mark.asyncio
async def test_a_run_lists_the_view_and_never_asks_a_decision_model(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = _config()
    call = ToolCall(id="c1", name="_context_view", arguments={})
    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(tool_calls=(call,), stop_reason="tool_calls")
        ),
        ScriptedTurn(result=StreamChatResult(text="done", stop_reason="stop")),
    )
    never = _NeverAsked()
    holder: dict[str, Any] = {}
    hub_client = Client(
        build_hub(
            cfg,
            transports=plugin_transports(
                cfg, {"agent": lambda settings: holder["server"]}
            ),
            embedder=StubEmbedder(),
        )
    )
    context_client = Client(
        build_context(
            cfg,
            embedder=StubEmbedder(),
            ask=never,
            select=never,
            screen=never,
        )
    )
    server = build_agent(
        cfg,
        backend=backend,
        context_client=context_client,
        hub_client=hub_client,
    )
    holder["server"] = server
    async with hub_client, context_client:
        await wait_until_settled(hub_client)
        async with Client(server) as client:
            answer = await client.call_tool(
                "send_message",
                {
                    "agent": DEFAULT_AGENT,
                    "prompt": "look something up",
                    "channel": "tui",
                },
            )
    assert answer.data["text"] == "done"
    assert never.calls == []
    names = {spec.name for spec in backend.calls[0][1]}
    assert {"_context_view", "_context_fit"} <= names
    assert not names & {"_context_select", "_context_trim"}
    texts = [str(message.content) for message in backend.calls[-1][0]]
    assert any("VIEW:" in text for text in texts), "the listing reached the model"
    assert any("hard bound" in text for text in texts)
