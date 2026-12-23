"""Claude Code over the Claude Agent SDK, which runs in the replicate's adapter (arch#six-built-ins-two).

An adapter harness (ADR 0021): `launch` is one turn's data for `coder_eval_claude/adapter.py`,
which rebuilds the SDK's options from it, spawns the CLI inside the environment and runs the
vendor client there. What stays on the host is the version probe, the preflight and the decoder;
one instance lives per replicate, and `finish` resets the decoder.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import ClassVar

from coder_eval.spi import (
    AdapterHarness,
    AdapterLaunch,
    ApiRoute,
    BaseAgentConfig,
    HarnessContract,
    HarnessSettings,
    LaunchSpec,
    PreflightProblem,
    Settings,
    ToolNameMap,
)
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.contract import CONTRACT, EXECUTABLE, SDK_OPTION_FIELDS, TOOL_NAMES
from coder_eval_claude.decode import ClaudeDecoder
from coder_eval_claude.launch import (
    PINNED_SDK_VERSION,
    SDK_PACKAGE,
    effective_model,
    offered_tools,
    options_data,
    overlay,
    root_host_refusal,
)
from coder_eval_claude.settings import ClaudeSettings


SDK_OPTIONS_PATH = "agent.sdk_options"
"""The lineage path a preflight problem about `sdk_options` points at."""

ALLOWED_TOOLS_PATH = "agent.allowed_tools"
"""The lineage path of the staged-skills problem: the list that does not offer `Skill`."""

DISALLOWED_TOOLS_PATH = "agent.disallowed_tools"
"""The lineage path of the staged-skills problem when the deny list names `Skill`."""

SKILL_TOOL = "Skill"
"""The tool the CLI loads a staged skill through."""

SKILLS_NOT_OFFERED = (
    "Claude Code offers only the tools in agent.allowed_tools, and Skill is not one; "
    + "add Skill to agent.allowed_tools, or remove agent.plugins"
)

SKILLS_DENIED = (
    "Claude Code does not load a staged skill when agent.disallowed_tools denies Skill; "
    + "remove Skill from agent.disallowed_tools, or remove agent.plugins"
)


class ClaudeHarness(AdapterHarness[ClaudeDecoder]):
    """The ``claude-code`` kind. Every uniform agent field reaches the SDK, and it hosts in-process tools."""

    kind: ClassVar[str] = "claude-code"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = ClaudeCodeAgentConfig
    settings_model: ClassVar[type[HarnessSettings] | None] = ClaudeSettings
    tool_names: ClassVar[ToolNameMap | None] = TOOL_NAMES
    executable: ClassVar[str | None] = EXECUTABLE
    pinned: ClassVar[Mapping[str, str]] = MappingProxyType({SDK_PACKAGE: PINNED_SDK_VERSION})
    """The adapter reads a private method of this SDK, so another release is a guess."""
    hosts_in_process_tools: ClassVar[bool] = True

    def __init__(self) -> None:
        super().__init__(ClaudeDecoder())

    @classmethod
    def preflight(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> list[PreflightProblem]:
        """Refuse an unverified SDK, an `sdk_options` key it has no field for, and staged skills it cannot load.

        The framework-owned half of the `sdk_options` check lives on the config model, which is a
        statement about coder-eval's own fields; this half is a fact of the pinned SDK
        (`SDK_OPTION_FIELDS`) and so lives here, beside the pin. Staged skills need `Skill` among
        the offered tools, which a set `allowed_tools` restricts, and not denied: a bare `Skill` in
        `disallowed_tools` is refused at that list, before the allowlist row, so a config gets one
        skills row. A rule such as ``Skill(<name>)`` is not the tool and is not refused.

        The pinned-SDK row (the base's) comes LAST: `plan` refuses on the first problem's ``path``,
        and only the `sdk_options` rows and the skills row carry one — a config with both problems
        keeps its lineage pointer.
        """
        if not isinstance(config, ClaudeCodeAgentConfig):
            return []
        problems = [
            PreflightProblem(f"sdk_options key {key!r} is not a ClaudeAgentOptions field", path=SDK_OPTIONS_PATH)
            for key in config.sdk_options
            if key not in SDK_OPTION_FIELDS
        ]
        offered = offered_tools(config.allowed_tools)
        if config.plugins and SKILL_TOOL in (config.disallowed_tools or ()):
            problems.append(PreflightProblem(SKILLS_DENIED, path=DISALLOWED_TOOLS_PATH))
        elif config.plugins and offered is not None and SKILL_TOOL not in offered:
            problems.append(PreflightProblem(SKILLS_NOT_OFFERED, path=ALLOWED_TOOLS_PATH))
        return problems + super().preflight(config, settings, harness_settings)

    @classmethod
    def effective_model(
        cls, config: BaseAgentConfig, route: ApiRoute | None, harness_settings: HarnessSettings | None
    ) -> str | None:
        """The model `options_data` sends: the task's, else the route's, as a Bedrock profile on Bedrock."""
        del harness_settings
        return effective_model(config, route)

    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        """The turn's data for the adapter: the options, the CLI to spawn, and the overlay.

        The overlay travels on the launch, never in the options or the argv: its credential-named
        entries reach the adapter in the credentials message only.

        Raises:
            ValueError: the CLI would refuse the turn as root (`root_host_refusal`).
        """
        if (refusal := root_host_refusal(spec)) is not None:
            raise ValueError(refusal)
        return AdapterLaunch(request={"options": options_data(spec), "cli_path": EXECUTABLE}, env=overlay(spec))
