"""What every Grok Build suite builds: a resolved config and the `LaunchSpec` around it.

Factories rather than values, because nearly every case varies one field of the config and reads
what the launch made of it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from coder_eval.spi import ApiRoute, HarnessSettings, LaunchSpec, Settings
from coder_eval.testing.conformance import conformance_spec
from coder_eval_grok.config import GrokAgentConfig


WORKSPACE = "/workspace/grok"
"""The path a spec records. No case writes to it: the launch only ever repeats the value."""

HOME = "/home/agent"
"""The agent HOME the grok home goes under. No case writes to it either."""


@pytest.fixture
def agent_config() -> Callable[..., GrokAgentConfig]:
    def make(**fields: Any) -> GrokAgentConfig:
        return GrokAgentConfig(type="grok-build", **fields)

    return make


@pytest.fixture
def spec(agent_config: Callable[..., GrokAgentConfig]) -> Callable[..., LaunchSpec]:
    def make(
        *,
        config: object | None = None,
        route: ApiRoute | None = None,
        settings: Settings | None = None,
        harness_settings: HarnessSettings | None = None,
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
            harness_settings=harness_settings,
            session=session,
            skill_roots=skill_roots,
        )

    return make
