"""Antigravity, Google's Gemini coding harness, under the local-harness SDK (arch#six-built-ins-two).

An adapter harness (ADR 0021): `launch` is one turn's data for `coder_eval_antigravity/adapter.py`,
which runs the `google-antigravity` agent inside the environment and stores every step and every
change of the conversation's cumulative usage. What stays on the host is the preflight and
`during`, which reads the decoder from 0.8 of the turn's budget, or from `NO_BUDGET_CLOSE_SECONDS`
when it has none, and closes the turn only when it waits on a backgrounded job; any other open turn
is left to the runner's deadline, which a turn with no budget does not have.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from types import MappingProxyType
from typing import ClassVar

from coder_eval.spi import (
    AdapterHarness,
    AdapterLaunch,
    AdapterTurn,
    ApiRoute,
    BaseAgentConfig,
    HarnessContract,
    HarnessSettings,
    LaunchSpec,
    PreflightProblem,
    Settings,
    ToolNameMap,
)
from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_antigravity.contract import CONTRACT, PINNED_SDK_VERSION, SDK_PACKAGE, TOOL_NAMES
from coder_eval_antigravity.decode import AntigravityDecoder
from coder_eval_antigravity.launch import build_launch, effective_model
from coder_eval_antigravity.settings import AntigravitySettings


logger = logging.getLogger(__name__)

CLOSE_FRACTION = 0.8
"""The share of the turn budget, from the turn request, after which a turn that waits on a
backgrounded job is closed.

The rest is the margin in which the close and the idle line land before the runner's deadline,
whose ``timeout`` outranks every verdict."""

NO_BUDGET_CLOSE_SECONDS = 600.0
"""When a turn with no budget, and so no fraction to take, that waits on a backgrounded job is closed.

Without it a job that never ends, such as a server the model started, would hold the turn
forever."""

CLOSE_POLL_SECONDS = 0.1
"""How often a turn past its bound is read again: the model can finish its reply after the bound."""

NO_KEY = "the antigravity harness needs GEMINI_API_KEY: the Gemini Developer API authenticates with it"
"""Why `plan` refuses a run with no Gemini credential."""


class AntigravityHarness(AdapterHarness[AntigravityDecoder]):
    """The ``antigravity`` kind. Prompt, skills, tool lists and ``plan`` all reach the harness."""

    kind: ClassVar[str] = "antigravity"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = AntigravityAgentConfig
    tool_names: ClassVar[ToolNameMap | None] = TOOL_NAMES
    settings_model: ClassVar[type[HarnessSettings] | None] = AntigravitySettings
    pinned: ClassVar[Mapping[str, str]] = MappingProxyType({SDK_PACKAGE: PINNED_SDK_VERSION})

    def __init__(self) -> None:
        super().__init__(AntigravityDecoder())

    @classmethod
    def preflight(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> list[PreflightProblem]:
        """Refuse a run with no Gemini key and an unverified SDK.

        The endpoint is the Gemini Developer API, and its key is an `AntigravitySettings` field.
        The key row comes first, then the base's pinned-SDK row.
        """
        problems = [] if AntigravitySettings.of(harness_settings).gemini_api_key else [PreflightProblem(NO_KEY)]
        return problems + super().preflight(config, settings, harness_settings)

    @classmethod
    def effective_model(
        cls, config: BaseAgentConfig, route: ApiRoute | None, harness_settings: HarnessSettings | None
    ) -> str | None:
        """The task's model, else ``ANTIGRAVITY_MODEL``, else `DEFAULT_MODEL`, as `config_data` pins it."""
        del route
        return effective_model(config, AntigravitySettings.of(harness_settings))

    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        """The turn's data for the adapter: the binary, its overlay, the key, and the conversation.

        Raises:
            TypeError: the plan resolved another kind's config.
            ValueError: the build recorded no agent HOME, so no conversation could be kept.
        """
        return build_launch(spec)

    async def during(self, turn: AdapterTurn) -> None:
        """From `CLOSE_FRACTION` of the budget, or from `NO_BUDGET_CLOSE_SECONDS` with none, close
        the turn as soon as it waits on a backgrounded job.

        A turn that never waits on a job is left to the runner's deadline, and with no budget there
        is none. The end of the turn cancels this wait.
        """
        budget = turn.turn_timeout_s
        wait = NO_BUDGET_CLOSE_SECONDS if budget is None else CLOSE_FRACTION * budget
        await asyncio.sleep(wait)
        while not turn.stopped:
            if waits_on_a_backgrounded_job(self._decoder):
                logger.info("the turn waiting on a backgrounded job is closed, past its bound of %.0f s", wait)
                await turn.close()
                return
            await asyncio.sleep(CLOSE_POLL_SECONDS)


def waits_on_a_backgrounded_job(decoder: AntigravityDecoder) -> bool:
    """Whether the model finished its reply over a ``run_command`` still ACTIVE."""
    return decoder.has_orphaned_tool_call and decoder.ended_on_a_reply
