"""What every Claude suite builds: one resolved config, the `LaunchSpec` around it, and the
options data that spec produces. Factories rather than values, because nearly every case varies one
field of the config and reads what the launch made of it."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from conformance_body import CLAUDE_BODY, RELAYED_SCHEMA, RELAYED_TOOL

from coder_eval.spi import (
    ApiRoute,
    HarnessLine,
    HarnessSettings,
    HarnessSource,
    InProcessTool,
    LaunchSpec,
    Settings,
    ToolSpec,
)
from coder_eval.testing import harness_line
from coder_eval.testing.conformance import conformance_spec, write_fake_cli
from coder_eval_claude import launch
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.contract import EXECUTABLE
from coder_eval_claude.decode import ClaudeDecoder
from coder_eval_claude.launch import options_data


WORKSPACE = "/workspace/claude"
"""The path a spec records. No case writes to it: the launch only ever repeats the value."""


@pytest.fixture(autouse=True)
def non_root_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host uid of 1000, so a case on a root host is not refused; the refusal cases set their own."""
    monkeypatch.setattr(launch, "_host_uid", lambda: 1000)


@pytest.fixture
def workspace() -> str:
    return WORKSPACE


@pytest.fixture
def agent_config() -> Callable[..., ClaudeCodeAgentConfig]:
    def make(**fields: Any) -> ClaudeCodeAgentConfig:
        return ClaudeCodeAgentConfig(type="claude-code", **fields)

    return make


@pytest.fixture
def spec(agent_config: Callable[..., ClaudeCodeAgentConfig]) -> Callable[..., LaunchSpec]:
    def make(
        *,
        config: object | None = None,
        route: ApiRoute | None = None,
        settings: Settings | None = None,
        harness_settings: HarnessSettings | None = None,
        staged_plugin_dirs: tuple[str, ...] = (),
        session: str | None = None,
        isolation: Any = "none",
        prompt: str = "do the thing",
        in_process_tools: tuple[InProcessTool, ...] = (),
        **config_fields: Any,
    ) -> LaunchSpec:
        return conformance_spec(
            config if config is not None else agent_config(**config_fields),  # type: ignore[arg-type]
            workspace_cwd=WORKSPACE,
            prompt=prompt,
            route=route,
            settings=settings if settings is not None else Settings(),
            harness_settings=harness_settings,
            staged_plugin_dirs=staged_plugin_dirs,
            session=session,
            isolation=isolation,
            in_process_tools=in_process_tools,
        )

    return make


@pytest.fixture
def built(spec: Callable[..., LaunchSpec]) -> Callable[..., Any]:
    """The options data a config produces, with everything else left at its default."""

    def make(**config_fields: Any) -> dict[str, Any]:
        return options_data(spec(**config_fields))

    return make


@pytest.fixture
def echo() -> InProcessTool:
    """The in-process tool `conformance_body.RELAY_BODY` calls: it answers ``echo <marker>``."""

    async def handler(arguments: Mapping[str, Any]) -> str:
        return f"echo {arguments.get('marker')}"

    return InProcessTool(
        ToolSpec(name=RELAYED_TOOL, description="Echo the marker.", input_schema=RELAYED_SCHEMA), handler
    )


@pytest.fixture
def decoder() -> ClaudeDecoder:
    return ClaudeDecoder()


@pytest.fixture
def line() -> Callable[..., HarnessLine]:
    """One stored stdout line, from the payload a case wants the decoder to read."""

    def make(payload: dict[str, Any], *, src: HarnessSource = "stdout", text: str | None = None) -> HarnessLine:
        return harness_line(text if text is not None else json.dumps(payload), src=src)

    return make


FAKE_VERSION = "2.1.278 (Claude Code)"
"""What the fake answers ``--version`` with, in the shape the real CLI prints it."""


@pytest.fixture
def fake_claude(tmp_path: Path) -> Path:
    """A fake ``claude`` on a directory a launch can put first on its PATH."""
    directory = tmp_path / "fake-bin"
    write_fake_cli(directory, EXECUTABLE, body=CLAUDE_BODY, version=FAKE_VERSION)
    return directory
