"""The agentless harness: coder-eval builds the sandbox, runs ``pre_run`` and grades it.

No process starts and no model is called, so the turn is one empty completed turn and the
contract exempts it from the reducer's empty-turn rule.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import ClassVar

from coder_eval.spi import (
    AttemptOutcome,
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    Enforcement,
    Fact,
    HarnessContract,
    HarnessLine,
    LaunchSpec,
    TimingBasis,
    UsageGranularity,
)
from coder_eval_none.config import NoneAgentConfig


class _NoFacts:
    """No line is ever written, and the turn carries no fact of its own: the runner's lines close it."""

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        del line
        return ()

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        del outcome
        return ()


class NoneHarness(CliHarness[_NoFacts]):
    """The ``none`` kind. Honours nothing, decodes nothing, and always completes.

    It refuses nothing at `plan`, and with no executable its version is unmeasured.
    """

    kind: ClassVar[str] = "none"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = HarnessContract(
        system_prompt=Enforcement.UNSUPPORTED,
        plugin_skills=Enforcement.UNSUPPORTED,
        permission_mode=Enforcement.UNSUPPORTED,
        allowed_tools=Enforcement.UNSUPPORTED,
        disallowed_tools=Enforcement.UNSUPPORTED,
        cooperative_stop=False,
        reports_cost=True,
        honours_route=False,
        usage_granularity=UsageGranularity.TURN,
        timing_basis=TimingBasis.TURN_CLOCK,
        stall_seconds=None,
        empty_turn_exempt=True,
    )
    config_model: ClassVar[type[BaseAgentConfig]] = NoneAgentConfig

    def __init__(self) -> None:
        super().__init__(_NoFacts())

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        """No process: the runner opens and closes one empty turn."""
        del spec
        return None
