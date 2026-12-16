"""Agent configuration model and SDK pass-through validation."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Literal, NamedTuple, Self, TypedDict, get_args
from urllib.parse import urlsplit

from claude_agent_sdk import ClaudeAgentOptions
from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SerializeAsAny,
    field_validator,
    model_validator,
)

from coder_eval.models.enums import AgentKind, PermissionMode
from coder_eval.models.merge_strategy import MergeField
from coder_eval.models.sandbox import normalize_egress_target, url_egress_target, url_host_port


type SettingSource = Literal["user", "project", "local"]
"""Vendor-neutral mirror of claude_agent_sdk.SettingSource (no SDK dependency)."""


type SystemPromptMode = Literal["append", "replace"]
"""How a configured ``system_prompt`` combines with the agent's own default prompt."""


type SystemPromptSemantics = Literal["append", "replace", "unknown"]
"""The regime a run actually used, as recorded in ``environment_info``.

Wider than :data:`SystemPromptMode` by ``"unknown"``: every agent emits the marker
(``Agent.system_prompt_semantics``), but an agent that has not declared which regime
it implements says so explicitly rather than being silently absent. Absent still means
one thing only — a run from before the marker existed.
"""


class LocalPluginConfig(TypedDict):
    """Vendor-neutral local plugin/skills source: a directory the agent scans for skills.

    Mirrors the runtime shape of claude_agent_sdk.SdkPluginConfig but carries no SDK
    dependency, so the agnostic BaseAgentConfig can declare ``plugins`` without leaking a
    Claude-Code type onto Codex / NoOp configs. Entries remain plain dicts at runtime
    (TypedDict), so all consumers — Codex skill discovery, docker_runner auto-mount,
    utils.process_plugins, and the Claude SDK pass-through — are unchanged.
    """

    type: Literal["local"]
    path: str


_VALID_SDK_OPTION_FIELDS: frozenset[str] = frozenset(f.name for f in dataclasses.fields(ClaudeAgentOptions))
# Keys `coder_eval` already owns at the AgentConfig level, or that are transport /
# lifecycle / security-critical. Validation is ALLOW iff
#   (key in _VALID_SDK_OPTION_FIELDS) AND (key not in _FRAMEWORK_OWNED_SDK_FIELDS)
# so the user-visible set is ``_VALID - _FRAMEWORK_OWNED``. The denylist is explicit
# so each withheld key's reason stays beside the code, and
# ``tests/test_sdk_option_classification.py`` asserts every SDK field is classified.
# Rationale: .claude/notes/agents.md § The sdk_options pass-through
_FRAMEWORK_OWNED_SDK_FIELDS: frozenset[str] = frozenset(
    {
        # mirrored as typed AgentConfig fields:
        "model",
        "permission_mode",
        "allowed_tools",
        "disallowed_tools",
        "plugins",
        "system_prompt",
        "system_prompt_file",
        "settings",
        # transport / runtime — set by the agent, not the user:
        "cwd",
        "env",
        "stderr",
        "debug_stderr",
        "resume",
        "max_turns",
        "session_id",
        "session_store",
        "session_store_flush",
        # session lifecycle -- owned by the orchestrator's "advance session_id
        # only on clean turns" logic.
        "continue_conversation",
        "fork_session",
        # budgeting -- overlaps RunLimits, which the orchestrator enforces with
        # explicit FinalStatus codes. Two guards would disagree on counts.
        "max_budget_usd",
        "task_budget",
        # security-critical: arbitrary code injection or settings-bypass
        # surfaces. Keep out of the YAML-visible knob.
        "hooks",
        "mcp_servers",
        "cli_path",
        "extra_args",
        "agents",
        "can_use_tool",
        "permission_prompt_tool_name",
        "tools",
        "sandbox",
        "skills",
        "add_dirs",
        "setting_sources",  # framework-controlled to prevent hook injection
        # telemetry: required to recover per-emission output_tokens around
        # anthropics/claude-code#22686. Turning it off drops that accounting.
        "include_partial_messages",
    }
)
# Precomputed user-visible allowlist (= valid SDK fields minus framework-owned).
# Pre-sorted once at module load so error paths don't recompute it.
_USER_VISIBLE_SDK_FIELDS: tuple[str, ...] = tuple(sorted(_VALID_SDK_OPTION_FIELDS - _FRAMEWORK_OWNED_SDK_FIELDS))

_WEB_TOOLS: tuple[str, ...] = ("WebSearch", "WebFetch")


class BaseAgentConfig(BaseModel):
    """Base configuration for all agent types."""

    model_config = ConfigDict(validate_assignment=True, populate_by_name=True, extra="forbid")

    # Cross-field merge exclusion: setting either prompt field at any layer clears
    # the sibling. ClassVar -> not a model field.
    _merge_exclusive_groups: ClassVar[tuple[tuple[str, ...], ...]] = (("system_prompt", "system_prompt_file"),)
    # Inclusive (min, max) tokens the harness can cap its context window to; None
    # means the harness has no such knob and ``context_window`` is rejected.
    _context_window_range: ClassVar[tuple[int, int | None] | None] = None

    type: str | None = Field(
        default=None,
        description=(
            "The type of agent to use (claude-code, codex, or any plugin-registered kind). "
            "May be omitted on the task and supplied via experiment defaults or --type. "
            "Validated against the agent registry by parse_agent_config / task resolution."
        ),
    )
    model: str | None = Field(default=None, description="Specific model to use (if applicable)")
    permission_mode: PermissionMode = Field(
        default=PermissionMode.ACCEPT_EDITS, description="Permission mode for agent actions"
    )
    allowed_tools: list[str] | None = MergeField(
        strategy="replace",
        default=None,
        description=(
            "List of allowed tools (e.g., ['Read', 'Write', 'Bash']). A web tool (WebSearch, WebFetch) "
            "that it leaves out is switched off on every harness that has a switch; see "
            "docs/agents/HARNESS_PARITY.md."
        ),
    )
    disallowed_tools: list[str] | None = MergeField(
        strategy="replace", default=None, description="List of disallowed tools (e.g., ['TodoWrite'])"
    )
    plugins: list[LocalPluginConfig] | None = MergeField(
        strategy="replace", default=None, description="List of plugins (local skills/plugin sources)"
    )
    system_prompt: str | None = Field(
        default=None,
        description=(
            "Custom system prompt. Built-in agents layer it on top of their default system prompt "
            "rather than replacing it; Claude Code can opt out via system_prompt_mode: replace. "
            "Each agent's doc page (docs/agents/) states the exact mechanism. "
            "Supports inline text or multi-line YAML strings. "
            "Mutually exclusive with system_prompt_file."
        ),
    )
    system_prompt_file: str | None = Field(
        default=None,
        description=(
            "Path to a file containing the system prompt (relative to task YAML). "
            "The file contents are loaded at task resolution time and set as system_prompt. "
            "Mutually exclusive with system_prompt."
        ),
    )
    context_window: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Cap, in tokens, on the context window the agent works within: the harness compacts "
            "the conversation before it outgrows this size, and never runs past the model's own "
            "window. None leaves the harness's default. Each agent type declares whether it applies "
            "the cap and in what range; one that cannot rejects it at load. See "
            "docs/agents/HARNESS_PARITY.md#the-context-window-cap-per-harness."
        ),
    )

    # Customizable ignore patterns for file tracking
    ignore_patterns: list[str] = MergeField(
        strategy="replace",
        default_factory=list,
        description=(
            "Pattern overrides applied when copying the workspace into a judge "
            "sub-agent sandbox. Plain entries add to the defaults; entries "
            "prefixed with '!' remove a default (gitignore-style negation)."
        ),
        validation_alias=AliasChoices("ignore_patterns", "additional_ignore_patterns"),
    )

    @field_validator("ignore_patterns")
    @classmethod
    def _validate_ignore_patterns(cls, values: list[str]) -> list[str]:
        from coder_eval.resources import normalize_ignore_pattern_entry

        return [normalize_ignore_pattern_entry(v) for v in values]

    @field_validator("system_prompt", mode="after")
    @classmethod
    def _blank_prompt_is_no_prompt(cls, v: str | None) -> str | None:
        """Collapse an empty or whitespace-only ``system_prompt`` to ``None``.

        Every agent branches on ``system_prompt is not None`` to decide whether a
        prompt was configured, so a blank string is the one value that reads as
        "configured" while carrying nothing — producing an empty *entire* system
        prompt under ``replace``, and empty ``system_instructions`` on Antigravity.
        Normalizing here fixes both, and makes ``check_replace_mode_has_prompt``
        reject ``replace`` + blank instead of silently honoring it.
        """
        return v if v is None or v.strip() else None

    def permits_tool(self, name: str, *aliases: str, scopes: bool = False) -> bool:
        """Whether ``allowed_tools`` / ``disallowed_tools`` let the agent use the canonical tool ``name``.

        ``aliases`` are other names for the same tool, such as a harness's native name. An unset or
        empty ``allowed_tools`` restricts nothing. ``scopes`` says whether the harness enforces a
        scoped entry such as ``WebFetch(domain:example.com)``. If it does, a scoped allow permits the
        tool and a scoped deny leaves it to the harness. If it does not, a scoped entry restricts: a
        scoped allow does not permit the tool, and a scoped deny refuses it.
        """
        names = (name, *aliases)
        allowed = (
            not self.allowed_tools
            or any(entry in names for entry in self.allowed_tools)
            or (scopes and any(entry.startswith(tuple(f"{n}(" for n in names)) for entry in self.allowed_tools))
        )
        return allowed and not self.denies_tool(name, *aliases, scopes=scopes)

    def denies_tool(self, name: str, *aliases: str, scopes: bool = False) -> bool:
        """Whether ``disallowed_tools`` names the tool, read as in ``permits_tool``."""
        names = (name, *aliases)
        return any(
            entry in names or (not scopes and entry.startswith(tuple(f"{n}(" for n in names)))
            for entry in self.disallowed_tools or []
        )

    def refused_web_tools(self, native_names: Mapping[str, str] | None = None, *, scopes: bool = False) -> list[str]:
        """The web tools (``WebSearch``, ``WebFetch``) that ``permits_tool`` refuses.

        Canonical names by default. With ``native_names`` (a harness's native name -> canonical
        name), the native names of the refused web tools, each also matched by its native name.
        """
        if native_names is None:
            return [tool for tool in _WEB_TOOLS if not self.permits_tool(tool, scopes=scopes)]
        return [
            native
            for native, canonical in native_names.items()
            if canonical in _WEB_TOOLS and not self.permits_tool(canonical, native, scopes=scopes)
        ]

    @model_validator(mode="after")
    def check_prompt_exclusivity(self) -> Self:
        """Ensure system_prompt and system_prompt_file are mutually exclusive."""
        if self.system_prompt is not None and self.system_prompt_file is not None:
            raise ValueError("Only one of 'system_prompt' or 'system_prompt_file' can be provided, not both")
        return self

    uses_api_backend: ClassVar[bool] = False
    """True when the agent reaches its model through ``API_BACKEND``; ``llm_only`` then allows the backend's hosts."""

    def egress_hosts(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """Normalized ``host:port`` targets this agent's own model API needs under ``network: llm_only``.

        The API backend's hosts are added only when ``uses_api_backend`` is true.
        ``env`` holds the host variables forwarded into the container. Pure: no I/O.
        Override on a plugin agent's config class.
        """
        return ()

    def required_env_names(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """Names of host env vars this agent needs inside a docker container, added to ``env_passthrough``.

        ``env`` is the host environment. Pure. Override on a plugin agent's config class.
        """
        return ()

    def host_env_error(self, env: Mapping[str, str]) -> str | None:
        """Why this config must not run with the host environment ``env``, else None.

        The batch dispatcher checks it on the host before any driver starts the task.
        Pure. Override on a plugin agent's config class.
        """
        return None

    def container_env(self, env: Mapping[str, str]) -> Mapping[str, str]:
        """Host-only variables the container must receive as an explicit ``NAME=value``, read from ``env``.

        The docker driver passes each one as ``--env NAME=value`` (an empty value when unset on
        the host), so an image ``ENV`` or a task's passthrough entry cannot set it. A value must
        hold no secret: it appears in the logged argv. Pure. Override on a plugin agent's config class.
        """
        return {}

    def api_key_target(self, env: Mapping[str, str]) -> tuple[str, str] | None:
        """``(key variable, host:port)`` when this config names the key it sends and where, else None.

        The regrade consent names both. Pure. Override on a plugin agent's config class.
        """
        return None

    @model_validator(mode="after")
    def check_context_window_supported(self) -> Self:
        """Reject a ``context_window`` the resolved agent type cannot apply.

        A type-less config defers the check to the concrete config it resolves to.
        An unsupported or out-of-range value fails here, at load, because a harness
        that drops it would run the variant uncapped and still label it capped.

        Rationale: .claude/notes/context-window.md § Recommended design
        """
        if self.context_window is None or self.type is None:
            return self
        bounds = type(self)._context_window_range
        if bounds is None:
            raise ValueError(
                f"context_window is not supported by agent type {self.type!s}; "
                + f"supported agent types: {', '.join(_kinds_supporting_context_window())}"
            )
        low, high = bounds
        if self.context_window < low or (high is not None and self.context_window > high):
            allowed = f"{low}-{high}" if high is not None else f">= {low}"
            raise ValueError(
                f"context_window {self.context_window} is out of range for agent type {self.type!s} "
                + f"(allowed: {allowed} tokens)"
            )
        return self


class ClaudeCodeAgentConfig(BaseAgentConfig):
    """Claude Code agent configuration."""

    type: Literal[AgentKind.CLAUDE_CODE]  # type: ignore[assignment]
    uses_api_backend: ClassVar[bool] = True

    # The CLI's own accepted auto-compact window range; it silently drops a
    # settings value outside it, so the bound is enforced here instead.
    _context_window_range: ClassVar[tuple[int, int | None] | None] = (100_000, 1_000_000)

    system_prompt_mode: SystemPromptMode = Field(
        default="append",
        description=(
            "How system_prompt combines with the Claude Code default prompt: 'append' layers it "
            "after the SDK 'claude_code' preset, keeping the default's behavioral guidance; "
            "'replace' sends it as the ENTIRE system prompt. Judge sub-agents force 'replace' so "
            "the scoring instrument never carries the coding-agent persona."
        ),
    )
    claude_settings: str | dict[str, Any] | None = MergeField(
        strategy="deep",
        default=None,
        description=(
            "Claude Code settings passed via --settings. Accepts a JSON-serializable dict "
            "(inlined) or a file path string. Use permissions.deny to block tool access to "
            'specific paths: {"permissions": {"deny": ["Read(/some/path/**)"]}}. '
            "Merged deeply across config layers when both sides are dicts; a str/None value replaces."
        ),
    )
    sdk_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Pass-through dict of Claude Code SDK ClaudeAgentOptions fields that coder_eval "
            "does not own directly (e.g. 'effort'). Keys must be valid ClaudeAgentOptions "
            "fields and must NOT be framework-managed (model/allowed_tools/permission_mode/...). "
            "Validated at YAML load; values are forwarded verbatim to the SDK."
        ),
    )
    setting_sources: list[SettingSource] | None = MergeField(
        strategy="replace",
        default=None,
        description=(
            "Claude Code setting sources to load (e.g., ['project', 'user']). "
            "Set to [] for maximum isolation (no host settings or hooks) — used by judge agents and simulators. "
            "Defaults to None, which at runtime becomes ['project'] so .mcp.json is discovered. "
            "Users may override this value for custom setting loading behavior."
        ),
    )

    @field_validator("sdk_options")
    @classmethod
    def _validate_sdk_options_keys(cls, v: dict[str, Any]) -> dict[str, Any]:
        if not v:
            return v
        for key in v:
            if key not in _VALID_SDK_OPTION_FIELDS:
                raise ValueError(
                    f"sdk_options key {key!r} is not a ClaudeAgentOptions field "
                    + f"(valid keys: {list(_USER_VISIBLE_SDK_FIELDS)})"
                )
            if key in _FRAMEWORK_OWNED_SDK_FIELDS:
                raise ValueError(
                    f"sdk_options key {key!r} is framework-managed; set it as a top-level AgentConfig field instead"
                )
        return v

    @model_validator(mode="after")
    def check_replace_mode_has_prompt(self) -> Self:
        """Reject ``system_prompt_mode: replace`` with no prompt to replace with.

        Without a configured prompt the options builder would fall back to the
        claude_code preset (the append regime) while run.json's
        ``system_prompt_semantics`` marker could label the run 'replace' —
        silently mis-bucketing trend dashboards. ``system_prompt_file`` counts:
        the task loader inlines it into ``system_prompt`` at resolution time
        (atomically — see ``resolve_agent_system_prompt``, which must never leave a
        half-updated config for this validator to see). A blank prompt does NOT
        count: ``_blank_prompt_is_no_prompt`` has already collapsed it to ``None``.
        """
        if self.system_prompt_mode == "replace" and self.system_prompt is None and self.system_prompt_file is None:
            raise ValueError(
                "system_prompt_mode='replace' requires system_prompt (or system_prompt_file) to be set — "
                + "there is no prompt to replace the Claude Code default with"
            )
        return self

    @model_validator(mode="after")
    def check_single_auto_compact_source(self) -> Self:
        """Reject ``context_window`` alongside ``claude_settings.autoCompactWindow``.

        ``context_window`` reaches the CLI as ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, which
        outranks the settings key, so the settings value would be silently ignored. Only an
        inline dict can be checked here; when ``claude_settings`` is a file path, the file's
        ``autoCompactWindow`` is overridden the same way, and the run is still capped at
        ``context_window``, which is what the task row records.
        """
        if (
            self.context_window is not None
            and isinstance(self.claude_settings, dict)
            and "autoCompactWindow" in self.claude_settings
        ):
            raise ValueError(
                "context_window and claude_settings.autoCompactWindow both set the auto-compact window; "
                + "set only context_window"
            )
        return self


_EFFORT_ONLY_SDK_OPTION_FIELDS: frozenset[str] = frozenset({"effort"})
# openai_codex.api.ReasoningEffort at the pinned SDK, listed here because base installs load this
# module without the SDK. A model may accept fewer tiers than Codex knows.
_CODEX_EFFORT_TIERS: frozenset[str] = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
# The canonical --reasoning-effort set of grok 1.0.112. A model may accept fewer tiers.
_GROK_EFFORT_TIERS: frozenset[str] = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


def _validate_effort_only_sdk_options(
    v: dict[str, Any], *, options: str, tiers: frozenset[str] | None = None
) -> dict[str, Any]:
    """Reject every ``sdk_options`` key but ``effort``, and an ``effort`` that is not a string in ``tiers``.

    ``options`` names the keys' owner in the error, e.g. ``"Codex options"``. ``tiers=None``
    accepts any string.
    """
    unknown = sorted(set(v) - _EFFORT_ONLY_SDK_OPTION_FIELDS)
    if unknown:
        raise ValueError(
            f"sdk_options keys {unknown} are not {options} coder_eval forwards "
            + f"(valid keys: {sorted(_EFFORT_ONLY_SDK_OPTION_FIELDS)})"
        )
    if "effort" not in v:
        return v
    effort = v["effort"]
    if not isinstance(effort, str):
        raise ValueError(f"sdk_options.effort must be a string tier, got {effort!r}")
    if tiers is not None and effort not in tiers:
        raise ValueError(f"sdk_options.effort must be one of {sorted(tiers)}, got {effort!r}")
    return v


class CodexAgentConfig(BaseAgentConfig):
    """Codex agent configuration."""

    type: Literal[AgentKind.CODEX]  # type: ignore[assignment]

    sdk_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Pass-through options coder_eval forwards to Codex. Allowed keys: "
            f"{sorted(_EFFORT_ONLY_SDK_OPTION_FIELDS)}. 'effort' is the reasoning-effort tier, sent "
            f"as the effort of every turn; one of {sorted(_CODEX_EFFORT_TIERS)}, of which a model "
            "may accept fewer. Unset leaves the model_reasoning_effort in the host "
            "$CODEX_HOME/config.toml, or else the model's default."
        ),
    )

    # Codex clamps the value to the model's catalog maximum itself and compacts at 90% of it.
    # The floor rejects a window too small to work in, such as a dropped "000" or a YAML
    # `yes` that loads as 1.
    _context_window_range: ClassVar[tuple[int, int | None] | None] = (32_768, None)

    tool_output_token_limit: int | None = Field(
        default=10_000,
        ge=1_024,
        le=1_000_000,
        description=(
            "Cap, in tokens, on each tool output Codex shows the model, passed as Codex's "
            "tool_output_token_limit. The default is the cap Codex gives the models in its own "
            "catalog; without it, a model the catalog does not know gets a much smaller fallback "
            "cap (10,000 bytes). Command output is also capped by the exec tool's own per-call "
            "limit (10000 tokens unless the model asks for more), so a higher value applies in "
            "full only to MCP and other tool outputs. None leaves the tool_output_token_limit in the "
            "host $CODEX_HOME/config.toml, or else Codex's own per-model default."
        ),
    )

    @field_validator("sdk_options")
    @classmethod
    def _validate_sdk_options(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _validate_effort_only_sdk_options(v, options="Codex options", tiers=_CODEX_EFFORT_TIERS)

    def egress_hosts(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """The ``CODEX_BASE_URL`` host when it is forwarded, else ``api.openai.com``.

        ``CodexAgent._resolve_base_url`` is the authority for that variable.

        Raises:
            ValueError: ``CODEX_BASE_URL`` names a host or port that cannot be allowlisted.
        """
        base_url = env.get("CODEX_BASE_URL")
        if not base_url:
            return ("api.openai.com:443",)
        target = url_egress_target("CODEX_BASE_URL", base_url)
        return (target,) if target is not None else ()


# Mirrors google.antigravity.types.ThinkingLevel as a plain Literal so this module
# imports without the optional SDK -- base installs must load every config class.
type ThinkingLevel = Literal["minimal", "low", "medium", "high", "xhigh"]
_ANTIGRAVITY_THINKING_LEVELS: frozenset[str] = frozenset(get_args(ThinkingLevel.__value__))


class AntigravityAgentConfig(BaseAgentConfig):
    """Antigravity agent configuration (Google's Gemini coding agent harness).

    Runs via the ``google-antigravity`` SDK's local harness, authenticated with
    ``GEMINI_API_KEY``. ``model`` defaults (when unset on the task / ``--model`` /
    ``ANTIGRAVITY_MODEL``) to the SDK's own default, ``gemini-4-hydrogen``.
    """

    type: Literal[AgentKind.ANTIGRAVITY]  # type: ignore[assignment]

    thinking_level: ThinkingLevel = Field(
        default="medium",
        description=(
            f"Gemini reasoning effort, one of {list(get_args(ThinkingLevel.__value__))}. 'medium' is Google's "
            "recommended daily-driver default — the API otherwise defaults to the more expensive 'high'."
        ),
    )

    sdk_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Pass-through options coder_eval forwards to Antigravity. Allowed keys: "
            f"{sorted(_EFFORT_ONLY_SDK_OPTION_FIELDS)}. 'effort' sets the thinking level, one of "
            f"{sorted(_ANTIGRAVITY_THINKING_LEVELS)}. It overrides the default thinking_level; "
            "setting it and a different, non-default thinking_level is an error."
        ),
    )

    @field_validator("sdk_options")
    @classmethod
    def _validate_sdk_options(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _validate_effort_only_sdk_options(v, options="Antigravity options", tiers=_ANTIGRAVITY_THINKING_LEVELS)

    @model_validator(mode="after")
    def check_single_effort_source(self) -> Self:
        """Reject ``sdk_options.effort`` alongside a different ``thinking_level`` that is not the default.

        Compared by value, not by ``model_fields_set``: the docker driver re-validates a
        ``model_dump()`` of the task, which marks the default ``thinking_level`` as set.
        """
        effort = self.sdk_options.get("effort")
        default = type(self).model_fields["thinking_level"].default
        if effort is not None and self.thinking_level not in (default, effort):
            raise ValueError(
                f"sdk_options.effort {effort!r} and thinking_level {self.thinking_level!r} both set the "
                + "thinking level; set only one"
            )
        return self

    @property
    def effective_thinking_level(self) -> ThinkingLevel:
        """``sdk_options.effort`` when set, else ``thinking_level``."""
        return self.sdk_options.get("effort", self.thinking_level)

    def egress_hosts(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """The Gemini API host, the only one the local harness contacts."""
        return ("generativelanguage.googleapis.com:443",)


class OpenCodeAgentConfig(BaseAgentConfig):
    """OpenCode agent configuration (the open-source terminal coding agent).

    Drives the ``opencode`` CLI in non-interactive mode
    (``opencode run --format json``), which streams newline-delimited JSON events
    on stdout. ``model`` is OpenCode's ``provider/model`` form (e.g.
    ``deepseek/deepseek-v4-pro``) and is passed through verbatim via ``-m``.

    Permission handling is derived from the inherited ``permission_mode``: every
    mode except :attr:`PermissionMode.PLAN` passes ``--auto`` so an unattended
    eval run never blocks on an interactive approval prompt.
    """

    type: Literal[AgentKind.OPENCODE]  # type: ignore[assignment]

    variant: str | None = Field(
        default=None,
        description=(
            "Provider-specific reasoning effort passed through as OpenCode's --variant "
            "(e.g. 'minimal', 'high', 'max'). None leaves the provider default."
        ),
    )
    sdk_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Pass-through options coder_eval forwards to OpenCode. Allowed keys: "
            f"{sorted(_EFFORT_ONLY_SDK_OPTION_FIELDS)}. 'effort' is sent as --variant, so it must be "
            "one of the model's variants; setting it and a different variant is an error."
        ),
    )
    pure: bool = Field(
        default=True,
        description=(
            "Run OpenCode with --pure (no external plugins), isolating the sandbox from "
            "host-level OpenCode plugin config. Mirrors the isolation rationale behind "
            "the Claude agent's `setting_sources: []`. Set False to load host plugins."
        ),
    )
    require_token_telemetry: bool = Field(
        default=True,
        description=(
            "Fail a turn that finished steps but captured no token counts, instead of scoring "
            "it. On by default: such a turn is missing from every token aggregate and its "
            "max_total_tokens / max_usd budget gates can never trip. Set False only for a "
            "provider or auth mode that genuinely reports no usage, where crashing every turn "
            "would make the harness unusable — the turn is then warned about and scored. This "
            "never relaxes the separate event-vocabulary check (a stream with no recognized "
            "events still fails), since no provider quirk explains that."
        ),
    )

    @field_validator("sdk_options")
    @classmethod
    def _validate_sdk_options(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _validate_effort_only_sdk_options(v, options="OpenCode options")

    @model_validator(mode="after")
    def check_single_effort_source(self) -> Self:
        """Reject ``sdk_options.effort`` alongside a different ``variant``."""
        effort = self.sdk_options.get("effort")
        if effort is not None and self.variant is not None and effort != self.variant:
            raise ValueError(
                f"sdk_options.effort {effort!r} and variant {self.variant!r} both set --variant; set only one"
            )
        return self

    @property
    def effective_variant(self) -> str | None:
        """``variant`` when set, else ``sdk_options.effort``."""
        return self.variant if self.variant is not None else self.sdk_options.get("effort")


# A STRICT SUPERSET of ThinkingLevel, so Pi gets its own literal -- reuse would
# forbid valid Pi levels. Confirmed against ``pi --help`` on Pi 0.87.1.
type PiThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]

_PI_PROVIDER_HOSTS: dict[str, str] = {
    "openrouter": "openrouter.ai:443",
    "anthropic": "api.anthropic.com:443",
    "openai": "api.openai.com:443",
    "google": "generativelanguage.googleapis.com:443",
}


class PiAgentConfig(BaseAgentConfig):
    """Pi agent configuration (the ``pi`` Node coding agent — https://pi.dev/).

    Drives the ``pi`` CLI in JSON print mode (``pi -p --mode json``), which streams
    newline-delimited JSON events on stdout. ``model`` is Pi's provider-prefixed
    ``provider/model`` form, passed through verbatim via ``--model``.

    Each ``communicate()`` is one ``pi`` subprocess, so a dialog task relies on a
    per-agent ``--session-dir`` + stable ``--session-id`` for continuity.

    ``system_prompt`` IS enforced. ``allowed_tools`` / ``disallowed_tools`` are NOT
    forwarded (the shared defaults name Claude-namespaced tools that do not exist in
    Pi's toolset, so forwarding them would strip the agent of ALL tools), nor is
    ``permission_mode``, nor is ``system_prompt_file`` read -- both warned about at
    ``start()``. ``plugins`` skills ARE injected. See ``docs/agents/PI.md``.

    Rationale: .claude/notes/agents.md § Pi
    """

    type: Literal[AgentKind.PI]  # type: ignore[assignment]

    thinking_level: PiThinkingLevel = Field(
        default="medium",
        description="Pi reasoning effort passed as --thinking (off/minimal/low/medium/high/xhigh/max).",
    )

    def egress_hosts(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """The API host of the ``provider/`` prefix of ``model``; OpenRouter when unknown or unset.

        Any other provider needs its host in ``sandbox.docker.egress_allowlist``.
        """
        provider, _, model_id = (self.model or "").partition("/")
        return (_PI_PROVIDER_HOSTS.get(provider if model_id else "", "openrouter.ai:443"),)


_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_GROK_CLI_RESPONSE_DEFAULT_SECS = 300
_GROK_CLI_APPENDED_PATHS = ("/chat/completions", "/responses")

GROK_XAI_HOST = "api.x.ai"

type GrokApiBackend = Literal["chat_completions", "responses"]
type GrokReasoningSummary = Literal["none", "auto", "concise", "detailed"]


class GrokEndpoint(StrEnum):
    """The provider family of a Grok Build ``base_url`` host; no ``base_url`` is xAI."""

    XAI = "xai"
    AZURE = "azure"
    BEDROCK = "bedrock"
    OTHER = "other"


_GROK_ENDPOINT_HOSTS: tuple[tuple[GrokEndpoint, re.Pattern[str]], ...] = (
    (GrokEndpoint.XAI, re.compile(re.escape(GROK_XAI_HOST))),
    (
        GrokEndpoint.AZURE,
        re.compile(r"[a-z0-9-]+\.(?:openai|services\.ai|cognitiveservices)\.azure\.(?:com|us|cn)"),
    ),
    (
        GrokEndpoint.BEDROCK,
        re.compile(r"bedrock-runtime(?:-fips)?\.[a-z0-9-]+\.amazonaws\.com|bedrock-mantle\.[a-z0-9-]+\.api\.aws"),
    ),
)

GROK_XAI_KEY_ENV = "XAI_API_KEY"
"""The variable that holds the xAI key: the default ``api_key_env``, the only key allowed with no ``base_url``."""

GROK_KEY_ENDPOINTS: Mapping[str, GrokEndpoint] = MappingProxyType(
    {
        GROK_XAI_KEY_ENV: GrokEndpoint.XAI,
        "AWS_BEARER_TOKEN_BEDROCK": GrokEndpoint.BEDROCK,
    }
)
"""The built-in key pairs: a task may send each key only to its own endpoint family, over https."""

_GROK_ENDPOINT_LABELS: Mapping[GrokEndpoint, str] = MappingProxyType(
    {
        GrokEndpoint.XAI: GROK_XAI_HOST,
        GrokEndpoint.AZURE: "an Azure host",
        GrokEndpoint.BEDROCK: "an AWS Bedrock host",
        GrokEndpoint.OTHER: "another host",
    }
)

GROK_ENDPOINTS_ENV = "CODER_EVAL_GROK_ENDPOINTS"
"""Host-only variable: the operator's ``host[:port]=KEY_VAR`` entries, the only other allowed pairs."""

_GROK_ENDPOINTS_SHAPE = (
    "each entry must be 'host=KEY_VAR' or 'host:port=KEY_VAR' "
    + "(a DNS name or IPv4 address, port 1-65535, and an environment variable name)"
)


class GrokListedKey(NamedTuple):
    """One operator-listed pair: the key variable, and whether the entry gave an explicit port."""

    key_env: str
    explicit_port: bool
    """A bare host allows only ``https`` on port 443; ``host:port`` allows ``http`` or ``https`` on that port."""


def parse_grok_endpoints(raw: str) -> dict[str, GrokListedKey]:
    """Parse a ``CODER_EVAL_GROK_ENDPOINTS`` value into ``{host:port: GrokListedKey}``.

    Entries are comma-separated ``host=KEY_VAR`` or ``host:port=KEY_VAR``. The host is
    lowercased, and a bare host means port 443. An empty value lists nothing.

    Raises:
        ValueError: An entry is malformed, or a host is listed twice. The message names
            the entry by its 1-based position and never echoes its text, because a
            malformed entry can hold a key value written by mistake.
    """
    endpoints: dict[str, GrokListedKey] = {}
    if not raw.strip():
        return endpoints
    for index, entry in enumerate(raw.split(","), start=1):
        host, sep, key_env = (part.strip() for part in entry.partition("="))
        label = f"{GROK_ENDPOINTS_ENV} entry {index}"
        if not sep:
            raise ValueError(f"{label} has no '=': {_GROK_ENDPOINTS_SHAPE}")
        try:
            target = normalize_egress_target(host)
        except ValueError:
            raise ValueError(f"{label} has an invalid host: {_GROK_ENDPOINTS_SHAPE}") from None
        if not _ENV_VAR_NAME.fullmatch(key_env):
            raise ValueError(f"{label} (host {target}) has no variable name after '=': {_GROK_ENDPOINTS_SHAPE}")
        if target in endpoints:
            raise ValueError(f"{GROK_ENDPOINTS_ENV} lists {target} more than once")
        endpoints[target] = GrokListedKey(key_env, explicit_port=":" in host)
    return endpoints


class GrokBuildAgentConfig(BaseAgentConfig):
    """Grok Build agent configuration (xAI's ``grok`` CLI, driven headless over ``streaming-json``).

    ``base_url`` points the CLI at an OpenAI-compatible endpoint such as Azure Foundry; unset
    keeps grok's built-in xAI endpoint. ``api_key_env`` is the NAME of the variable that holds
    the key: only the name is written into the CLI's generated config. ``host_env_error``
    decides which key may go to which host, and under ``driver: docker`` only an allowed
    key is forwarded into the container. ``system_prompt`` and
    ``plugins`` skills are enforced; of the tool lists only the web tools and ``Agent`` are.
    See ``docs/agents/GROK_BUILD.md``.

    Rationale: .claude/notes/agents.md § Grok Build
    """

    type: Literal[AgentKind.GROK_BUILD]  # type: ignore[assignment]

    base_url: str | None = Field(
        default=None,
        description=(
            "OpenAI-compatible base URL of the model endpoint, e.g. "
            "'https://<resource>.openai.azure.com/openai/v1' for Azure Foundry. The CLI appends the API path "
            "itself ('/chat/completions' or '/responses', see api_backend). None keeps grok's built-in xAI "
            "endpoint. Requires 'model', which any config layer may supply."
        ),
    )
    api_key_env: str = Field(
        default=GROK_XAI_KEY_ENV,
        description=(
            "Name of the environment variable that holds the API key (sent as a Bearer token). "
            "Only the name reaches the CLI's config; under driver: docker the variable is forwarded "
            "into the container."
        ),
    )
    sdk_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Options coder_eval forwards to the grok CLI. Allowed keys: "
            f"{sorted(_EFFORT_ONLY_SDK_OPTION_FIELDS)}. 'effort' is passed as --reasoning-effort; one "
            f"of {sorted(_GROK_EFFORT_TIERS)}, of which a model may accept fewer (Azure Foundry's "
            "grok-4.7 accepts minimal to xhigh). Unset sends no effort and the model's default applies."
        ),
    )

    response_timeout: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Seconds the grok CLI waits for a model response before it gives up (its idle timeout and its "
            f"headless retry deadline, both {_GROK_CLI_RESPONSE_DEFAULT_SECS} by default). Raise it for slow "
            "endpoints. run_limits.turn_timeout still bounds the whole turn."
        ),
    )
    api_backend: GrokApiBackend | None = Field(
        default=None,
        description=(
            "API format the grok CLI uses for this model, written as api_backend on the model's generated "
            "entry. Unset means 'responses' when base_url is an AWS Bedrock host "
            "(bedrock-runtime[-fips].<region>.amazonaws.com, bedrock-mantle.<region>.api.aws), else the CLI's "
            "default 'chat_completions'. Requires 'model'."
        ),
    )
    reasoning_summary: GrokReasoningSummary | None = Field(
        default=None,
        description=(
            "Responses API only: written as reasoning_summary on the model's generated entry. 'none' omits "
            "the field (Bedrock Mantle and Azure Foundry reject a summary). Unset means 'none' on the "
            "Responses API at a Bedrock host, else the CLI's default ('concise'). A value with an api_backend other "
            "than 'responses' fails at start. Requires 'model'."
        ),
    )

    # Written as the model's context_window, which drives grok's auto-compaction.
    _context_window_range: ClassVar[tuple[int, int | None] | None] = (32_768, None)

    @field_validator("sdk_options")
    @classmethod
    def _validate_sdk_options(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _validate_effort_only_sdk_options(v, options="Grok Build options", tiers=_GROK_EFFORT_TIERS)

    @field_validator("response_timeout", mode="before")
    @classmethod
    def _reject_bool_response_timeout(cls, v: object) -> object:
        if isinstance(v, bool):
            raise ValueError("response_timeout must be a number of seconds, not a boolean")
        return v

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("base_url must be an http(s) URL with a host")
        if parts.username is not None or parts.password is not None:
            raise ValueError("base_url must not carry credentials: put the key in the variable api_key_env names")
        if parts.query or parts.fragment:
            raise ValueError("base_url must not carry a query string or fragment: the grok CLI appends a path")
        try:
            valid_port = parts.port != 0
        except ValueError:
            valid_port = False
        if not valid_port:
            raise ValueError("base_url has an invalid port: it must be a number from 1 to 65535")
        v = v.rstrip("/")
        for suffix in _GROK_CLI_APPENDED_PATHS:
            if v.endswith(suffix):
                raise ValueError(
                    f"base_url must not end in {suffix}: the grok CLI appends that path itself "
                    + "(use e.g. https://<resource>.openai.azure.com/openai/v1)"
                )
        return v

    @field_validator("api_key_env")
    @classmethod
    def _validate_api_key_env(cls, v: str) -> str:
        if not _ENV_VAR_NAME.fullmatch(v):
            raise ValueError(f"api_key_env must be an environment variable name, got {v!r}")
        return v

    def egress_hosts(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """The ``base_url`` host when set, else ``GROK_XAI_HOST``; nothing when ``host_env_error`` refuses the pair.

        Raises:
            ValueError: ``base_url`` names a host or port that cannot be allowlisted.
        """
        if self.host_env_error(env) is not None:
            return ()
        if self.base_url is not None and url_egress_target("agent.base_url", self.base_url) is None:
            return ()
        return (self.key_target,)

    @property
    def endpoint(self) -> GrokEndpoint:
        """The provider family of the ``base_url`` host."""
        if self.base_url is None:
            return GrokEndpoint.XAI
        host = urlsplit(self.base_url).hostname or ""
        return next((kind for kind, pattern in _GROK_ENDPOINT_HOSTS if pattern.fullmatch(host)), GrokEndpoint.OTHER)

    @property
    def key_target(self) -> str:
        """The ``host:port`` the CLI sends the key to: the ``base_url``'s, else xAI's."""
        return f"{GROK_XAI_HOST}:443" if self.base_url is None else url_host_port(self.base_url)

    def host_env_error(self, env: Mapping[str, str]) -> str | None:
        """Refuse ``api_key_env`` at ``key_target`` unless it is a built-in or an operator-listed pair.

        Built-in: ``GROK_KEY_ENDPOINTS`` over https, and ``XAI_API_KEY`` with no ``base_url``.
        Else ``GROK_ENDPOINTS_ENV`` in ``env`` must map ``key_target`` to ``api_key_env``, over
        https unless the entry gave an explicit port. The message names the variable and host,
        never a value.

        Rationale: .claude/notes/agents.md § Grok Build
        """
        key_env = self.api_key_env
        try:
            listed = parse_grok_endpoints(env.get(GROK_ENDPOINTS_ENV, ""))
        except ValueError as e:
            return f"grok-build: {e} (see docs/agents/GROK_BUILD.md)."
        if self.base_url is None:
            if key_env == GROK_XAI_KEY_ENV:
                return None
            return (
                f"grok-build: with no base_url the CLI sends its key to {GROK_XAI_HOST}, so api_key_env must be "
                + f"{GROK_XAI_KEY_ENV}, not {key_env} (see docs/agents/GROK_BUILD.md)."
            )
        target = self.key_target
        https = urlsplit(self.base_url).scheme == "https"
        listing = listed.get(target)
        if listing is not None and listing.key_env == key_env and (https or listing.explicit_port):
            return None
        if GROK_KEY_ENDPOINTS.get(key_env) is self.endpoint and https:
            return None
        pairs = " and ".join(
            f"{name} to {_GROK_ENDPOINT_LABELS[endpoint]}" for name, endpoint in GROK_KEY_ENDPOINTS.items()
        )
        return (
            f"grok-build: api_key_env {key_env} may not be sent to base_url host {target}. The built-in pairs are "
            + f"{pairs}, over https. A listed bare host allows https only. Any other "
            + f"endpoint, Azure Foundry included, must be listed on the host in {GROK_ENDPOINTS_ENV} "
            + f"('{target}={key_env}'); list it only if you trust that host with that key "
            + "(see docs/agents/GROK_BUILD.md)."
        )

    def required_env_names(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """``api_key_env`` when ``host_env_error`` allows the pair.

        Rationale: .claude/notes/agents.md § Grok Build
        """
        return (self.api_key_env,) if self.host_env_error(env) is None else ()

    def container_env(self, env: Mapping[str, str]) -> Mapping[str, str]:
        """``GROK_ENDPOINTS_ENV`` with the host's value, empty when unset: only the operator sets it."""
        return {GROK_ENDPOINTS_ENV: env.get(GROK_ENDPOINTS_ENV, "")}

    def api_key_target(self, env: Mapping[str, str]) -> tuple[str, str] | None:
        """``(api_key_env, key_target)`` when ``host_env_error`` allows the pair."""
        return None if self.host_env_error(env) is not None else (self.api_key_env, self.key_target)


class DelegateAgentConfig(BaseAgentConfig):
    """Delegate agent configuration (UiPath Autopilot's Delegate agent).

    Drives the Node host that the public ``@uipath/delegate-stdio`` npm package ships, which
    runs the ``@uipath/delegate-sdk`` agent behind a stdio JSON-Lines protocol. The SDK's
    reasoning runs in the UiPath backend; its tools (shell, file, Office, PDF) execute locally
    through a bundled interop process, so file-based success criteria work as usual. See
    ``docs/agents/DELEGATE.md``.

    ``allowed_tools`` / ``disallowed_tools`` / ``system_prompt`` / ``system_prompt_file``
    have no Delegate SDK equivalent and are warned about, not enforced, at ``start()``.
    ``setting_sources`` is not inherited at all (it is Claude-Code-only, declared on
    ``ClaudeCodeAgentConfig``, not ``BaseAgentConfig``), so setting it here is a plain
    validation error rather than a silent no-op. ``permission_mode`` is silently ignored
    (the SDK has no permission-prompt concept). ``plugins`` skills ARE injected (first
    plugin's ``<path>/skills`` wins).
    """

    type: Literal[AgentKind.DELEGATE]  # type: ignore[assignment]

    sdk_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Pass-through dict of delegate-stdio init options that coder_eval does not own "
            f"directly. Allowed keys: {sorted(_EFFORT_ONLY_SDK_OPTION_FIELDS)}. 'effort' is the "
            "reasoning-effort tier (documented values: low/medium/high/xhigh/max): it must be a "
            "string, forwarded as-is, and the host ignores a tier it does not recognize."
        ),
    )
    project_id: str | None = Field(
        default=None,
        description=(
            "Client-side wiki-routing key (never sent to the backend). None means session-scoped "
            "wiki state under a server-assigned session id instead of a stable project directory."
        ),
    )
    session_id: str | None = Field(
        default=None,
        description=(
            "Pins the Delegate SDK session id used when a turn omits one, for deterministic "
            "wiki-path routing. Unlike project_id this IS a backend entity: a pinned id skips "
            "session creation, so it must be one the backend accepts. project_id takes precedence."
        ),
    )
    enable_computer_use: bool = Field(
        default=False,
        description=(
            "Forwarded as the SDK's enableComputerUse. False (the default, and NOT the SDK's own "
            "default of True) drops screenshots/window-list/focused-element/UI-automation tools "
            "only — file, shell, Office and PDF tools are unaffected. Kept off by default because "
            "this is a headless eval harness: True requires macOS Accessibility/Screen-Recording "
            "grants that a CI runner does not have, and throws unconditionally on Linux."
        ),
    )

    @field_validator("sdk_options")
    @classmethod
    def _validate_sdk_options(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _validate_effort_only_sdk_options(v, options="delegate-stdio init options")


class NoneAgentConfig(BaseAgentConfig):
    """No-op ("agentless") agent configuration.

    Selected with ``agent: {type: none}``. Binds to ``NoOpAgent`` (Null Object
    pattern): coder-eval sets up the sandbox, runs ``pre_run``, and checks the
    success_criteria directly — the agent's ``start``/``communicate``/``stop``
    are no-ops and no model API call is made. Use for system / canary checks
    (e.g. Orchestrator or Integration Service connectivity) that reuse the eval
    infrastructure (sandbox, reports, evalboard, ADX) without involving an agent.

    The task must declare no ``initial_prompt`` / ``initial_prompt_file`` and no
    ``simulation`` (no agent reads them), and every criterion must be
    agent-independent (no ``requires_agent`` criteria) — enforced by
    ``TaskDefinition.check_none_agent``. The inherited ``model`` / prompt /
    tool fields are accepted but ignored.
    """

    type: Literal[AgentKind.NONE]  # type: ignore[assignment]


# Concrete subclasses only (not BaseAgentConfig): the discriminator must be a
# Literal. parse_agent_config returns BaseAgentConfig when type=None.
type AgentConfig = Annotated[
    ClaudeCodeAgentConfig
    | CodexAgentConfig
    | AntigravityAgentConfig
    | OpenCodeAgentConfig
    | PiAgentConfig
    | GrokBuildAgentConfig
    | DelegateAgentConfig
    | NoneAgentConfig,
    Field(discriminator="type"),
]


def parse_agent_config(**kwargs: Any) -> BaseAgentConfig:
    """Factory function for agent configuration with registry-driven dispatch.

    Routes to the config class the agent registry binds to the ``type`` kind —
    ``ClaudeCodeAgentConfig`` / ``CodexAgentConfig`` / ``NoneAgentConfig`` for the
    built-ins, or any plugin-registered config subclass. If ``type`` is None (or
    omitted) returns a bare ``BaseAgentConfig`` so type resolution can happen
    later at the experiment / CLI layer.

    This replaces the import-time ``TypeAdapter(AgentConfig)`` discriminated-union
    dispatch (which could only ever see the built-in kinds) with a per-kind
    lookup resolved *after* plugin load — the BYOA seam.

    Args:
        **kwargs: Configuration fields including the ``type`` kind.

    Returns:
        The registered config subclass for ``type``, or ``BaseAgentConfig`` when
        ``type`` is None.

    Raises:
        ValueError: If ``type`` is a kind no agent is registered for.
        ValidationError: If configuration values are invalid for the config class.

    Example:
        >>> cfg = parse_agent_config(type="claude-code", model="claude-opus-4-7")
        >>> isinstance(cfg, ClaudeCodeAgentConfig)
        True
    """
    from coder_eval.agents.registry import AgentRegistry
    from coder_eval.plugins import ensure_plugins_loaded

    agent_type = kwargs.get("type")

    if agent_type is None:
        # No type specified - return BaseAgentConfig with type=None
        # This allows type resolution to happen at the experiment/CLI layer
        filtered_kwargs = {k: v for k, v in kwargs.items() if k != "type"}
        return BaseAgentConfig(**filtered_kwargs)

    ensure_plugins_loaded()
    registration = AgentRegistry.get(agent_type)
    if registration is None:
        raise AgentRegistry.unregistered_kind_error(agent_type)
    return registration.config_class.model_validate(kwargs)


def _kinds_supporting_context_window() -> list[str]:
    """Registered agent kinds whose config class can apply ``context_window``."""
    from coder_eval.agents.registry import AgentRegistry

    return [
        kind
        for kind in sorted(AgentRegistry.list_kinds())
        if (reg := AgentRegistry.get(kind)) is not None and reg.config_class._context_window_range is not None
    ]


def _coerce_agent_config(value: Any) -> Any:
    """Coerce a raw agent-config dict to its registered subclass via the registry.

    Already-built config instances (and ``None``) pass through untouched.
    """
    if isinstance(value, dict):
        return parse_agent_config(**value)
    return value


# The canonical annotation for a resolved agent config. BeforeValidator routes a
# dict through registry dispatch so plugin kinds resolve to their subclass;
# SerializeAsAny keeps subclass-only fields on model_dump(). Used by every persisted
# agent-config field, so the round-trip guarantee is uniform.
type ResolvedAgentConfig = Annotated[SerializeAsAny[BaseAgentConfig], BeforeValidator(_coerce_agent_config)]
