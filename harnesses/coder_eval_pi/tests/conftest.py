"""What every Pi suite builds: a resolved config, the `LaunchSpec` around it and a stored line.

Factories rather than values, because nearly every case varies one field of the config and reads
what the launch or the decoder made of it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from coder_eval.spi import ApiRoute, HarnessLine, HarnessSource, LaunchSpec, Settings
from coder_eval.testing import harness_line
from coder_eval.testing.conformance import conformance_spec
from coder_eval_pi.config import PiAgentConfig
from coder_eval_pi.decode import PiDecoder


WORKSPACE = "/workspace/pi"
"""The path a spec records. No case writes to it: the launch only ever repeats the value."""

HOME = "/home/agent"
"""Where the session directory goes. No case writes to it either."""

PLUGIN_ROOT = "/scratch/plugins"
"""Where the builder staged the plugin tree, whose ``skills`` view is what ``--skill`` takes."""


@pytest.fixture
def agent_config() -> Callable[..., PiAgentConfig]:
    def make(**fields: Any) -> PiAgentConfig:
        return PiAgentConfig(type="pi", **fields)

    return make


@pytest.fixture
def spec(agent_config: Callable[..., PiAgentConfig]) -> Callable[..., LaunchSpec]:
    def make(
        *,
        config: object | None = None,
        route: ApiRoute | None = None,
        settings: Settings | None = None,
        skill_roots: tuple[str, ...] = (),
        home: str | None = HOME,
        session: str | None = None,
        prompt: str = "do the thing",
        **config_fields: Any,
    ) -> LaunchSpec:
        return conformance_spec(
            config if config is not None else agent_config(**config_fields),  # type: ignore[arg-type]
            workspace_cwd=WORKSPACE,
            home=home,
            prompt=prompt,
            route=route,
            settings=settings if settings is not None else Settings(),
            session=session,
            skill_roots=skill_roots,
        )

    return make


@pytest.fixture
def decoder() -> PiDecoder:
    return PiDecoder()


@pytest.fixture
def line() -> Callable[..., HarnessLine]:
    """One stored line, from the payload a case wants the decoder to read."""

    def make(payload: dict[str, Any], *, src: HarnessSource = "stdout", text: str | None = None) -> HarnessLine:
        return harness_line(text if text is not None else json.dumps(payload), src=src)

    return make
