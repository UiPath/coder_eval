"""The ``agent:`` block: the base config every harness shares, and the installed kind configs.

Each kind config lives in its own harness package and is installed here by the registry, so the
kind list has one origin: the ``coder_eval.harnesses`` entry points. A process that imported
``schema`` alone therefore cannot build an ``agent:`` block that names a kind.

Rationale: docs/adr/0003-the-plugin-spi.md#unset-permission-mode-bypasspermissions
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Final, Literal, TypedDict

from pydantic import (
    AliasChoices,
    BeforeValidator,
    ConfigDict,
    Field,
    SerializeAsAny,
    field_validator,
    model_validator,
)

from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.enums import READ_ONLY_DENIED_TOOLS, PermissionMode
from coder_eval.schema.inputs.ignore_patterns import normalize_ignore_pattern_entry


type SettingSource = Literal["user", "project", "local"]
"""A vendor-neutral mirror of the Claude SDK's ``SettingSource``."""


type SystemPromptMode = Literal["append", "replace"]
"""How a configured ``system_prompt`` combines with the harness's own default prompt."""


class LocalPluginConfig(TypedDict):
    """A local skills source: a plugin root, or a bare skills directory."""

    type: Literal["local"]
    path: str


class BaseAgentConfig(Input):
    """What every harness accepts. A kind config adds its own fields on top."""

    model_config = ConfigDict(validate_assignment=True, populate_by_name=True)

    inherited_maps: ClassVar[tuple[str, ...]] = ("removed_keys", "legacy_unset_keys")

    removed_keys = MappingProxyType(
        {
            "system_prompt_file": "system_prompt_file is not a field; paste the file's text into system_prompt.",
            "context_window": "context_window is not a field; no task field sets the compact window.",
        }
    )

    legacy_unset_keys: ClassVar[Mapping[str, Any]] = MappingProxyType({"context_window": None})
    """The 0.12 keys of this kind that `migrate` drops: each at the 0.12 default given, where another
    value quarantines the row, or at any value where the default given is ``...`` (a value 0.12 derived,
    or one that does not change what the run did). ``context_window`` (0.12.13) is every kind's. A key
    here is not a field and has a `removed_keys` hint; the registry refuses the class otherwise."""

    agentless: ClassVar[bool] = False
    """Whether the kind runs no model at all, so no prompt is read and no criterion may need a
    trajectory. The agentless branch is a type, never a comparison against a kind name."""

    type: str | None = Field(
        default=None,
        description=(
            "The type of agent to use (claude-code, codex, or any plugin-registered kind). "
            "May be omitted on the task and supplied via experiment defaults or --type."
        ),
    )
    model: str | None = Field(default=None, description="Specific model to use (if applicable)")
    permission_mode: PermissionMode | None = Field(
        default=PermissionMode.BYPASS_PERMISSIONS,
        description=(
            "Permission mode for agent actions. Unset accepts all permissions; a harness with no modes records null."
        ),
    )
    allowed_tools: list[str] | None = Field(
        default=None, description="List of allowed tools (e.g., ['Read', 'Write', 'Bash'])"
    )
    disallowed_tools: list[str] | None = Field(
        default=None, description="List of disallowed tools (e.g., ['TodoWrite'])"
    )
    plugins: list[LocalPluginConfig] | None = Field(
        default=None, description="List of plugins (local skills/plugin sources)"
    )
    system_prompt: str | None = Field(
        default=None,
        description=(
            "Custom system prompt. Built-in agents layer it on top of their default system prompt "
            "rather than replacing it; Claude Code can opt out via system_prompt_mode: replace. "
            "Supports inline text or multi-line YAML strings."
        ),
    )
    ignore_patterns: list[str] = Field(
        default_factory=list,
        description=(
            "Pattern overrides applied when copying the workspace into a judge "
            "sub-agent sandbox. Read only inside an agent_judge criterion's agent: block; "
            "a non-empty task-level value is refused at plan (use sandbox.ignore_patterns "
            "for the template copy). Plain entries add to the defaults; entries "
            "prefixed with '!' remove a default (gitignore-style negation). "
            "`additional_ignore_patterns` is the 0.12.7 spelling and is still read."
        ),
        validation_alias=AliasChoices("ignore_patterns", "additional_ignore_patterns"),
    )

    @field_validator("ignore_patterns")
    @classmethod
    def _validate_ignore_patterns(cls, values: list[str]) -> list[str]:
        return [normalize_ignore_pattern_entry(value) for value in values]

    @model_validator(mode="before")
    @classmethod
    def _null_mode_is_unset(cls, data: Any) -> Any:
        """An explicit ``permission_mode: null`` is the same as leaving the key out.

        The key is removed, so the field is not in ``model_fields_set``, no layer dump carries it,
        and a lower layer's value or this kind's default applies.
        """
        if isinstance(data, dict) and "permission_mode" in data and data["permission_mode"] is None:
            return {key: value for key, value in data.items() if key != "permission_mode"}
        return data

    @field_validator("permission_mode", mode="after")
    @classmethod
    def _assigned_null_is_the_kind_default(cls, value: PermissionMode | None) -> PermissionMode | None:
        """Assigning ``None`` gives this kind's own default, as an unset key does at parse."""
        return cls.model_fields["permission_mode"].default if value is None else value

    @field_validator("system_prompt", mode="after")
    @classmethod
    def _blank_prompt_is_no_prompt(cls, value: str | None) -> str | None:
        """Collapse a blank ``system_prompt`` to ``None``.

        Every harness branches on ``system_prompt is not None`` to decide whether a prompt was
        configured, so a whitespace-only string is the one value that reads as configured while
        carrying nothing.
        """
        return value if value is None or value.strip() else None

    @property
    def denied_tools(self) -> tuple[str, ...]:
        """The canonical tools this config denies: ``disallowed_tools``, then
        ``READ_ONLY_DENIED_TOOLS`` under ``plan``, for a harness that has no plan mode of its own."""
        plan = READ_ONLY_DENIED_TOOLS if self.permission_mode is PermissionMode.PLAN else ()
        return (*(self.disallowed_tools or ()), *plan)


_KIND_CONFIGS: dict[str, type[BaseAgentConfig]] = {}
"""Kind name -> its config class, installed by the harness registry. Never written by hand."""


def install_kind_config(kind: str, config_class: type[BaseAgentConfig]) -> None:
    """Make ``kind`` resolvable by :func:`parse_agent_config`. Installing the same class twice is a no-op.

    Raises:
        TypeError: ``kind`` is already installed with a different class.
    """
    installed = _KIND_CONFIGS.get(kind)
    if installed is not None and installed is not config_class:
        raise TypeError(
            f"agent kind {kind!r} is already installed with {installed.__name__}; "
            + f"{config_class.__name__} cannot shadow it. Two harnesses must not claim one agent.type."
        )
    _KIND_CONFIGS[kind] = config_class


def kind_configs() -> Mapping[str, type[BaseAgentConfig]]:
    """Every installed kind's config class, read-only."""
    return MappingProxyType(_KIND_CONFIGS)


def _reset_kind_configs() -> None:  # pyright: ignore[reportUnusedFunction] - the test suite is its caller
    """Forget every installed kind. Tests only; the registry reinstalls on the next load."""
    _KIND_CONFIGS.clear()


ALL_EXTRA: Final = "all"
"""The extra that installs every built-in harness outside the base install."""

_DISTRIBUTION: Final = "coder-eval"
_TOOLING_EXTRA: Final = "dev"


def package_extras() -> tuple[str, ...]:
    """The user-facing extras of the installed `coder-eval` distribution; empty when it is not installed."""
    try:
        extras = importlib.metadata.metadata(_DISTRIBUTION).get_all("Provides-Extra")
    except importlib.metadata.PackageNotFoundError:
        return ()
    return tuple(sorted(extra for extra in extras or () if extra != _TOOLING_EXTRA))


def kind_extra(kind: str) -> str | None:
    """The extra that installs ``kind``'s harness: the extra named after the kind. ``None`` when no
    extra has that name, the name is ``all``, or the distribution is not installed."""
    return kind if kind != ALL_EXTRA and kind in package_extras() else None


def install_hint(agent_type: object) -> str:
    """``""``, or a ``"; …"`` tail that names the extra installing ``agent_type`` or lists the extras."""
    if not isinstance(agent_type, str):
        return ""
    extra = kind_extra(agent_type)
    if extra is not None:
        return f"; pip install 'coder-eval[{extra}]' installs it"
    extras = package_extras()
    if ALL_EXTRA in extras:
        install_all = f"pip install 'coder-eval[{ALL_EXTRA}]' installs every built-in harness"
        return f"; the extras are {', '.join(extras)}; {install_all}"
    return ""


def parse_agent_config(**kwargs: Any) -> BaseAgentConfig:
    """Build the config class that ``type`` names, or a bare ``BaseAgentConfig`` without one.

    Args:
        **kwargs: The ``agent:`` block's fields, including ``type``.

    Returns:
        The kind's config subclass, or ``BaseAgentConfig`` when ``type`` is ``None`` so a later
        layer can still supply the kind. A kind is resolvable only after the harness registry
        installed it, which the CLI root callback and the test suite's session fixture do.

    Raises:
        LookupError: no kind is installed yet, so ``type`` can name nothing.
        ValueError: ``type`` names no installed kind; the message names the extra that installs it,
            or lists the extras.
        ValidationError: a field is invalid for the kind's config class.
    """
    agent_type = kwargs.get("type")

    if agent_type is None:
        return BaseAgentConfig(**{key: value for key, value in kwargs.items() if key != "type"})

    installed = kind_configs()
    if not installed:
        raise LookupError("no harness kinds are installed; call coder_eval.harness.registry.load_harnesses() first")
    config_class = installed.get(agent_type) if isinstance(agent_type, str) else None
    if config_class is None:
        raise ValueError(
            f"unknown agent type {agent_type!r}; installed kinds are {sorted(installed)}{install_hint(agent_type)}"
        )
    return config_class.model_validate(kwargs)


def _coerce_agent_config(value: Any) -> Any:
    """Route a raw ``agent:`` dict with string keys through :func:`parse_agent_config`; pass anything
    else on, so pydantic refuses it as a ``ValidationError``."""
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return parse_agent_config(**value)
    return value


type ResolvedAgentConfig = Annotated[SerializeAsAny[BaseAgentConfig], BeforeValidator(_coerce_agent_config)]
"""The annotation every persisted agent-config field uses. The ``BeforeValidator`` routes a dict
to its kind class; ``SerializeAsAny`` keeps the subclass's own fields on ``model_dump()``."""
