"""What every Codex suite builds: a resolved config and the `LaunchSpec` around it.

Factories rather than values, because nearly every case varies one field of the config or of the
settings and reads what the launch made of it.

`Settings` is always built explicitly here. `Settings()` reads ``os.environ``, and this plugin's
`preflight` and `thread_options` both read three Codex names off it, so a developer with
``CODEX_BASE_URL`` exported would otherwise see different answers from CI.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from coder_eval.spi import ApiRoute, LaunchSpec, Settings
from coder_eval.testing.conformance import conformance_spec
from coder_eval_codex.config import CodexAgentConfig
from coder_eval_codex.settings import CodexSettings


WORKSPACE = "/workspace/codex"
"""The path a spec records. No case writes to it: the launch only ever repeats the value."""

HOME = "/home/agent"
"""Where ``CODEX_HOME`` goes. No case writes to it either."""

PLUGIN_ROOT = "/scratch/plugins"
"""Where the builder staged the plugin tree, whose ``skills`` view the adapter copies."""


@pytest.fixture
def settings() -> Callable[..., CodexSettings]:
    """A `CodexSettings` with every name explicit, so no shell value reaches a case."""

    def make(**fields: Any) -> CodexSettings:
        explicit: dict[str, Any] = {
            "codex_api_key": None,
            "codex_base_url": None,
            "codex_api_version": None,
            "codex_model": None,
        }
        return CodexSettings(**(explicit | fields))

    return make


@pytest.fixture
def agent_config() -> Callable[..., CodexAgentConfig]:
    def make(**fields: Any) -> CodexAgentConfig:
        return CodexAgentConfig(type="codex", **fields)

    return make


@pytest.fixture
def spec(
    agent_config: Callable[..., CodexAgentConfig], settings: Callable[..., CodexSettings]
) -> Callable[..., LaunchSpec]:
    def make(
        *,
        config: object | None = None,
        route: ApiRoute | None = None,
        run_settings: Settings | None = None,
        harness_settings: CodexSettings | None = None,
        skill_roots: tuple[str, ...] = (),
        home: str | None = HOME,
        login_shell_home: str | None = None,
        session: str | None = None,
        prompt: str = "do the thing",
        isolation: Any = "none",
        **config_fields: Any,
    ) -> LaunchSpec:
        return conformance_spec(
            config if config is not None else agent_config(**config_fields),  # type: ignore[arg-type]
            workspace_cwd=WORKSPACE,
            home=home,
            prompt=prompt,
            route=route,
            settings=run_settings if run_settings is not None else Settings(),
            harness_settings=harness_settings if harness_settings is not None else settings(),
            session=session,
            isolation=isolation,
            skill_roots=skill_roots,
            login_shell_home=login_shell_home,
        )

    return make
