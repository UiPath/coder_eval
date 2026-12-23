"""OpenAI Codex over the app-server SDK, which runs in the replicate's adapter (arch#six-built-ins-two).

An adapter harness (ADR 0021): `launch` is one turn's data for `coder_eval_codex/adapter.py`, which
runs the `openai-codex` client inside the environment and stores every notification. What stays
on the host is the version probe, the preflight and `after`, which mines each sub-agent's rollout
back onto the same stream through the environment.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import ClassVar

from coder_eval.spi import (
    AdapterHarness,
    AdapterLaunch,
    AdapterTurn,
    ApiRoute,
    BaseAgentConfig,
    Environment,
    HarnessContract,
    HarnessSettings,
    LaunchSpec,
    PreflightProblem,
    Settings,
    base_url_problem,
    probe_executable,
    version_number,
)
from coder_eval_codex.config import CodexAgentConfig
from coder_eval_codex.contract import (
    CLI_BIN_PACKAGE,
    CODEX_KEY_VAR,
    CONTRACT,
    EXECUTABLE,
    PINNED_SDK_VERSION,
    ROLLOUT_NOTIFICATION,
    SDK_PACKAGE,
)
from coder_eval_codex.decode import CodexDecoder
from coder_eval_codex.launch import build_launch, cli_bin_dir, effective_model, sessions_root
from coder_eval_codex.rollout import find_rollout, parse_rollout_generations
from coder_eval_codex.settings import CodexSettings


logger = logging.getLogger(__name__)

MODEL_PATH = "agent.model"
"""The lineage path a preflight problem about the pinned model points at."""


class CodexHarness(AdapterHarness[CodexDecoder]):
    """The ``codex`` kind. The system prompt and the staged skills reach the app-server."""

    kind: ClassVar[str] = "codex"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = CodexAgentConfig
    executable: ClassVar[str | None] = EXECUTABLE
    settings_model: ClassVar[type[HarnessSettings] | None] = CodexSettings
    pinned: ClassVar[Mapping[str, str]] = MappingProxyType(
        {SDK_PACKAGE: PINNED_SDK_VERSION, CLI_BIN_PACKAGE: PINNED_SDK_VERSION}
    )
    """The SDK and its binary package, one release: a tree that has drifted would speak one wire
    and run another, and the mismatch is silent until the first turn."""

    def __init__(self) -> None:
        super().__init__(CodexDecoder())

    @classmethod
    def preflight(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> list[PreflightProblem]:
        """Refuse an unverified SDK pair, a custom endpoint with no model to send it, and an endpoint
        that is not an http(s) URL with a host, has a malformed host or port, or carries a
        credential, a query or a fragment.

        The model row comes FIRST: `plan` refuses on the first problem's ``path``, and it is the
        only one that names a config field to point a reader at. The endpoint goes on the
        app-server's argv, which a process list shows, so its message never repeats the URL.
        """
        codex = CodexSettings.of(harness_settings)
        problems: list[PreflightProblem] = []
        if isinstance(config, CodexAgentConfig) and codex.codex_base_url and not effective_model(config, codex):
            problems.append(
                PreflightProblem(
                    "codex_base_url names a custom endpoint, whose model is a deployment name: "
                    + "set agent.model or CODEX_MODEL",
                    path=MODEL_PATH,
                )
            )
        if codex.codex_base_url:
            refused = base_url_problem(
                codex.codex_base_url,
                variable="CODEX_BASE_URL",
                key_variable=CODEX_KEY_VAR,
                query_hint="set CODEX_API_VERSION for the api-version, and ",
            )
            if refused is not None:
                problems.append(PreflightProblem(refused))
        return problems + super().preflight(config, settings, harness_settings)

    @classmethod
    def effective_model(
        cls, config: BaseAgentConfig, route: ApiRoute | None, harness_settings: HarnessSettings | None
    ) -> str | None:
        """The task's model, else ``CODEX_MODEL``, as `thread_options` pins it."""
        del route
        return effective_model(config, CodexSettings.of(harness_settings))

    async def probe(self, env: Environment, *, path_prepend: Sequence[str] = ()) -> str | None:
        """The binary's version inside the environment, reduced to its dotted numbers.

        ``codex --version`` prints ``codex-cli 0.156.1``, and both the record and the contract's
        `version_range` want the number; an answer that carries none is kept verbatim.

        The SDK's own binary directory goes LAST on the prepend, so a local environment reads the
        version of the file its launch will spawn rather than whatever stale `codex` the host has
        on PATH, while a directory the run prepended on purpose still wins. Under an isolated
        driver that host path is not in the container and the image's own binary answers.
        """
        directory = cli_bin_dir()
        prepend = (*path_prepend, directory) if directory is not None else tuple(path_prepend)
        found = await probe_executable(env, EXECUTABLE, path_prepend=prepend)
        return None if found is None else version_number(found)

    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        """The turn's data for the adapter: the app-server, its overlay and key, and the thread."""
        return build_launch(spec)

    async def after(self, turn: AdapterTurn) -> None:
        """Mine the rollout of each child thread the decoder saw spawned in this turn."""
        await mine_rollouts(turn, self._decoder.pending_subagents)


async def mine_rollouts(turn: AdapterTurn, pending: Sequence[tuple[str, str | None]]) -> None:
    """Feed each spawned child's on-disk rollout back onto the stream, as stored lines.

    The bytes are notified before they are decoded (arch#rule-raw-stream-truth), so a replay reproduces the nested
    steps with no file access at all. The app-server has exited when `after` runs, so each rollout
    is final and gets one look; a turn the runner stopped is mined too, since its children were
    billed. Best effort: a child whose rollout is absent keeps the returned message the decoder's
    own fallback nests.
    """
    if not pending:
        return
    root = sessions_root(turn.spec)
    for thread_id, model in pending:
        try:
            await _mine_one(turn, root, thread_id, model)
        except Exception:
            logger.exception("mining the rollout of codex sub-agent thread %s failed", thread_id)


async def _mine_one(turn: AdapterTurn, root: str, thread_id: str, model: str | None) -> None:
    """One child thread's rollout, notified generation by generation."""
    path = await _find_rollout(turn.environment, root, thread_id)
    if path is None:
        logger.debug("no rollout found for codex sub-agent thread %s", thread_id)
        return
    text = (await turn.environment.read(path)).decode("utf-8", errors="replace")
    for generation in parse_rollout_generations(text):
        turn.notify(
            {
                "method": ROLLOUT_NOTIFICATION,
                "params": {
                    "thread_id": thread_id,
                    "model": model,
                    "items": generation["items"],
                    "tokens": generation["tokens"],
                },
            }
        )


async def _find_rollout(env: Environment, root: str, thread_id: str) -> str | None:
    """The thread's rollout file under ``root``, from one walk; a ``root`` that is not there walks nothing."""
    if not await env.exists(root):
        return None
    found = find_rollout(await env.walk(root), thread_id)
    return None if found is None else f"{root}/{found}"
