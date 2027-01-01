"""The `messages.live_context` registry: sorted kinds, lazy imports, the shipped default."""

from __future__ import annotations

import subprocess
import sys

import pytest

from slife.libs.live_context import (
    SHIPPED_MESSAGES_KIND,
    build_messages_policy,
    messages_policy_kinds,
    shipped_messages_policy,
)
from slife.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
    MessageGranularityPolicy,
    MessageGranularitySettings,
)

pytestmark = pytest.mark.unit


def _fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_the_kind_package_is_imported_only_when_a_definition_selects_it() -> None:
    """**Importing `slife.libs.live_context` alone stays free of any `kinds` package.**

    The registry names kinds by string and imports the package inside the
    builder.  Asserted in a fresh interpreter, because this one has already
    imported the kind to test it.
    """
    result = _fresh_python(
        "import sys, slife.libs.live_context as lc; "
        "print(any(m.startswith('slife.libs.live_context.kinds') for m in sys.modules))"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_the_shipped_kind_is_the_one_the_registry_builds() -> None:
    assert SHIPPED_MESSAGES_KIND == "message_granularity"
    assert messages_policy_kinds() == (
        "message_granularity",
        "model_managed",
        "static_window",
    )
    assert isinstance(shipped_messages_policy(), MessageGranularityPolicy)
    assert (
        shipped_messages_policy().name
        == MESSAGE_GRANULARITY.name
        == "message_granularity"
    )


def test_a_named_definition_keeps_its_name_over_the_kind() -> None:
    policy = build_messages_policy(
        "message_granularity_tight",
        "message_granularity",
        MessageGranularitySettings(ceiling=0.6),
    )
    assert policy.name == "message_granularity_tight"
    assert policy.kind == "message_granularity"
    assert policy.settings.ceiling == 0.6


def test_the_kind_owns_its_parameterless_tool_descriptors() -> None:
    """Names, descriptions and schemas come from the policy's `tools()`."""
    from slife.libs.live_context.contract import tool_for
    from slife.libs.live_context.kinds.message_granularity import tools as mg_tools

    policy = shipped_messages_policy()
    select = tool_for(policy, "select")
    trim = tool_for(policy, "trim")
    assert select.name == "_context_select"
    assert trim.name == "_context_trim"
    assert not hasattr(select, "helper"), "parameterless: the decision is in the body"
    assert not hasattr(trim, "helper")
    assert select.schema == mg_tools.EMPTY_SCHEMA
    assert trim.schema == mg_tools.EMPTY_SCHEMA
    assert policy.required_tools() == ("_context_select", "_context_trim")
    assert policy.model_visible_tools() == ("_context_select", "_context_trim")


def test_the_required_autoload_set_is_the_base_plus_the_policy_tools() -> None:
    from slife.libs.input import shipped_input_policy
    from slife.libs.tool_load import REQUIRED_AUTOLOAD, required_autoload

    policy = shipped_messages_policy()
    inputs = shipped_input_policy()
    required = required_autoload(policy, inputs)
    assert required == (
        *REQUIRED_AUTOLOAD,
        *inputs.required_tools(),
        *policy.required_tools(),
    )
    assert "skill_use" in REQUIRED_AUTOLOAD
    assert "context_usage" in REQUIRED_AUTOLOAD
    assert "_check_new_input" in inputs.required_tools()
    assert "_check_new_answer" in inputs.required_tools()
    assert "_check_new_input" not in REQUIRED_AUTOLOAD
    assert "_context_select" not in REQUIRED_AUTOLOAD
    assert "_context_trim" not in REQUIRED_AUTOLOAD


def test_the_kind_owns_its_settings_class_and_definition_fields() -> None:
    """The kind, not the loader, says what its `context.yaml` definition may write."""
    from slife.libs.live_context.registry import kind_runtime, kind_spec

    spec = kind_spec("message_granularity")
    settings = spec.settings()
    assert isinstance(settings, MessageGranularitySettings)
    assert [field.key for field in spec.fields] == [
        "ceiling",
        "recall_page_limit",
        "min_similarity",
        "rerank_min_score",
        "decision_output",
        "exclude_channels",
        "exclude_types",
    ]
    assert not hasattr(settings, "compact_at"), "compact_at is the surface's"
    assert not hasattr(settings, "keyword_weight"), "keyword_weight is the surface's"
    policy = build_messages_policy(
        "mg", "message_granularity", MessageGranularitySettings()
    )
    runtime = kind_runtime(policy)
    for name in (
        "restore",
        "input_delivered",
        "boundary_call",
        "trim_call",
        "apply_tool",
        "store_rebuild",
    ):
        assert callable(getattr(runtime, name)), name
    with pytest.raises(ValueError, match="unknown policy kind 'nope'"):
        kind_spec("nope")
    with pytest.raises(ValueError, match="unknown policy kind 'dual_granularity'"):
        kind_spec("dual_granularity")


def test_no_shared_module_or_kind_imports_another_kind_package() -> None:
    """The boundary is an import rule, walked over the source tree.

    `slife.libs.live_context.contract` and `registry` are the only shared
    names: `registry.py` is the one file that may import a kind package (lazily,
    in its factories), a kind may import only itself, and every other module of
    `slife` — the shared libs, the plugins, the lab — imports none of them.
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "slife"
    kinds_root = root / "libs" / "live_context" / "kinds"
    registry = root / "libs" / "live_context" / "registry.py"
    prefix = "slife.libs.live_context.kinds."
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path == registry:
            continue
        own: str | None = None
        try:
            relative = path.relative_to(kinds_root)
            own = relative.parts[0]
        except ValueError:
            own = None
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for module in modules:
                if not module.startswith(prefix):
                    continue
                target = module[len(prefix) :].split(".")[0]
                if own is None or target != own:
                    violations.append(f"{path.relative_to(root)} imports {module}")
    assert violations == []
