"""The ``pi`` Node coding agent over ``pi -p --mode json`` (arch#six-built-ins-two).

A `cli` harness: the runner spawns the process, tees its stdout into `stream.jsonl` and hands
each line back here. One instance lives per replicate, so the session id it mints at construction
and the decoder's buffers serve the turns of that replicate and nothing else.
"""

from __future__ import annotations

from typing import ClassVar

from coder_eval.spi import (
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    HarnessContract,
    HarnessSettings,
    LaunchSpec,
    PreflightProblem,
    Settings,
    ToolNameMap,
)
from coder_eval_pi.config import PiAgentConfig
from coder_eval_pi.contract import CONTRACT, EXECUTABLE, TOOL_NAMES
from coder_eval_pi.decode import PiDecoder
from coder_eval_pi.launch import active_tools, build_launch, mint_session_id


SKILL_READERS = frozenset({"read", "bash"})
"""The native tools Pi needs one of before it lists a staged skill (Pi 0.87.1, ``system-prompt.js:99-103``)."""

_SKILLS_UNREAD = "Pi lists staged skills only when read or bash is available (pi 0.87.1), and this tool set has neither"

SKILLS_UNREADABLE = f"{_SKILLS_UNREAD}; add Read or Bash to agent.allowed_tools, or remove agent.plugins"
SKILLS_DENIED = f"{_SKILLS_UNREAD}; remove Read or Bash from agent.disallowed_tools, or remove agent.plugins"
SKILLS_PLAN_DENIED = (
    f"{_SKILLS_UNREAD}: permission_mode plan denies Bash; add Read to agent.allowed_tools, " + "or remove agent.plugins"
)


class PiHarness(CliHarness[PiDecoder]):
    """The ``pi`` kind. Every uniform agent field reaches the CLI."""

    kind: ClassVar[str] = "pi"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = PiAgentConfig
    tool_names: ClassVar[ToolNameMap | None] = TOOL_NAMES
    executable: ClassVar[str | None] = EXECUTABLE

    def __init__(self) -> None:
        super().__init__(PiDecoder())
        self._session_id = mint_session_id()

    @classmethod
    def preflight(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> list[PreflightProblem]:
        """Staged skills that Pi would never list, because its tool set has neither ``read`` nor ``bash``.

        The set is `active_tools`, the one `tool_flags` passes. The one problem names the field
        that removed the readers: the deny list, then plan mode, else the allowlist. Neither
        settings is read: the CLI owns its own provider configuration.
        """
        del settings, harness_settings
        if not isinstance(config, PiAgentConfig) or not config.plugins:
            return []
        if active_tools(config) & SKILL_READERS:
            return []
        if active_tools(config.model_copy(update={"disallowed_tools": None})) & SKILL_READERS:
            return [PreflightProblem(SKILLS_DENIED, path="agent.disallowed_tools")]
        if active_tools(config.model_copy(update={"disallowed_tools": None, "permission_mode": None})) & SKILL_READERS:
            return [PreflightProblem(SKILLS_PLAN_DENIED, path="agent.permission_mode")]
        return [PreflightProblem(SKILLS_UNREADABLE, path="agent.allowed_tools")]

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        """The process for one turn, under this replicate's own session id.

        ``spec.session`` is not read: the minted id is what every turn of this replicate passes,
        so continuity cannot be lost to an id the CLI reported for itself.
        """
        return build_launch(spec, session_id=self._session_id)
