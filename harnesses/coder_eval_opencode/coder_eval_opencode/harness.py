"""OpenCode over ``opencode run --format json`` (arch#six-built-ins-two).

A `cli` harness: the runner spawns the process, tees its stdout into `stream.jsonl` and hands
each line back here. One instance lives per replicate, so the decoder's buffers and the session
the CLI reported survive the turns of one replicate and nothing else.
"""

from __future__ import annotations

from typing import ClassVar

from coder_eval.spi import (
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    HarnessContract,
    LaunchSpec,
    ToolNameMap,
)
from coder_eval_opencode.config import OpenCodeAgentConfig
from coder_eval_opencode.contract import CONTRACT, EXECUTABLE, TOOL_NAMES
from coder_eval_opencode.decode import OpenCodeDecoder
from coder_eval_opencode.launch import build_launch


class OpenCodeHarness(CliHarness[OpenCodeDecoder]):
    """The ``opencode`` kind. Every uniform agent field reaches the CLI.

    It refuses nothing at `plan`: the CLI owns its own provider configuration.
    """

    kind: ClassVar[str] = "opencode"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = OpenCodeAgentConfig
    tool_names: ClassVar[ToolNameMap | None] = TOOL_NAMES
    executable: ClassVar[str | None] = EXECUTABLE

    def __init__(self) -> None:
        super().__init__(OpenCodeDecoder())

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        return build_launch(spec)
