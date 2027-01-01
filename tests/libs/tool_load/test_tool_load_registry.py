"""The `tool_schema.tool_load` registry: sorted kinds, lazy imports, the shipped default."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from slife.libs.tool_load import (
    DEFAULT_TOOL_LOAD,
    REQUIRED_AUTOLOAD,
    SHIPPED_TOOL_LOAD_KIND,
    SHIPPED_TOOL_LOAD_NAME,
    build_tool_load_policy,
    required_autoload,
    shipped_tool_load_policy,
    tool_load_policy_kinds,
)
from slife.libs.tool_load.kinds.autoload_unload import (
    AUTOLOAD_UNLOAD,
    AutoloadUnloadPolicy,
    AutoloadUnloadSettings,
)
from slife.libs.tool_load.registry import kind_spec

pytestmark = pytest.mark.unit


def _fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_the_kind_package_is_imported_only_when_a_definition_selects_it() -> None:
    """**A home running one kind never imports another kind's package.**

    Importing `slife.libs.tool_load` alone must stay free of any `kinds`
    package; the registry imports one only when a definition selects it.
    """
    result = _fresh_python(
        "import sys, slife.libs.tool_load as tl; "
        "print(any(m.startswith('slife.libs.tool_load.kinds') for m in sys.modules))"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_the_shipped_kind_and_its_definition() -> None:
    assert SHIPPED_TOOL_LOAD_KIND == "autoload_unload"
    assert SHIPPED_TOOL_LOAD_NAME == "default"
    assert tool_load_policy_kinds() == ("autoload_unload",)
    assert isinstance(shipped_tool_load_policy(), AutoloadUnloadPolicy)
    assert shipped_tool_load_policy().name == "default"
    assert AUTOLOAD_UNLOAD.name == "default"
    assert AUTOLOAD_UNLOAD.kind == "autoload_unload"
    assert AUTOLOAD_UNLOAD.settings.threshold == DEFAULT_TOOL_LOAD == 100
    assert AUTOLOAD_UNLOAD.settings.autoload == REQUIRED_AUTOLOAD


def test_a_named_definition_keeps_its_name_over_the_kind() -> None:
    policy = build_tool_load_policy(
        "tight", "autoload_unload", AutoloadUnloadSettings(threshold=20)
    )
    assert policy.name == "tight"
    assert policy.kind == "autoload_unload"
    assert policy.settings.threshold == 20
    assert isinstance(policy, AutoloadUnloadPolicy)


def test_the_kind_owns_its_load_and_unload_tools() -> None:
    """Names, descriptions and parameter schemas come from the policy's `tools()`."""
    from slife.libs.agent.tools import FUNC_TOOL_LOAD, FUNC_TOOL_UNLOAD

    policy = shipped_tool_load_policy()
    by_role = {tool.role: tool for tool in policy.tools()}
    assert set(by_role) == {"load", "unload"}
    load, unload = by_role["load"], by_role["unload"]
    assert load.name == FUNC_TOOL_LOAD == "func_tool_load"
    assert unload.name == FUNC_TOOL_UNLOAD == "func_tool_unload"
    assert load.parameters["required"] == ["names"]
    assert unload.parameters["required"] == ["names"]
    from slife.libs.tool_load.contract import MAX_LOAD_NAMES

    names = load.parameters["properties"]["names"]
    assert names["minItems"] == 1
    assert names["maxItems"] == MAX_LOAD_NAMES
    assert unload.parameters["properties"]["names"]["minItems"] == 1
    assert str(MAX_LOAD_NAMES) in load.description
    assert "budget" in load.description, "the configurable list budget is named"
    assert "loaded" in load.description and "unloaded" in load.description
    assert "refused" in unload.description


def test_the_kind_owns_its_settings_class_and_definition_fields() -> None:
    spec = kind_spec("autoload_unload")
    settings = spec.settings()
    assert isinstance(settings, AutoloadUnloadSettings)
    assert [field.key for field in spec.fields] == ["threshold", "autoload"]
    assert settings.threshold == DEFAULT_TOOL_LOAD
    assert settings.autoload == REQUIRED_AUTOLOAD
    with pytest.raises(ValueError, match="unknown policy kind 'nope'"):
        kind_spec("nope")
    with pytest.raises(
        ValueError,
        match="tool_schema.tool_load: unknown policy kind 'nope'.*known kinds",
    ):
        build_tool_load_policy("p", "nope", AutoloadUnloadSettings())


def test_the_required_autoload_set_is_the_base_plus_the_policy_tools() -> None:
    from slife.libs.input import shipped_input_policy
    from slife.libs.live_context import shipped_messages_policy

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
    assert "_context_rebuild" not in REQUIRED_AUTOLOAD


def test_no_shared_module_or_kind_imports_another_kind_package() -> None:
    """The boundary is an import rule, walked over the source tree."""
    root = Path(__file__).resolve().parents[3] / "slife"
    kinds_root = root / "libs" / "tool_load" / "kinds"
    registry = root / "libs" / "tool_load" / "registry.py"
    prefix = "slife.libs.tool_load.kinds."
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
