"""The `messages.tool_result` registry: sorted kinds, lazy imports, the shipped kinds."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from slife2.libs.tool_result import (
    DEFAULT_TOOL_RESULT_BYTES,
    SHIPPED_TOOL_RESULT_KIND,
    build_tool_result_policy,
    shipped_tool_result_policies,
    tool_result_policy_kinds,
)
from slife2.libs.tool_result.kinds.keep_head_dump import (
    KEEP_HEAD_DUMP,
    KeepHeadDumpPolicy,
    KeepHeadDumpSettings,
)
from slife2.libs.tool_result.kinds.keep_head_dump.fit import window
from slife2.libs.tool_result.kinds.keep_head_tail_dump import (
    KEEP_HEAD_TAIL_DUMP,
    KeepHeadTailDumpPolicy,
    KeepHeadTailDumpSettings,
)
from slife2.libs.tool_result.kinds.keep_head_tail_dump.fit import head_tail
from slife2.libs.tool_result.registry import kind_spec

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

    Importing `slife2.libs.tool_result` alone must stay free of any `kinds`
    package; the registry imports one only when a definition selects it.
    """
    result = _fresh_python(
        "import sys, slife2.libs.tool_result as tr; "
        "print(any(m.startswith('slife2.libs.tool_result.kinds') for m in sys.modules))"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_the_registry_names_and_builds_kinds() -> None:
    assert tool_result_policy_kinds() == ("keep_head_dump", "keep_head_tail_dump")
    assert SHIPPED_TOOL_RESULT_KIND == "keep_head_tail_dump"
    assert isinstance(
        build_tool_result_policy(
            "p", "keep_head_dump", KeepHeadDumpSettings(bytes=4096)
        ),
        KeepHeadDumpPolicy,
    )
    shipped = {policy.name: policy for policy in shipped_tool_result_policies()}
    assert sorted(shipped) == ["keep_head_dump", "keep_head_tail_dump"]
    assert shipped["keep_head_dump"].kind == "keep_head_dump"
    assert shipped["keep_head_tail_dump"].kind == "keep_head_tail_dump"


def test_the_tool_result_definitions() -> None:
    assert KEEP_HEAD_DUMP.name == "keep_head_dump"
    assert KEEP_HEAD_DUMP.kind == "keep_head_dump"
    assert KEEP_HEAD_DUMP.settings.bytes == DEFAULT_TOOL_RESULT_BYTES == 32_768
    assert KEEP_HEAD_TAIL_DUMP.name == "keep_head_tail_dump"
    assert KEEP_HEAD_TAIL_DUMP.kind == "keep_head_tail_dump"
    assert KEEP_HEAD_TAIL_DUMP.settings.bytes == DEFAULT_TOOL_RESULT_BYTES

    result_policy = build_tool_result_policy(
        "wide", "keep_head_dump", KeepHeadDumpSettings(bytes=4096)
    )
    assert result_policy.name == "wide" and result_policy.settings.bytes == 4096
    assert isinstance(result_policy, KeepHeadDumpPolicy)

    tail_policy = build_tool_result_policy(
        "both_ends", "keep_head_tail_dump", KeepHeadTailDumpSettings(bytes=4096)
    )
    assert tail_policy.name == "both_ends"
    assert tail_policy.kind == "keep_head_tail_dump"
    assert tail_policy.settings.bytes == 4096
    assert isinstance(tail_policy, KeepHeadTailDumpPolicy)


def test_each_kind_owns_its_settings_class_and_definition_fields() -> None:
    for kind, settings_class in (
        ("keep_head_dump", KeepHeadDumpSettings),
        ("keep_head_tail_dump", KeepHeadTailDumpSettings),
    ):
        spec = kind_spec(kind)
        settings = spec.settings()
        assert isinstance(settings, settings_class), kind
        assert [field.key for field in spec.fields] == ["tokens", "bytes"]
        assert settings.bytes == DEFAULT_TOOL_RESULT_BYTES
    assert KeepHeadDumpSettings is not KeepHeadTailDumpSettings
    with pytest.raises(ValueError, match="unknown policy kind 'nope'"):
        kind_spec("nope")
    with pytest.raises(
        ValueError,
        match="messages.tool_result: unknown policy kind 'nope'.*known kinds",
    ):
        build_tool_result_policy("p", "nope", KeepHeadDumpSettings())


def test_the_tool_result_kinds_own_the_fitting() -> None:
    """Each kind fits the over-budget result with its own rule."""
    text = "\n".join(f"line {number}" for number in range(1, 3001))
    facts = {
        "call": "c1",
        "text": text,
        "where": "agents/jack/cabinet/dumps/c1.md",
        "size": len(text) + 1,
        "budget": 2_048,
    }
    head = build_tool_result_policy(
        "head", "keep_head_dump", KeepHeadDumpSettings(bytes=2_048)
    )
    both = build_tool_result_policy(
        "both", "keep_head_tail_dump", KeepHeadTailDumpSettings(bytes=2_048)
    )
    assert head.fit(**facts) == window(**facts)
    assert both.fit(**facts) == head_tail(**facts)
    assert "omitted in the middle" not in head.fit(**facts)
    assert "omitted in the middle" in both.fit(**facts)


def test_no_shared_module_or_kind_imports_another_kind_package() -> None:
    """The boundary is an import rule, walked over the source tree."""
    root = Path(__file__).resolve().parents[3] / "slife2"
    kinds_root = root / "libs" / "tool_result" / "kinds"
    registry = root / "libs" / "tool_result" / "registry.py"
    prefix = "slife2.libs.tool_result.kinds."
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
