"""The ``freehand`` CLI over ``freehand -p - --json`` (arch#six-built-ins-two).

A `cli` harness: the runner spawns the process, writes the prompt on its stdin, tees its stdout into
`stream.jsonl` and hands each line back here. One instance lives per replicate, so the
``FREEHAND_HOME`` folder it names at construction holds the sessions of that replicate and nothing
else (ADR 0025#freehand-home-per-replicate). The class contract declares both provider keys;
`contract_for` puts the configured provider's key first (ADR 0025#freehand-key-by-provider).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from typing import ClassVar
from urllib.parse import urlsplit

from coder_eval.spi import (
    ApiBackend,
    ApiRoute,
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    Environment,
    HarnessContract,
    HarnessSettings,
    LaunchSpec,
    PreflightProblem,
    Settings,
    ToolNameMap,
    base_url_problem,
)
from coder_eval_freehand.config import FreehandAgentConfig
from coder_eval_freehand.contract import CONTRACT, EXECUTABLE, GATEWAY_KEY_VAR, OPENAI_KEY, PROVIDERS, RESPONSES_PATH
from coder_eval_freehand.decode import FreehandDecoder
from coder_eval_freehand.launch import build_launch, model_id, openai_base_url
from coder_eval_freehand.settings import FreehandSettings


NATIVE_WINDOWS = os.name == "nt"
"""Whether the host is native Windows, where Freehand refuses to run but answers ``--version``."""

NO_MODEL = "freehand needs agent.model on the direct backend, for example claude-haiku-4-5-20251001"

OPENAI_ON_BEDROCK = "freehand runs the openai provider on the direct or the litellm backend, not bedrock"

API_PATH = f"FREEHAND_OPENAI_BASE_URL names an API path: set the base URL, freehand adds {RESPONSES_PATH}"


class FreehandHarness(CliHarness[FreehandDecoder]):
    """The ``freehand`` kind. Its one tool is ``bash``, and it reports its usage for each model call, from its
    session journal."""

    kind: ClassVar[str] = "freehand"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = FreehandAgentConfig
    tool_names: ClassVar[ToolNameMap | None] = None
    executable: ClassVar[str | None] = EXECUTABLE
    settings_model: ClassVar[type[HarnessSettings] | None] = FreehandSettings

    def __init__(self) -> None:
        super().__init__(FreehandDecoder())
        self._home_id = uuid.uuid4().hex

    @classmethod
    def contract_for(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> HarnessContract:
        """`CONTRACT` with the configured provider's key first and the other key after it."""
        del settings, harness_settings
        if not isinstance(config, FreehandAgentConfig):
            return CONTRACT
        first = PROVIDERS[config.provider].key_variable
        rest = tuple(name for name in CONTRACT.credential_variables if name != first)
        return CONTRACT.model_copy(update={"credential_variables": (first, *rest)})

    @classmethod
    def preflight(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> list[PreflightProblem]:
        """No model on the direct backend (Freehand's own default is not a cheap model), the openai
        provider on Bedrock, or an endpoint that `base_url_problem` refuses: ``FREEHAND_OPENAI_BASE_URL``
        for the openai provider on the direct backend (also when its path ends in ``/responses``), or
        ``LITELLM_BASE_URL``.

        On Bedrock and LiteLLM the route's model is the model when the task sets none. The endpoint
        problem has no ``path``, and its message never repeats the URL, which Freehand saves in the
        session's ``config.json``.
        """
        if not isinstance(config, FreehandAgentConfig):
            return []
        problems: list[PreflightProblem] = []
        if not config.model and settings.api_backend is ApiBackend.DIRECT:
            problems.append(PreflightProblem(NO_MODEL, path="agent.model"))
        if config.provider == "openai" and settings.api_backend is ApiBackend.BEDROCK:
            problems.append(PreflightProblem(OPENAI_ON_BEDROCK, path="agent.provider"))
        refused = None
        if settings.api_backend is ApiBackend.DIRECT:
            if (endpoint := openai_base_url(config, harness_settings)) is not None:
                refused = base_url_problem(endpoint, variable="FREEHAND_OPENAI_BASE_URL", key_variable=OPENAI_KEY)
                if refused is None and urlsplit(endpoint).path.rstrip("/").endswith(RESPONSES_PATH):
                    refused = API_PATH
        elif settings.api_backend is ApiBackend.LITELLM and settings.litellm_base_url:
            refused = base_url_problem(
                settings.litellm_base_url, variable="LITELLM_BASE_URL", key_variable=GATEWAY_KEY_VAR
            )
        if refused is not None:
            problems.append(PreflightProblem(refused))
        return problems

    @classmethod
    def effective_model(
        cls, config: BaseAgentConfig, route: ApiRoute | None, harness_settings: HarnessSettings | None
    ) -> str | None:
        """The id the argv sends (`model_id`). It never raises."""
        del harness_settings
        return model_id(config.model, route)

    async def probe(self, env: Environment, *, path_prepend: Sequence[str] = ()) -> str | None:
        """``None`` on a native Windows host, so the run stops at the version probe
        (ADR 0025#freehand-docker-recommended); else the version ``freehand --version`` prints."""
        if NATIVE_WINDOWS:
            return None
        return await super().probe(env, path_prepend=path_prepend)

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        """The process for one turn, in this replicate's own ``FREEHAND_HOME``."""
        return build_launch(spec, home_id=self._home_id)
