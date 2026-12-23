"""xAI's ``grok`` CLI (Grok Build) over ``grok --output-format streaming-json`` (arch#six-built-ins-two).

A `cli` harness: the runner spawns the process, tees its stdout into `stream.jsonl` and hands
each line back here. One instance lives per replicate, so the ``GROK_HOME`` folder it names at
construction holds the sessions of that replicate and nothing else (ADR 0024#grok-home-per-replicate).
Importing this module prices ``grok-4.7`` at the rate of the core ``xai.grok-4.7`` row.
"""

from __future__ import annotations

from typing import ClassVar
from urllib.parse import urlsplit

from coder_eval.spi import (
    ApiBackend,
    ApiRoute,
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    HarnessContract,
    HarnessSettings,
    LaunchSpec,
    PreflightProblem,
    Requested,
    Settings,
    ToolNameMap,
    base_url_problem,
    builtin_rates,
    register_pricing,
)
from coder_eval_grok.config import GrokAgentConfig
from coder_eval_grok.contract import CONTRACT, CREDENTIAL, EXECUTABLE, GATEWAY_KEY_VAR, TOOL_NAMES
from coder_eval_grok.decode import GrokDecoder
from coder_eval_grok.launch import build_launch, mint_home_id, qualified_model, tool_sets
from coder_eval_grok.settings import GrokSettings


register_pricing({"grok-4.7": builtin_rates()["xai.grok-4.7"]})

NO_MODEL = "grok-build needs agent.model, for example grok-4.7, or LITELLM_MODEL on the litellm backend"

API_PATH = "GROK_BASE_URL names an API path: set the base URL, grok adds /chat/completions"

APPENDED_PATHS = ("/chat/completions", "/responses")

NO_NATIVE_TOOL = (
    "grok-build has no tool for any name left in agent.allowed_tools, and an empty tool list "
    + "grants grok every tool; add a tool grok has, such as Read or Bash"
)


class GrokHarness(CliHarness[GrokDecoder]):
    """The ``grok-build`` kind. Every uniform agent field reaches the CLI."""

    kind: ClassVar[str] = "grok-build"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = GrokAgentConfig
    tool_names: ClassVar[ToolNameMap | None] = TOOL_NAMES
    executable: ClassVar[str | None] = EXECUTABLE
    settings_model: ClassVar[type[HarnessSettings] | None] = GrokSettings

    def __init__(self) -> None:
        super().__init__(GrokDecoder())
        self._home_id = mint_home_id()

    @classmethod
    def preflight(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> list[PreflightProblem]:
        """Off the LiteLLM backend a config with no model, an allowlist that leaves no native tool, and
        the endpoint that `base_url_problem` refuses, in that order: on the direct backend
        ``GROK_BASE_URL``, also when its path ends in an API path that grok adds itself
        (`APPENDED_PATHS`), on the LiteLLM backend a ``LITELLM_BASE_URL`` that is set. On the LiteLLM
        backend the route's model (``LITELLM_MODEL``) is the model when the task sets none, and an
        unset ``LITELLM_BASE_URL`` or ``LITELLM_MODEL`` is the route check's refusal.

        The endpoint problem comes last: `plan` refuses with the first problem's ``path``, and it
        has none. The endpoint goes into the ``config.toml`` that grok saves, so its message never
        repeats the URL. The key is checked by the CLI.
        """
        if not isinstance(config, GrokAgentConfig):
            return []
        problems: list[PreflightProblem] = []
        if not config.model and settings.api_backend is not ApiBackend.LITELLM:
            problems.append(PreflightProblem(NO_MODEL, path="agent.model"))
        if tool_sets(config)[0] == frozenset():
            problems.append(PreflightProblem(NO_NATIVE_TOOL, path="agent.allowed_tools"))
        refused = None
        if settings.api_backend is ApiBackend.DIRECT:
            endpoint = GrokSettings.of(harness_settings).grok_base_url
            refused = base_url_problem(endpoint, variable="GROK_BASE_URL", key_variable=CREDENTIAL)
            if refused is None and urlsplit(endpoint).path.rstrip("/").endswith(APPENDED_PATHS):
                refused = API_PATH
        elif settings.api_backend is ApiBackend.LITELLM and settings.litellm_base_url:
            gateway = settings.litellm_base_url
            refused = base_url_problem(gateway, variable="LITELLM_BASE_URL", key_variable=GATEWAY_KEY_VAR)
        if refused is not None:
            problems.append(PreflightProblem(refused))
        return problems

    @classmethod
    def effective_model(
        cls, config: BaseAgentConfig, route: ApiRoute | None, harness_settings: HarnessSettings | None
    ) -> str | None:
        """The id the argv sends (`qualified_model`): the task's model, else the LiteLLM route's. It never
        raises: off Bedrock the model stays as written."""
        del harness_settings
        return qualified_model(config.model, route)

    def prepare_decoding(self, requested: Requested) -> None:
        """The decoder reads the reasoning under the convention of the pinned model's vendor
        (ADR 0024#grok-reasoning-by-signature)."""
        self._decoder.use_model(requested.model)

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        """The process for one turn, in this replicate's own ``GROK_HOME``."""
        return build_launch(spec, home_id=self._home_id)
