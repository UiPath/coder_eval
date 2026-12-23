"""What every Antigravity suite builds: a resolved config and the `LaunchSpec` around it.

Factories rather than values, because nearly every case varies one field of the config and reads
what the launch or the decoder made of it. The stored-line helpers are in `antigravity_steps`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from antigravity_steps import KEY, explicit_settings

from coder_eval.spi import ApiRoute, LaunchSpec, Settings
from coder_eval.testing.conformance import conformance_spec
from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_antigravity.decode import AntigravityDecoder
from coder_eval_antigravity.settings import AntigravitySettings


WORKSPACE = "/workspace/antigravity"
"""The path a spec records. No case writes to it: the launch only ever repeats the value."""

HOME = "/home/agent"
"""Where the conversations and the app data go. No case writes to it either."""


@pytest.fixture
def settings() -> Callable[..., AntigravitySettings]:
    return explicit_settings


@pytest.fixture
def agent_config() -> Callable[..., AntigravityAgentConfig]:
    def make(**fields: Any) -> AntigravityAgentConfig:
        return AntigravityAgentConfig(type="antigravity", **fields)

    return make


@pytest.fixture
def spec(agent_config: Callable[..., AntigravityAgentConfig]) -> Callable[..., LaunchSpec]:
    def make(
        *,
        config: object | None = None,
        route: ApiRoute | None = None,
        run_settings: Settings | None = None,
        harness_settings: AntigravitySettings | None = None,
        skill_roots: tuple[str, ...] = (),
        home: str | None = HOME,
        session: str | None = None,
        prompt: str = "do the thing",
        isolation: Any = "none",
        workspace: str = WORKSPACE,
        **config_fields: Any,
    ) -> LaunchSpec:
        return conformance_spec(
            config if config is not None else agent_config(**config_fields),  # type: ignore[arg-type]
            workspace_cwd=workspace,
            home=home,
            prompt=prompt,
            route=route,
            settings=run_settings if run_settings is not None else Settings(),
            harness_settings=harness_settings
            if harness_settings is not None
            else explicit_settings(gemini_api_key=KEY),
            session=session,
            isolation=isolation,
            skill_roots=skill_roots,
        )

    return make


@pytest.fixture
def decoder() -> AntigravityDecoder:
    return AntigravityDecoder()
