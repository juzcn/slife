"""`context.yaml`: a home's context surfaces, each with its own selected policy."""

from __future__ import annotations

from pathlib import Path

import pytest

from slife.libs.host.config import ConfigError, load, load_cached
from slife.libs.host.context_config import (
    CONTEXT_CONFIG_NAME,
    ContextConfigError,
    load_context_config,
)
from slife.libs.tool_load import DEFAULT_TOOL_LOAD, required_autoload
from slife.libs.tool_result import DEFAULT_TOOL_RESULT_BYTES, MIN_TOOL_RESULT_BYTES
from tests.fakes import A_HOME_CONFIG

pytestmark = pytest.mark.unit

MINIMAL = """\
version: 2
input:
  policy: as_tool_pairs
  policies:
    basic:
      kind: basic
    as_tool_pairs:
      kind: as_tool_pairs
tool_schema:
  tool_load:
    policy: default
    policies:
      default:
        kind: autoload_unload
messages:
  tool_result:
    policy: keep_head_dump
    policies:
      keep_head_dump:
        kind: keep_head_dump
  live_context:
    policy: message_granularity
    policies:
      message_granularity:
        kind: message_granularity
"""

VALID = """\
version: 2
input:
  policy: as_tool_pairs
  policies:
    basic:
      kind: basic
    as_tool_pairs:
      kind: as_tool_pairs
tool_schema:
  tool_load:
    policy: default
    policies:
      default:
        kind: autoload_unload
        threshold: 50
messages:
  tool_result:
    policy: head
    policies:
      head:
        kind: keep_head_dump
        bytes: 4096
  live_context:
    compact_at: 0.75
    decision_thinking: enabled
    keyword_weight: 1.5
    policy: message_granularity
    policies:
      message_granularity:
        kind: message_granularity
        ceiling: 0.8
        exclude_channels: [async-tool, wechat]
        exclude_types: [task_response]
      message_granularity_tight:
        kind: message_granularity
        ceiling: 0.6
        recall_page_limit: 120
trace:
  enabled: true
  path: runtime/context-trace
eval:
  policies: [message_granularity, message_granularity_tight]
  ceiling_sweep: [0.5, 0.8]
  out: runtime/report.json
"""


def _write(home: Path, text: str) -> Path:
    path = home / CONTEXT_CONFIG_NAME
    path.write_text(text, encoding="utf-8")
    return path


def test_a_context_file_loads_its_surfaces_and_defaults(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    path = _write(home, VALID)
    loaded = load_context_config(path)
    assert loaded.path == path
    assert sorted(loaded.surfaces) == [
        "input",
        "messages.live_context",
        "messages.tool_result",
        "tool_schema.tool_load",
    ]
    assert loaded.input_policy().name == "as_tool_pairs"
    assert loaded.input_policy().kind == "as_tool_pairs"
    assert tuple(sorted(loaded.surfaces["input"].policies)) == (
        "as_tool_pairs",
        "basic",
    )
    assert loaded.tool_load_policy().name == "default"
    assert loaded.tool_load_policy().kind == "autoload_unload"
    assert loaded.tool_load_policy().settings.threshold == 50
    assert loaded.tool_load_policy().settings.autoload == required_autoload(
        loaded.messages_policy(), loaded.input_policy()
    )
    assert loaded.tool_result_policy().name == "head"
    assert loaded.tool_result_policy().kind == "keep_head_dump"
    assert loaded.tool_result_policy().settings.bytes == 4096
    assert tuple(sorted(loaded.surfaces["messages.live_context"].policies)) == (
        "message_granularity",
        "message_granularity_tight",
    )
    base = loaded.messages_named("message_granularity")
    tight = loaded.messages_named("message_granularity_tight")
    assert base.kind == "message_granularity" and tight.kind == "message_granularity"
    assert base.settings.ceiling == 0.8
    assert base.settings.recall_page_limit == 80
    assert base.settings.exclude_channels == ("async-tool", "wechat")
    assert base.settings.exclude_types == ("task_response",)
    assert tight.settings.ceiling == 0.6
    assert tight.settings.recall_page_limit == 120
    assert tight.settings.exclude_channels == ("async-tool", "agent-task")
    assert tight.settings.exclude_types == ("task_response", "cancel_task", "broadcast")
    assert loaded.messages_compact_at() == 0.75, "the surface setting is shared"
    assert loaded.messages_decision_thinking() == "enabled"
    assert loaded.messages_keyword_weight() == 1.5
    assert not hasattr(base.settings, "compact_at")
    assert not hasattr(tight.settings, "compact_at")
    assert not hasattr(base.settings, "decision_thinking")
    assert not hasattr(tight.settings, "decision_thinking")
    assert not hasattr(base.settings, "keyword_weight")
    assert not hasattr(tight.settings, "keyword_weight")
    assert loaded.trace.enabled is True
    assert loaded.trace_root(home) == home / "runtime" / "context-trace"
    assert loaded.eval.policies == ("message_granularity", "message_granularity_tight")
    assert loaded.eval.ceiling_sweep == (0.5, 0.8)
    assert loaded.eval_out(home) == home / "runtime" / "report.json"


def test_the_defaults_are_one_policy_per_surface(tmp_path: Path) -> None:
    path = _write(tmp_path, MINIMAL)
    loaded = load_context_config(path)
    assert loaded.tool_load_policy().settings.threshold == DEFAULT_TOOL_LOAD
    assert loaded.tool_load_policy().settings.autoload == required_autoload(
        loaded.messages_policy(), loaded.input_policy()
    )
    assert loaded.tool_result_policy().settings.bytes == DEFAULT_TOOL_RESULT_BYTES
    assert loaded.messages_policy().name == "message_granularity"
    assert loaded.messages_compact_at() == 0.9
    assert loaded.messages_decision_thinking() == "enabled"
    assert loaded.messages_keyword_weight() == 1.0
    assert loaded.trace.enabled is False
    assert loaded.eval.policies == ("message_granularity",)
    assert loaded.eval.input_policies == ()
    assert loaded.eval.ceiling_sweep == ()


def test_an_absent_eval_follows_the_defined_message_names(tmp_path: Path) -> None:
    """A home naming its only live_context policy something else loads without `eval:`."""
    path = _write(
        tmp_path,
        MINIMAL.replace(
            "  live_context:\n    policy: message_granularity\n    policies:\n"
            "      message_granularity:\n        kind: message_granularity\n",
            "  live_context:\n    policy: tight\n    policies:\n"
            "      tight:\n        kind: message_granularity\n        ceiling: 0.6\n",
        ),
    )
    loaded = load_context_config(path)
    assert loaded.eval.policies == ("tight",)
    assert loaded.messages_named("tight").settings.ceiling == 0.6


def test_a_missing_file_names_the_path(tmp_path: Path) -> None:
    path = tmp_path / CONTEXT_CONFIG_NAME
    with pytest.raises(ContextConfigError, match="no context.yaml") as caught:
        load_context_config(path)
    assert str(path) in str(caught.value)


def test_an_unknown_message_policy_is_refused_naming_the_defined_ones(
    tmp_path: Path,
) -> None:
    loaded = load_context_config(_write(tmp_path, VALID))
    with pytest.raises(
        ContextConfigError, match="'nope'.*defined: message_granularity"
    ):
        loaded.messages_named("nope")


@pytest.mark.parametrize(
    "text",
    [
        MINIMAL.replace("version: 2", "version: 1"),
        MINIMAL.replace("version: 2\n", "version: 2\nunknown: 1\n"),
        "version: 2\nmessages:\n  tool_result:\n    policy: keep_head_dump\n"
        "    policies:\n      keep_head_dump:\n        kind: keep_head_dump\n",
        MINIMAL.replace("tool_schema:\n", "tool_schema:\n  nope: {}\n"),
        MINIMAL.replace(
            "messages:\n  tool_result:\n    policy: keep_head_dump\n"
            "    policies:\n      keep_head_dump:\n        kind: keep_head_dump\n",
            "messages:\n",
        ),
        MINIMAL.replace(
            "messages:\n  tool_result:\n    policy: keep_head_dump\n"
            "    policies:\n      keep_head_dump:\n        kind: keep_head_dump\n",
            "messages:\n  nope: {}\n",
        ),
        MINIMAL.replace(
            "  tool_result:\n    policy: keep_head_dump\n    policies:\n"
            "      keep_head_dump:\n        kind: keep_head_dump\n",
            "",
        ),
        MINIMAL.replace(
            "    policies:\n      default:\n        kind: autoload_unload\n",
            "    policies: {}\n",
        ),
        MINIMAL.replace(
            "    policy: default\n    policies:\n      default:\n"
            "        kind: autoload_unload\n",
            "    policy: nope\n    policies:\n      default:\n"
            "        kind: autoload_unload\n",
        ),
        MINIMAL.replace("kind: autoload_unload", "kind: nope"),
        MINIMAL.replace("kind: keep_head_dump", "kind: nope"),
        MINIMAL.replace("kind: message_granularity", "kind: nope"),
        MINIMAL.replace(
            "        kind: autoload_unload\n",
            "        kind: autoload_unload\n        threshold: 0\n",
        ),
        MINIMAL.replace(
            "        kind: keep_head_dump\n",
            f"        kind: keep_head_dump\n        bytes: {MIN_TOOL_RESULT_BYTES - 1}\n",
        ),
        MINIMAL.replace(
            "        kind: keep_head_dump\n",
            f"        kind: keep_head_tail_dump\n        bytes: {MIN_TOOL_RESULT_BYTES - 1}\n",
        ),
        MINIMAL.replace(
            "        kind: keep_head_dump\n",
            "        kind: keep_head_dump\n        tokens: 8000\n",
        ),
        MINIMAL.replace(
            "        kind: message_granularity\n",
            "        kind: message_granularity\n        ceiling: 2\n",
        ),
        MINIMAL.replace(
            "        kind: message_granularity\n",
            "        kind: message_granularity\n        compact_at: -0.1\n",
        ),
        MINIMAL.replace(
            "        kind: message_granularity\n",
            "        kind: message_granularity\n        exclude_channels: ['']\n",
        ),
        MINIMAL.replace(
            "        kind: message_granularity\n",
            "        kind: message_granularity\n        exclude_channels: [' async-tool']\n",
        ),
        MINIMAL.replace(
            "        kind: message_granularity\n",
            "        kind: message_granularity\n        exclude_types: ['']\n",
        ),
        MINIMAL.replace(
            "        kind: message_granularity\n",
            "        kind: message_granularity\n        keyword_weight: 1.0\n",
        ),
        MINIMAL.replace(
            "  live_context:\n",
            "  live_context:\n    keyword_weight: -1\n",
        ),
        MINIMAL.replace(
            "  live_context:\n",
            "  live_context:\n    compact_at: -0.1\n",
        ),
        MINIMAL.replace(
            "  live_context:\n",
            "  live_context:\n    compact_at: 1.5\n",
        ),
        MINIMAL.replace(
            "  live_context:\n",
            "  live_context:\n    decision_thinking: sometimes\n",
        ),
        MINIMAL + "trace:\n  enabled: 'yes'\n",
        MINIMAL + "eval:\n  policies: [nope]\n",
        MINIMAL.replace(
            "  tool_load:\n    policy: default\n",
            "  tool_load:\n    policy: default\n    disable_tools: ['']\n",
        ),
        MINIMAL.replace(
            "  tool_load:\n    policy: default\n",
            "  tool_load:\n    policy: default\n    disable_tools: [_check_new_input]\n",
        ),
        MINIMAL.replace(
            "  tool_load:\n    policy: default\n",
            "  tool_load:\n    policy: default\n    disable_tools: [_context_select]\n",
        ),
        MINIMAL + "eval:\n  input_policies: [nope]\n",
        MINIMAL + "eval:\n  ceiling_sweep: [0]\n",
    ],
)
def test_a_bad_file_is_refused_with_its_path(tmp_path: Path, text: str) -> None:
    path = _write(tmp_path, text)
    with pytest.raises(ContextConfigError) as caught:
        load_context_config(path)
    assert str(path) in str(caught.value)


def test_the_load_policy_defaults_to_the_required_names(tmp_path: Path) -> None:
    """Without a list, the shipped default is the required set — no tools of ours.

    `tool_schema.tool_load.autoload` names the tools that start in the model's
    list, and a plugin's tools are not there by default.  What must be there is
    the set the system works by; a config that leaves one out is refused here
    rather than at the first run whose harness pair names a tool the request
    does not declare.
    """
    loaded = load_context_config(_write(tmp_path, MINIMAL))
    required = required_autoload(loaded.messages_policy(), loaded.input_policy())
    assert loaded.tool_load_policy().settings.autoload == required

    mine = (*required, "message_read", "serper__search")
    listed = "".join(f"        - {name}\n" for name in mine)
    loaded = load_context_config(
        _write(
            tmp_path,
            MINIMAL.replace(
                "        kind: autoload_unload\n",
                "        kind: autoload_unload\n        autoload:\n" + listed,
            ),
        )
    )
    assert loaded.tool_load_policy().settings.autoload == mine

    path = _write(
        tmp_path,
        MINIMAL.replace(
            "        kind: autoload_unload\n",
            "        kind: autoload_unload\n        autoload:\n        - message_read\n",
        ),
    )
    with pytest.raises(ContextConfigError, match="missing .*tool_search"):
        load_context_config(path)

    path = _write(
        tmp_path,
        MINIMAL.replace(
            "        kind: autoload_unload\n",
            "        kind: autoload_unload\n        autoload:\n        - ''\n",
        ),
    )
    with pytest.raises(ContextConfigError, match="cannot be blank"):
        load_context_config(path)


def test_disable_tools_refuses_the_harness_tools_of_every_defined_policy(
    tmp_path: Path,
) -> None:
    """A disable_tools name that *any* defined policy's pairs need is refused.

    Not only the selected policy's: `selecting()` (the eval lane's condition
    switch) can select another definition without re-reading the file, and its
    harness tools would then be disabled while its pairs declare them.
    """
    text = MINIMAL.replace(
        "  policy: as_tool_pairs\n",
        "  policy: basic\n",
    ).replace(
        "  tool_load:\n    policy: default\n",
        "  tool_load:\n    policy: default\n    disable_tools: [_check_new_input]\n",
    )
    with pytest.raises(ContextConfigError, match="cannot be disabled"):
        load_context_config(_write(tmp_path, text))


def test_tool_load_disable_tools_is_a_surface_setting(tmp_path: Path) -> None:
    """`disable_tools` sits beside `policy:`/`policies:`, not inside a definition.

    It is a general test switch that applies to whichever `tool_load` policy is
    selected; a policy definition is refused the key as unknown, and the
    harness tools the selected input / live_context policies write as pairs
    cannot be disabled.
    """
    text = MINIMAL.replace(
        "  tool_load:\n    policy: default\n",
        """  tool_load:
    policy: default
    disable_tools: [message_read, serper__search]
""",
    )
    loaded = load_context_config(_write(tmp_path, text))
    assert loaded.tool_load_settings().disable_tools == (
        "message_read",
        "serper__search",
    )
    assert not hasattr(loaded.tool_load_policy().settings, "disable_tools")
    chosen = loaded.selecting("messages.live_context", "message_granularity")
    assert chosen.tool_load_settings().disable_tools == (
        "message_read",
        "serper__search",
    )

    inside = load_context_config(
        _write(tmp_path, MINIMAL).with_name(CONTEXT_CONFIG_NAME)
    )
    assert inside.tool_load_settings().disable_tools == ()
    # A definition writing the surface key is refused as an unknown field.
    bad = _write(
        tmp_path,
        MINIMAL.replace(
            "        kind: autoload_unload\n",
            "        kind: autoload_unload\n        disable_tools: [x]\n",
        ),
    )
    with pytest.raises(ContextConfigError, match="unknown"):
        load_context_config(bad)


def test_the_result_policy_rounds_its_bytes_and_refuses_old_spellings(
    tmp_path: Path,
) -> None:
    loaded = load_context_config(_write(tmp_path, MINIMAL))
    assert loaded.tool_result_policy().settings.bytes == DEFAULT_TOOL_RESULT_BYTES

    at_floor = MINIMAL.replace(
        "        kind: keep_head_dump\n",
        f"        kind: keep_head_dump\n        bytes: {MIN_TOOL_RESULT_BYTES}\n",
    )
    assert (
        load_context_config(_write(tmp_path, at_floor))
        .tool_result_policy()
        .settings.bytes
        == MIN_TOOL_RESULT_BYTES
    )
    old = _write(
        tmp_path,
        MINIMAL.replace(
            "        kind: keep_head_dump\n",
            "        kind: keep_head_dump\n        tokens: 8000\n",
        ),
    )
    with pytest.raises(ContextConfigError, match="is now `bytes`"):
        load_context_config(old)


def test_the_head_tail_tool_result_kind_loads_and_selects(tmp_path: Path) -> None:
    text = MINIMAL.replace(
        "  tool_result:\n    policy: keep_head_dump\n    policies:\n"
        "      keep_head_dump:\n        kind: keep_head_dump\n",
        "  tool_result:\n    policy: head_tail\n    policies:\n"
        "      head_tail:\n        kind: keep_head_tail_dump\n        bytes: 8192\n",
    )
    loaded = load_context_config(_write(tmp_path, text))
    policy = loaded.tool_result_policy()
    assert policy.name == "head_tail"
    assert policy.kind == "keep_head_tail_dump"
    assert policy.settings.bytes == 8192


def test_tool_result_definitions_keep_their_own_bytes(tmp_path: Path) -> None:
    """The two shipped kinds each hold their own `bytes`; selecting switches it."""
    text = MINIMAL.replace(
        "  tool_result:\n    policy: keep_head_dump\n    policies:\n"
        "      keep_head_dump:\n        kind: keep_head_dump\n",
        "  tool_result:\n    policy: keep_head_dump\n    policies:\n"
        "      keep_head_dump:\n        kind: keep_head_dump\n        bytes: 4096\n"
        "      keep_head_tail_dump:\n        kind: keep_head_tail_dump\n"
        "        bytes: 8192\n",
    )
    loaded = load_context_config(_write(tmp_path, text))
    assert loaded.tool_result_policy().settings.bytes == 4096
    definitions = loaded.surfaces["messages.tool_result"].policies
    assert definitions["keep_head_dump"].settings.bytes == 4096
    assert definitions["keep_head_tail_dump"].settings.bytes == 8192
    chosen = loaded.selecting("messages.tool_result", "keep_head_tail_dump")
    assert chosen.tool_result_policy().settings.bytes == 8192


def test_load_resolves_the_selected_message_policy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "slife.yaml").write_text(A_HOME_CONFIG, encoding="utf-8")
    _write(
        home,
        VALID.replace(
            "    policy: message_granularity\n",
            "    policy: message_granularity_tight\n",
        ),
    )
    config = load(home / "slife.yaml")
    assert config.messages_policy.name == "message_granularity_tight"
    assert config.messages_policy.settings.ceiling == 0.6
    assert config.messages_policy.settings.recall_page_limit == 120
    assert config.messages_compact_at == 0.75
    assert config.messages_decision_thinking == "enabled"
    assert config.messages_keyword_weight == 1.5
    assert config.tool_load_policy.name == "default"
    assert config.tool_load_policy.settings.threshold == 50
    assert config.tool_result_policy.name == "head"
    assert config.tool_result_policy.settings.bytes == 4096


def test_an_undefined_selection_is_refused_at_load(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "slife.yaml").write_text(A_HOME_CONFIG, encoding="utf-8")
    _write(
        home, VALID.replace("    policy: message_granularity\n", "    policy: nope\n")
    )
    with pytest.raises(ConfigError, match="'nope'.*defined: message_granularity"):
        load(home / "slife.yaml")


def test_a_home_without_context_yaml_is_refused_at_load(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "slife.yaml").write_text(A_HOME_CONFIG, encoding="utf-8")
    with pytest.raises(ConfigError, match="no context.yaml"):
        load(home / "slife.yaml")


def test_editing_context_yaml_waits_for_a_restart(tmp_path: Path) -> None:
    """A context policy switch or edit takes a restart, not a hot reload.

    `context.yaml` is read once per home and kept for the process's life, so a
    running stack keeps the policies it started with; a fresh `load()` — what
    a restart does — sees the edit.
    """
    home = tmp_path / "home"
    home.mkdir()
    slife = home / "slife.yaml"
    slife.write_text(A_HOME_CONFIG, encoding="utf-8")
    _write(home, VALID)
    first = load_cached(slife)
    assert first.messages_policy.settings.ceiling == 0.8
    assert load_cached(slife) is first
    _write(home, VALID.replace("ceiling: 0.8", "ceiling: 0.7"))
    assert load_cached(slife) is first, "a running stack keeps the old policy"
    assert load(slife).messages_policy.settings.ceiling == 0.7


def test_an_absolute_trace_path_is_kept(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    absolute = tmp_path / "elsewhere"
    path = _write(
        home,
        MINIMAL + f"trace:\n  path: '{absolute.as_posix()}'\n",
    )
    assert load_context_config(path).trace_root(home) == absolute


def test_the_selected_policys_harness_tools_are_added_to_autoload(
    tmp_path: Path,
) -> None:
    """The selected kind decides which harness tools `autoload` receives.

    A home selecting `message_granularity` gets its two parameterless tools
    (`_context_select`, `_context_trim`) added by the loader from the selected
    policy's `required_tools()`; a written `autoload` needs to name neither.
    An `autoload` listing a harness name the policy does not provide is
    refused: harness names are the system's.  The kind's own definition fields
    are parsed and defaulted.
    """
    mg = """\
version: 2
input:
  policy: as_tool_pairs
  policies:
    basic:
      kind: basic
    as_tool_pairs:
      kind: as_tool_pairs
tool_schema:
  tool_load:
    policy: default
    policies:
      default:
        kind: autoload_unload
messages:
  tool_result:
    policy: keep_head_dump
    policies:
      keep_head_dump:
        kind: keep_head_dump
  live_context:
    policy: message_granularity
    policies:
      message_granularity:
        kind: message_granularity
        ceiling: 0.7
        decision_output: 512
"""
    loaded = load_context_config(_write(tmp_path, mg))
    policy = loaded.messages_policy()
    assert policy.kind == "message_granularity"
    assert policy.settings.ceiling == 0.7
    assert policy.settings.decision_output == 512
    autoload = loaded.tool_load_policy().settings.autoload
    assert autoload == required_autoload(policy, loaded.input_policy())
    assert "_context_select" in autoload and "_context_trim" in autoload
    assert "_context_compact" not in autoload

    fixed = [
        name
        for name in required_autoload(policy, loaded.input_policy())
        if name not in ("_context_select", "_context_trim")
    ]
    listed_names = [*fixed, "message_read"]
    listed = "".join(f"        - {name}\n" for name in listed_names)
    policy_tools_added = mg.replace(
        "        kind: autoload_unload\n",
        "        kind: autoload_unload\n        autoload:\n" + listed,
    )
    loaded = load_context_config(_write(tmp_path, policy_tools_added))
    assert loaded.tool_load_policy().settings.autoload == (
        *listed_names,
        "_context_select",
        "_context_trim",
    )

    foreign_names = [*fixed, "_context_compact"]
    listed = "".join(f"        - {name}\n" for name in foreign_names)
    foreign = mg.replace(
        "        kind: autoload_unload\n",
        "        kind: autoload_unload\n        autoload:\n" + listed,
    )
    with pytest.raises(ContextConfigError, match="may only name the harness tools"):
        load_context_config(_write(tmp_path, foreign))


def test_the_shipped_context_file_autoloads_only_its_selected_policys_tools() -> None:
    """The shipped `context.yaml` names no policy's harness tools.

    Its `autoload` carries only the fixed names; the selected
    `messages.live_context` policy's pair is added by the loader, so the file
    carries no policy's harness tools.
    """
    shipped = Path(__file__).resolve().parents[3] / CONTEXT_CONFIG_NAME
    loaded = load_context_config(shipped)
    policy = loaded.messages_policy()
    autoload = loaded.tool_load_policy().settings.autoload
    required = required_autoload(policy, loaded.input_policy())
    assert set(required) <= set(autoload)
    foreign = [
        name for name in autoload if name.startswith("_") and name not in required
    ]
    assert foreign == []


def test_the_e2e_lanes_context_file_loads_with_the_selected_policy(
    tmp_path: Path,
) -> None:
    """The e2e lane's generated `context.yaml` carries its policy's tools.

    The lane writes `required_autoload(policy)`; its hand-kept copy fell behind
    when the context tools moved out of `REQUIRED_AUTOLOAD`, and the fast lane
    never loaded that generated file.
    """
    from tests.e2e.conftest import _config_text

    _home, _machine, context = _config_text("http://stub", {"agent": 1}, 2)
    loaded = load_context_config(_write(tmp_path, context))
    policy = loaded.messages_policy()
    assert policy.kind == "message_granularity"
    autoload = loaded.tool_load_policy().settings.autoload
    assert set(required_autoload(policy, loaded.input_policy())) <= set(autoload)


def test_selecting_another_definition_keeps_the_harness_tools_in_autoload(
    tmp_path: Path,
) -> None:
    """Selecting another definition keeps the selected policy's tools loaded.

    The loader adds the selected policy's tools at load; a copy that selects
    another definition (`ContextConfig.selecting`, the eval lane's condition)
    carries that definition's tools.  Two definitions of the one kind own the
    same pair, so each stays listed once.
    """
    text = MINIMAL.replace(
        "        kind: message_granularity\n",
        "        kind: message_granularity\n"
        "      tight:\n"
        "        kind: message_granularity\n"
        "        ceiling: 0.6\n",
    )
    loaded = load_context_config(_write(tmp_path, text))
    autoload = loaded.tool_load_policy().settings.autoload
    assert autoload.count("_context_select") == 1
    assert autoload.count("_context_trim") == 1

    chosen = loaded.selecting("messages.live_context", "tight")
    swapped = chosen.tool_load_policy().settings.autoload
    assert chosen.messages_policy().name == "tight"
    assert chosen.messages_policy().settings.ceiling == 0.6
    assert set(
        required_autoload(chosen.messages_policy(), chosen.input_policy())
    ) <= set(swapped)
    assert swapped.count("_context_select") == 1
    assert swapped.count("_context_trim") == 1
