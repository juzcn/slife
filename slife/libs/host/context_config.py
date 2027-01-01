"""`context.yaml` — a home's context surfaces and their policies, beside `slife.yaml`.

**No global context policy: context engineering is a tree of surfaces.**  Each
surface — and, in time, each sub-surface — owns its own named policies and its
own selection; `slife.yaml` carries no context section.  Today the tree has
three top-level surfaces:

* `input` holds the input-folding strategies (`basic`: every channel input is
  a `user` message and answers close as plain assistant messages; `as_tool_pairs`:
  inputs and answers are the `_check_new_input` / `_check_new_answer` harness
  tool pairs with `user.j2` as the only user message).
* `tool_schema` holds `tool_load` (autoload + unload/threshold, kind
  `autoload_unload`), the tool definitions the model holds.
* `messages` holds `tool_result` (an oversized result's fitted window + its
  dump file: `keep_head_dump` keeps the head, `keep_head_tail_dump` keeps the
  head and the tail and omits the middle) and `live_context` (each definition
  is a `kind` plus its parameters — `ceiling`, `recall_page_limit`,
  `min_similarity`, `rerank_min_score`, `decision_output`, `exclude_channels`,
  `exclude_types` — a message-granularity keep-list over the conversation's
  messages).

Every leaf surface node has `policy:` (the selected definition name) and
`policies:` (named definitions, each a `kind` and that surface's parameters);
other mapping keys are sub-surfaces.  **Policy definitions share no
parameters**: a field name two kinds happen to write is each kind's own.
Two surfaces also have surface-level settings beside `policy:` and `policies:`
that apply to whichever policy the surface selects: `messages.live_context` has
`compact_at` (the fixed `context_usage` tool reads that one surface parameter),
`decision_thinking` and `keyword_weight` (the fixed `message_search` tool and
the rebuild's recall read that one retrieval weight), and
`tool_schema.tool_load` has `disable_tools` — the
test switch that hides the named tools from the model's list and refuses them
whatever the policy's `autoload` or load state says.  The
same kind may be defined more than once under different names, so two
parameterizations are two selectable policies the replay can compare — an
experiment is a definition and a one-line selection, not a code change.

**Delivered like `slife.yaml`.**  The installer seeds it into every home (the
shipped copy follows the release; the replaced one is kept as
`context-deprecated.yaml`), the sdist ships it, and a checkout's copy is the
live one.  There is no separate research mode: production and a development
checkout read the same file through the same loader.  A missing or invalid file
is refused at config load, naming the file — a definition that did not load is
not a silent return to a built-in policy.  `config.load_cached` reads this file
once per home and keeps it for the process's life: **a policy switch — or any
definition or parameter edit — is a restart, not a hot reload** — the selected
policy owns harness tools and endpoints registered when the servers start, so
restart slife to apply it.

Two optional sections exist for research: `trace:` (one JSONL event per
rebuild; `trace.enabled: true` in the shipped copy, so turn it off in a home
you are not studying) and `eval:` (defaults for `python -m slife.lab.replay`
and `slife.lab.eval`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from slife.libs.host.section import (
    Field,
    SectionError,
    bound,
    parse_section,
    read_list,
    read_mapping,
    read_number,
    read_switch,
    read_text,
    refuse_unknown,
)
from slife.libs.input import (
    InputPolicy,
    input_policy_kinds,
    shipped_input_policy,
)
from slife.libs.input.registry import kind_spec as input_kind_spec
from slife.libs.live_context import (
    MessagesPolicy,
    messages_policy_kinds,
    shipped_messages_policy,
)
from slife.libs.live_context.registry import kind_spec as live_context_kind_spec
from slife.libs.tool_load import (
    ToolLoadPolicy,
    nonblank_tool_names,
    required_autoload,
    shipped_tool_load_policy,
    tool_load_policy_kinds,
)
from slife.libs.tool_load.registry import kind_spec as tool_load_kind_spec
from slife.libs.tool_result import (
    SHIPPED_TOOL_RESULT_KIND,
    ToolResultPolicy,
    shipped_tool_result_policies,
    tool_result_policy_kinds,
)
from slife.libs.tool_result.registry import kind_spec as tool_result_kind_spec

#: The file's name, beside a home's `slife.yaml`.
CONTEXT_CONFIG_NAME = "context.yaml"

#: The one format version this build reads.
CONTEXT_CONFIG_VERSION = 2


class ContextConfigError(ValueError):
    """`context.yaml` is missing, unreadable, or says something refused."""


@dataclass(frozen=True)
class TraceSettings:
    """Whether and where rebuilds are traced, relative to the home or its file.

    The dataclass default is `False` for a config that omits the section;
    the shipped `context.yaml` sets `enabled: true`, so an installed home
    traces until its operator turns it off in the home's file.
    """

    enabled: bool = False
    #: Directory for the per-conversation JSONL files.  Relative to
    #: `context.yaml`'s home; the default sits under `runtime/`, which a
    #: checkout's `.gitignore` keeps out of the tree.
    path: str = "runtime/context-trace"


@dataclass(frozen=True)
class EvalSettings:
    """What `python -m slife.lab.replay` compares by default for this home."""

    #: `messages.live_context` policy names to replay each event through.  Left out
    #: of the file, load uses the shipped policy when defined, otherwise every
    #: defined name; an explicit list is validated against the definitions.
    policies: tuple[str, ...] = ("message_granularity",)
    #: `input` policy names the eval lane runs each live_context condition
    #: under.  Empty means only the selected `input.policy`; two or more names
    #: compare the input strategies over the same cases (see
    #: `slife.lab.eval.run`'s `input_policies`).
    input_policies: tuple[str, ...] = ()
    #: Ceiling fractions to sweep in addition to the recorded one; empty means
    #: only the recorded settings are replayed.
    ceiling_sweep: tuple[float, ...] = ()
    #: Where the replay report is written, relative to the home.
    out: str = "runtime/eval-report.json"


@dataclass(frozen=True)
class LiveContextSettings:
    """The `messages.live_context` surface's own settings, shared by its policies.

    They sit beside `policy:` and `policies:` under the surface node, not in a
    policy definition: policy definitions share no parameters, and a field name
    two kinds write is each kind's own.  `compact_at` belongs here because the
    fixed `context_usage` tool reads one threshold whatever policy is selected;
    `decision_thinking` belongs here because the decision and screen calls are
    the plugin's one contract, whichever kind shapes the call; `keyword_weight`
    belongs here because `message_search` is the plugin's fixed tool and the
    rebuild's recall reads the same weight — one home, one vote between the
    keyword and meaning legs, whichever policy is selected.
    """

    #: The fraction of the prompt budget at which a run compacts its live
    #: view; `0` is manual-only.  Snapshotted when a conversation starts.
    compact_at: float = 0.9
    #: How a decision call asks for model thinking: `enabled` asks for the
    #: model's configured thinking, `omit` sends no thinking field (a reasoning
    #: model uses its own default), and `disabled` sends the wire's explicit
    #: off.  `enabled` is the default when the key is omitted; the shipped
    #: `context.yaml` sets `disabled`.  The decision is one-shot and returns
    #: only structured data (one JSON object, no prose): thinking is neither
    #: read nor replayed, and the harness executes the tool logic in code.
    decision_thinking: str = "enabled"
    #: Weighted RRF's weight on the keyword leg of hybrid retrieval (the
    #: meaning leg is always 1.0): `message_search` and the rebuild's recall
    #: both read it.  `0` removes the keyword leg.
    keyword_weight: float = 1.0


@dataclass(frozen=True)
class ToolLoadSurfaceSettings:
    """The `tool_schema.tool_load` surface's own settings, shared by its policies.

    `disable_tools` is a general switch, not a policy parameter: the named
    tools are hidden from the model's tool list, `tool_search`/`tool_list` and
    the catalogue's counts, and are refused when loaded or called — whatever
    their `autoload` or load state says.  It exists so a test or experiment can
    take tools away from the model without editing the policy definition; the
    harness tools any defined `input` or `messages.live_context` policy writes
    as pairs cannot be disabled (the loader refuses it).
    """

    disable_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class Surface:
    """One leaf surface of `context.yaml`: its selection and named policies."""

    #: The surface's dotted path, e.g. `tool_schema.tool_load` or `messages`.
    path: str
    #: The name of the definition this surface runs.
    selected: str
    #: The named definitions, each a policy of that surface's kind.
    policies: Mapping[str, Any]
    #: The surface's own settings shared by every policy it selects
    #: (`LiveContextSettings` for `messages.live_context`; `None` elsewhere).
    settings: Any = None

    def policy(self) -> Any:
        """The definition `policy:` selects."""
        found = self.policies.get(self.selected)
        if found is None:
            known = ", ".join(sorted(self.policies)) or "none"
            raise ContextConfigError(
                f"{self.path}.policy names {self.selected!r}, which is not a "
                f"defined policy (defined: {known})"
            )
        return found


@dataclass(frozen=True)
class ContextConfig:
    """One home's parsed `context.yaml`: surface policies, trace and replay defaults."""

    #: The file it came from; `None` for the in-memory base a test injects.
    path: Path | None = None
    #: Leaf surface path -> its selection and named definitions.
    surfaces: Mapping[str, Surface] = field(default_factory=dict)
    trace: TraceSettings = field(default_factory=TraceSettings)
    eval: EvalSettings = field(default_factory=EvalSettings)

    def named(self, path: str, name: str) -> Any:
        """The definition *name* on surface *path*, or a refusal naming the defined ones."""
        surface = self.surfaces.get(path)
        where = self.path if self.path is not None else CONTEXT_CONFIG_NAME
        if surface is None:
            raise ContextConfigError(f"{where}: surface {path!r} is not defined")
        found = surface.policies.get(name)
        if found is None:
            known = ", ".join(sorted(surface.policies)) or "none"
            raise ContextConfigError(
                f"{where}: {path}.policy names {name!r}, which is not a "
                f"defined policy (defined: {known})"
            )
        return found

    def selected(self, path: str) -> Any:
        """The policy surface *path* selects."""
        surface = self.surfaces.get(path)
        where = self.path if self.path is not None else CONTEXT_CONFIG_NAME
        if surface is None:
            raise ContextConfigError(f"{where}: surface {path!r} is not defined")
        return surface.policy()

    def input_policy(self) -> InputPolicy:
        """The selected `input` policy."""
        return self.selected("input")

    def input_named(self, name: str) -> InputPolicy:
        """The `input` definition *name* names, or a refusal."""
        return self.named("input", name)

    def tool_load_policy(self) -> ToolLoadPolicy:
        """The selected `tool_schema.tool_load` policy."""
        return self.selected("tool_schema.tool_load")

    def tool_load_settings(self) -> ToolLoadSurfaceSettings:
        """The `tool_schema.tool_load` surface's own settings."""
        surface = self.surfaces.get("tool_schema.tool_load")
        settings = surface.settings if surface is not None else None
        if not isinstance(settings, ToolLoadSurfaceSettings):
            raise ContextConfigError(
                "tool_schema.tool_load has no surface settings (expected disable_tools)"
            )
        return settings

    def tool_result_policy(self) -> ToolResultPolicy:
        """The selected `messages.tool_result` policy."""
        return self.selected("messages.tool_result")

    def messages_policy(self) -> MessagesPolicy:
        """The selected `messages.live_context` policy."""
        return self.selected("messages.live_context")

    def messages_named(self, name: str) -> MessagesPolicy:
        """The `messages.live_context` definition *name* names, or a refusal."""
        return self.named("messages.live_context", name)

    def messages_settings(self) -> LiveContextSettings:
        """The `messages.live_context` surface's own settings, shared by its policies."""
        surface = self.surfaces.get("messages.live_context")
        settings = surface.settings if surface is not None else None
        if not isinstance(settings, LiveContextSettings):
            raise ContextConfigError(
                "messages.live_context has no surface settings (expected "
                "compact_at, decision_thinking and keyword_weight)"
            )
        return settings

    def messages_compact_at(self) -> float:
        """The `messages.live_context` surface's shared compaction threshold."""
        return self.messages_settings().compact_at

    def messages_decision_thinking(self) -> str:
        """The `messages.live_context` surface's shared decision thinking mode."""
        return self.messages_settings().decision_thinking

    def messages_keyword_weight(self) -> float:
        """The `messages.live_context` surface's shared keyword-leg weight."""
        return self.messages_settings().keyword_weight

    def selecting(self, path: str, name: str) -> ContextConfig:
        """A copy with surface *path* selecting definition *name*.

        Selecting a `messages.live_context` or `input` definition also updates
        the selected `tool_schema.tool_load` definition's `autoload`: the
        previous policy's own tools leave and the selected policy's enter,
        keeping the invariant the loader enforces for the selected policy's
        harness tools.
        """
        self.named(path, name)
        surface = self.surfaces[path]
        surfaces = {**self.surfaces, path: replace(surface, selected=name)}
        if path in ("messages.live_context", "input"):
            load_surface = surfaces.get("tool_schema.tool_load")
            if load_surface is not None:
                old_tools = surface.policy().required_tools()
                new_tools = surface.policies[name].required_tools()
                load = load_surface.policy()
                autoload = tuple(
                    item for item in load.settings.autoload if item not in old_tools
                )
                autoload = (
                    *autoload,
                    *(item for item in new_tools if item not in autoload),
                )
                updated = replace(
                    load, settings=replace(load.settings, autoload=autoload)
                )
                surfaces["tool_schema.tool_load"] = replace(
                    load_surface,
                    policies={**load_surface.policies, updated.name: updated},
                )
        return replace(self, surfaces=surfaces)

    def _home(self, fallback: Path) -> Path:
        return self.path.parent if self.path is not None else fallback

    def trace_root(self, home: Path) -> Path:
        """Where this home's trace files go: `trace.path` under the home, or itself."""
        path = Path(self.trace.path).expanduser()
        return path if path.is_absolute() else self._home(home) / path

    def eval_out(self, home: Path) -> Path:
        """Where this home's replay report goes: `eval.out` under the home, or itself."""
        path = Path(self.eval.out).expanduser()
        return path if path.is_absolute() else self._home(home) / path


_TRACE_FIELDS: tuple[Field, ...] = (
    Field("enabled", read_switch),
    Field("path", read_text),
)


def _read_sweep(value: Any, where: str) -> tuple[float, ...] | None:
    """A list of ceiling fractions, each in (0, 1]."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise SectionError(f"{where}: expected a list of ceiling fractions")
    fractions: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise SectionError(f"{where}: expected ceiling fractions, got {item!r}")
        fraction = float(item)
        if not 0 < fraction <= 1:
            raise SectionError(
                f"{where}: {fraction} is not a window fraction (0 < ceiling <= 1)"
            )
        fractions.append(fraction)
    return tuple(fractions)


_EVAL_FIELDS: tuple[Field, ...] = (
    Field("policies", read_list),
    Field("input_policies", read_list),
    Field("ceiling_sweep", _read_sweep),
    Field("out", read_text),
)


def _autoload_for_selected_policy(
    names: tuple[str, ...],
    where: str,
    required: tuple[str, ...],
    policy_tools: tuple[str, ...],
) -> tuple[str, ...]:
    """The written `autoload` list with the selected policy's harness tools added.

    **The selected `messages.live_context` policy owns its harness tools**, so
    its pair comes from the policy (`required_tools()`) and is added here
    rather than written in `context.yaml`: the file names no kind's tools, so
    switching `policy:` needs no edit to this list and a home never carries
    another policy's names.  The fixed names the system works by
    (`REQUIRED_AUTOLOAD`) must still be written — a harness pair naming a tool
    the request does not declare is a 400 the model could not avoid — and a
    `_`-prefixed name the selected policy does not provide is refused: harness
    names are the system's, and another policy's pair is exactly the stale
    entry a policy switch leaves behind.
    """
    foreign = [name for name in names if name.startswith("_") and name not in required]
    if foreign:
        provided = ", ".join(policy_tools) or "no harness tools"
        raise SectionError(
            f"{where}: {', '.join(foreign)} — autoload may only name the harness "
            f"tools the selected input and messages.live_context policies "
            f"provide ({provided})"
        )
    fixed = tuple(name for name in required if name not in policy_tools)
    missing = [name for name in fixed if name not in names]
    if missing:
        raise SectionError(
            f"{where}: missing {', '.join(missing)} — the system works by "
            f"these, so they must stay in the list"
        )
    return (*names, *(name for name in policy_tools if name not in names))


#: Leaf surfaces with surface-level settings shared by their policies: the
#: settings base and the fields a node may write beside `policy:` / `policies:`.
_LIVE_CONTEXT_SURFACE_FIELDS: tuple[Field, ...] = (
    Field(
        "compact_at",
        read_number,
        check=bound(
            lambda fraction: 0 <= fraction <= 1,
            "{value} is not a window fraction (0 <= compact_at <= 1)",
        ),
    ),
    Field(
        "decision_thinking",
        read_text,
        check=bound(
            lambda mode: mode in ("omit", "disabled", "enabled"),
            "{value!r} is not a decision thinking mode — write `omit`, "
            "`disabled` or `enabled`",
        ),
    ),
    Field(
        "keyword_weight",
        read_number,
        check=bound(lambda weight: weight >= 0, "{value} is negative"),
    ),
)


_TOOL_LOAD_SURFACE_FIELDS: tuple[Field, ...] = (
    Field("disable_tools", read_list, check=nonblank_tool_names),
)
_SURFACE_SETTINGS: dict[str, tuple[Any, tuple[Field, ...]]] = {
    "messages.live_context": (LiveContextSettings(), _LIVE_CONTEXT_SURFACE_FIELDS),
    "tool_schema.tool_load": (
        ToolLoadSurfaceSettings(),
        _TOOL_LOAD_SURFACE_FIELDS,
    ),
}


#: The sub-surfaces each container surface accepts.
_SURFACE_CHILDREN: dict[str, tuple[str, ...]] = {
    "input": (),
    "tool_schema": ("tool_load",),
    "messages": ("tool_result", "live_context"),
    "tool_schema.tool_load": (),
    "messages.tool_result": (),
    "messages.live_context": (),
}

#: Each leaf surface's kind list and kind registry.  Every kind owns its
#: settings class, definition fields and builder (`KindSpec`); the loader reads
#: all three from the surface's registry, never from a kind package.
_LEAF_SURFACES: dict[
    str,
    tuple[Callable[[], tuple[str, ...]], Callable[[str], Any]],
] = {
    "input": (input_policy_kinds, input_kind_spec),
    "tool_schema.tool_load": (tool_load_policy_kinds, tool_load_kind_spec),
    "messages.tool_result": (tool_result_policy_kinds, tool_result_kind_spec),
    "messages.live_context": (messages_policy_kinds, live_context_kind_spec),
}


def _one_policy(
    path: str,
    name: str,
    raw: Any,
    required: tuple[str, ...] = (),
    policy_tools: tuple[str, ...] = (),
) -> Any:
    """One named definition on leaf surface *path*: `kind` plus its settings.

    *required* is the full required autoload set for the selected
    `messages.live_context` policy and *policy_tools* that policy's own tools,
    handed in for `tool_schema.tool_load` only: an omitted `autoload` defaults
    to the required set, and a written one keeps the fixed names with the
    policy's tools added.
    """
    where = f"{path}.policies.{name}"
    if not isinstance(raw, Mapping):
        raise SectionError(f"{where}: expected a mapping")
    kinds, kind_spec = _LEAF_SURFACES[path]
    spec_values = dict(raw)
    kind = read_text(spec_values.pop("kind", None), f"{where}.kind")
    if kind is None:
        known = ", ".join(kinds())
        raise SectionError(f"{where}: kind is required — one of {known}")
    if kind not in kinds():
        known = ", ".join(kinds())
        raise SectionError(
            f"{where}.kind: unknown kind {kind!r} — known kinds: {known}"
        )
    kind_spec_value = kind_spec(kind)
    kind_base: Any = kind_spec_value.settings()
    if path == "tool_schema.tool_load" and required:
        kind_base = replace(kind_base, autoload=required)
    settings = parse_section(spec_values, where, kind_base, kind_spec_value.fields)
    if path == "tool_schema.tool_load" and required:
        settings = replace(
            settings,
            autoload=_autoload_for_selected_policy(
                settings.autoload, where, required, policy_tools
            ),
        )
    return kind_spec_value.build(name, settings)


def _parse_surface(
    path: str,
    raw: Any,
    out: dict[str, Surface],
    *,
    required: tuple[str, ...] = (),
    policy_tools: tuple[str, ...] = (),
) -> None:
    """Read one surface node: a container of sub-surfaces or a leaf with policies."""
    children = _SURFACE_CHILDREN[path]
    if children:
        if raw is None:
            raise SectionError(
                f"{path}: is required — it holds the sub-surfaces {', '.join(children)}"
            )
        if not isinstance(raw, Mapping):
            raise SectionError(f"{path}: expected a mapping of sub-surfaces")
        refuse_unknown(raw, path, children)
        for child in children:
            child_path = f"{path}.{child}"
            if child not in raw:
                raise SectionError(f"{child_path}: is required")
            _parse_surface(
                child_path,
                raw[child],
                out,
                required=required,
                policy_tools=policy_tools,
            )
        return

    if raw is None:
        raise SectionError(
            f"{path}: is required — a surface defines at least one policy and selects one"
        )
    if not isinstance(raw, Mapping):
        raise SectionError(f"{path}: expected a mapping")
    shared_base, shared_fields = _SURFACE_SETTINGS.get(path, (None, ()))
    allowed = ("policy", "policies") + tuple(field.key for field in shared_fields)
    refuse_unknown(raw, path, allowed)
    spec = dict(raw)
    entries = read_mapping(spec.get("policies"), f"{path}.policies")
    if not entries:
        raise SectionError(
            f"{path}.policies: defines no policy — at least one named definition is required"
        )
    policies: dict[str, Any] = {}
    for name, one in entries.items():
        if not isinstance(name, str) or not name.strip():
            raise SectionError(f"{path}.policies: {name!r} is not a policy name")
        policies[name] = _one_policy(path, name, one, required, policy_tools)
    selected = read_text(spec.get("policy"), f"{path}.policy")
    if selected is None:
        known = ", ".join(sorted(policies))
        raise SectionError(
            f"{path}.policy: names one of the defined policies ({known})"
        )
    if selected not in policies:
        known = ", ".join(sorted(policies))
        raise SectionError(
            f"{path}.policy: {selected!r} is not a defined policy (defined: {known})"
        )
    shared = (
        parse_section(
            {
                key: value
                for key, value in spec.items()
                if key not in ("policy", "policies")
            },
            path,
            shared_base,
            shared_fields,
        )
        if shared_fields
        else None
    )
    # **A harness pair needs its tool declared.**  The tools the selected
    # `input` and `messages.live_context` policies write into conversations are
    # added to `autoload`; disabling one would hide a tool a recorded pair
    # names, which the provider rejects as an undeclared tool.  The refusal is
    # here because both policies' tool sets are in hand at this point — and it
    # covers tools of *every* defined policy, not only the selected ones,
    # because `selecting()` (the eval lane's condition switch) may select any
    # defined policy without re-reading this file.
    if path == "tool_schema.tool_load" and shared is not None:
        harness_tools = {
            name
            for surface_path in ("input", "messages.live_context")
            for surface in [out.get(surface_path)]
            if surface is not None
            for policy in surface.policies.values()
            for name in policy.required_tools()
        }
        clash = sorted(set(shared.disable_tools) & harness_tools)
        if clash:
            raise SectionError(
                f"{path}.disable_tools: {', '.join(clash)} — these harness tools "
                "are written into conversations as pairs by a defined input / "
                "messages.live_context policy and cannot be disabled"
            )
    out[path] = Surface(
        path=path, selected=selected, policies=policies, settings=shared
    )


_TOP_SURFACES = ("input", "tool_schema", "messages")


def _layout(
    raw: dict[str, Any],
) -> tuple[dict[str, Surface], TraceSettings, EvalSettings]:
    refuse_unknown(
        raw,
        CONTEXT_CONFIG_NAME,
        ("version", "input", "tool_schema", "messages", "trace", "eval"),
    )
    version = raw.get("version", CONTEXT_CONFIG_VERSION)
    if isinstance(version, bool) or version != CONTEXT_CONFIG_VERSION:
        raise SectionError(
            f"version: {version!r} is not this build's format "
            f"({CONTEXT_CONFIG_VERSION})"
        )
    surfaces: dict[str, Surface] = {}
    for name in _TOP_SURFACES:
        if name not in raw:
            raise SectionError(f"{name}: is required — context.yaml defines it")
    # `input` and `messages` are read before `tool_schema` so the selected
    # policies' tool names are known when `autoload` is read: an omitted list
    # defaults to the required set, and a written one receives the policies'
    # own tools from the selected policies.
    _parse_surface("input", raw.get("input"), surfaces)
    _parse_surface("messages", raw.get("messages"), surfaces)
    live = surfaces["messages.live_context"].policy()
    inputs = surfaces["input"].policy()
    _parse_surface(
        "tool_schema",
        raw.get("tool_schema"),
        surfaces,
        required=required_autoload(live, inputs),
        policy_tools=(*inputs.required_tools(), *live.required_tools()),
    )
    trace = parse_section(raw.get("trace"), "trace", TraceSettings(), _TRACE_FIELDS)
    raw_eval = raw.get("eval")
    settings = parse_section(raw_eval, "eval", EvalSettings(), _EVAL_FIELDS)
    messages = surfaces["messages.live_context"].policies
    shipped = shipped_messages_policy()
    # **An absent `eval.policies` follows the definitions when the shipped
    # policy is not one of them.**  A home that names its definitions must load
    # without writing an `eval:` section it never asked for.
    if not (isinstance(raw_eval, dict) and "policies" in raw_eval):
        if shipped.name in messages:
            settings = replace(settings, policies=(shipped.name,))
        else:
            settings = replace(settings, policies=tuple(sorted(messages)))
    defined = ", ".join(sorted(messages))
    for name in settings.policies:
        if name not in messages:
            raise SectionError(
                f"eval.policies: {name!r} is not a defined live_context policy "
                f"(defined: {defined})"
            )
    inputs = surfaces["input"].policies
    defined_inputs = ", ".join(sorted(inputs))
    for name in settings.input_policies:
        if name not in inputs:
            raise SectionError(
                f"eval.input_policies: {name!r} is not a defined input policy "
                f"(defined: {defined_inputs})"
            )
    return surfaces, trace, settings


def load_context_config(path: Path) -> ContextConfig:
    """Read and validate one `context.yaml`.  Raises `ContextConfigError`."""
    if not path.is_file():
        raise ContextConfigError(
            f"no {CONTEXT_CONFIG_NAME} at {path}: a home defines its context "
            f"surfaces there, and slife has no built-in definition to stand in "
            f"for it. The installer seeds it beside slife.yaml."
        )
    yaml = YAML(typ="safe")
    try:
        document = yaml.load(path)
    except (YAMLError, OSError) as exc:
        raise ContextConfigError(f"cannot read {path}: {exc}") from exc
    raw = {} if document is None else document
    if not isinstance(raw, dict):
        raise ContextConfigError(f"{path}: expected a mapping at the top level")
    try:
        surfaces, trace, settings = _layout(raw)
    except SectionError as exc:
        raise ContextConfigError(f"{path}: {exc}") from exc
    return ContextConfig(path=path, surfaces=surfaces, trace=trace, eval=settings)


def builtin_context_config() -> ContextConfig:
    """The in-memory base for a config that names no file.

    `default_config()` carries this so a test that injects a `Config` has a
    working surface selection without writing a home.  A home file is always
    loaded from disk; no real home falls back to this.
    """
    shipped = shipped_messages_policy()
    inputs = shipped_input_policy()
    load = shipped_tool_load_policy(required_autoload(shipped, inputs))
    results = shipped_tool_result_policies()
    return ContextConfig(
        path=None,
        surfaces={
            "input": Surface(
                path="input",
                selected=inputs.name,
                policies={inputs.name: inputs},
            ),
            "tool_schema.tool_load": Surface(
                path="tool_schema.tool_load",
                selected=load.name,
                policies={load.name: load},
                settings=ToolLoadSurfaceSettings(),
            ),
            "messages.tool_result": Surface(
                path="messages.tool_result",
                selected=SHIPPED_TOOL_RESULT_KIND,
                policies={policy.name: policy for policy in results},
            ),
            "messages.live_context": Surface(
                path="messages.live_context",
                selected=shipped.name,
                policies={shipped.name: shipped},
                settings=LiveContextSettings(),
            ),
        },
        trace=TraceSettings(enabled=False),
        eval=EvalSettings(),
    )
