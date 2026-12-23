"""One Codex turn as the adapter's data: the app-server to spawn, its overlay, and the thread to open.

Nothing here starts a process: `build_launch` is the `AdapterLaunch` that `coder_eval_codex/adapter.py`
reads, and `thread_options` is what it opens the thread with. The endpoint, the API version and the
key come from the run's `CodexSettings`; a launch never reads the host's own environment (R06). The
key travels as a credential, never in the request and never in an argv.
"""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from coder_eval.spi import AdapterLaunch, BaseAgentConfig, LaunchSpec, toml_string
from coder_eval_codex.config import CodexAgentConfig
from coder_eval_codex.contract import (
    AGENTS_SKILLS_SUBDIR,
    APPROVAL_MODE,
    CODEX_HOME_SUBDIR,
    CODEX_HOME_VAR,
    CODEX_KEY_VAR,
    CUSTOM_PROVIDER_ID,
    EXECUTABLE,
    HOME_VAR,
    SANDBOX_MODE,
    SESSIONS_SUBDIR,
    STREAM_MAX_RETRIES,
    THREAD_OPENED_NOTIFICATION,
    WIRE_API,
    ZDOTDIR_VAR,
)
from coder_eval_codex.settings import CodexSettings


NO_PLUGIN_SYNC = ("-c", "features.plugins=false")
"""What stops the curated-plugins sync every app-server otherwise starts before its first thread.

With the feature on — its default in 0.156.1 — the binary `git fetch`es a repository whose
content changes over time into ``$CODEX_HOME/.tmp``, which makes a run depend on whatever was
merged upstream that day and leaks a process that outlives the turn."""

PINNED_LIMITS = ("-c", "tool_output_token_limit=10000", "-c", 'web_search="disabled"')
"""What stops a tool output cap that moves with the model name, and a run that reads the live web.

Without the first pair the binary takes the cap from its model catalog, so a model outside it (a
custom provider's deployment name) gets another cap; without the second the agent can search the
web, which no task setting switches off on Codex. The binary ignores an unknown key, and a bad
value stops the app-server at start. They are on the app-server's argv, so they hold for every
thread that it opens, a sub-agent's included."""

APP_SERVER_ARGV = ("app-server", "--listen", "stdio://", *NO_PLUGIN_SYNC, *PINNED_LIMITS)
"""What turns the binary into the JSON-RPC server the SDK talks to over stdio."""

CLI_BIN_MODULE = "codex_cli_bin"
"""The package whose ``bin/codex`` (``bin/codex.exe`` on Windows) the SDK ships, and the binary a
local run names by path."""

CLI_BIN_DIR = "bin"
"""Where that package keeps the binary."""

THREAD_OPENED_METHOD = "thread_opened"
"""The `AdapterLaunch.methods` key the adapter reads `THREAD_OPENED_NOTIFICATION` under."""


def build_launch(spec: LaunchSpec) -> AdapterLaunch:
    """The app-server the adapter's SDK spawns, the overlay it spawns it with, and the thread data.

    With a login-shell dir, ``HOME`` and ``ZDOTDIR`` point at it: codex runs every command in a
    login shell, which resets PATH, and that dir's profiles restore the real HOME and the mocks.
    ``CODEX_HOME`` stays under the agent HOME. A key is a credential-named overlay entry: it
    travels in the credentials message, reaches only the app-server's environment, and is what
    the adapter logs in with (``login_credential``).

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: the build recorded no agent HOME to put ``CODEX_HOME`` under.
    """
    config = spec.config_as(CodexAgentConfig)
    settings = CodexSettings.of(spec.harness_settings)
    env = {CODEX_HOME_VAR: codex_home(spec)}
    if spec.login_shell_home is not None:
        env |= {HOME_VAR: spec.login_shell_home, ZDOTDIR_VAR: spec.login_shell_home}
    key = {CODEX_KEY_VAR: settings.codex_api_key} if settings.codex_api_key else {}
    request: dict[str, Any] = {
        "binary_argv": [binary_path(spec), *APP_SERVER_ARGV, *provider_overrides(custom_provider(settings))],
        "thread_options": thread_options(spec, settings),
        "session": spec.session,
        "workspace_cwd": spec.workspace_cwd,
        "codex_home": codex_home(spec),
        "skill_roots": list(spec.skill_roots),
        "skills_target": f"{spec.workspace_cwd}/{AGENTS_SKILLS_SUBDIR}",
        "login_credential": CODEX_KEY_VAR,
        "effort": config.effort,
    }
    return AdapterLaunch(request=request, env=env | key, methods={THREAD_OPENED_METHOD: THREAD_OPENED_NOTIFICATION})


def binary_path(spec: LaunchSpec) -> str:
    """The `codex` to spawn: the image's own under an isolated driver, the SDK's own locally.

    The `codex` a developer happens to have on PATH is not the one the pinned SDK speaks to — it
    is routinely an older release — so a local run names the `openai-codex-cli-bin` package's own
    file by path, ``codex.exe`` on Windows, and never resolves the name. Inside an isolated
    environment that host path does not exist, the image pins the version, and PATH is the
    environment's own, so the plain name is both right and the only thing that can work.
    """
    if spec.isolation != "none":
        return EXECUTABLE
    directory = cli_bin_dir()
    suffix = ".exe" if os.name == "nt" else ""
    return EXECUTABLE if directory is None else f"{directory}/{EXECUTABLE}{suffix}"


def cli_bin_dir() -> str | None:
    """Where the SDK's own `codex` lives on this host, or ``None`` when the package is absent.

    `probe` puts it LAST on the path prepend, so the binary a local run's version comes from is
    the one its launch will spawn, while anything the run prepended on purpose — a mock, a
    conformance fake — still wins.
    """
    found = importlib.util.find_spec(CLI_BIN_MODULE)
    locations = list(found.submodule_search_locations) if found is not None and found.submodule_search_locations else []
    return str(Path(locations[0]) / CLI_BIN_DIR) if locations else None


def codex_home(spec: LaunchSpec) -> str:
    """Where the app-server keeps its state, and under it the rollouts a sub-agent writes.

    Raises:
        ValueError: the build recorded no agent HOME.
    """
    return spec.under_home(CODEX_HOME_SUBDIR)


def sessions_root(spec: LaunchSpec) -> str:
    """Where a thread's rollout file lands inside the environment.

    Raises:
        ValueError: the build recorded no agent HOME.
    """
    return f"{codex_home(spec)}/{SESSIONS_SUBDIR}"


def thread_options(spec: LaunchSpec, settings: CodexSettings) -> dict[str, Any]:
    """What `thread_start` opens the conversation with.

    The model is pinned or two runs silently differ. The system prompt goes to
    ``developer_instructions``, which is ON TOP of Codex's own base prompt, matching the
    append-only contract; ``base_instructions`` — a full replacement — is deliberately not
    offered. Every permission mode runs ``full_access`` with ``deny_all``: the contract says
    `permission_mode` is unsupported, and the docker driver is the only write boundary.
    """
    config = spec.config_as(CodexAgentConfig)
    options: dict[str, Any] = {"sandbox": SANDBOX_MODE, "approval_mode": APPROVAL_MODE}
    model = effective_model(config, settings)
    if model:
        options["model"] = model
    if config.system_prompt is not None:
        options["developer_instructions"] = config.system_prompt
    provider = custom_provider(settings)
    if provider is not None:
        options["model_provider"] = CUSTOM_PROVIDER_ID
        options["config"] = {"model_providers": {CUSTOM_PROVIDER_ID: provider}}
    return options


def custom_provider(settings: CodexSettings) -> dict[str, Any] | None:
    """The model provider a custom `codex_base_url` registers, or ``None`` for the default one.

    The binary honours no base-URL variable: a provider has to be defined and selected, on the
    app-server's argv and in the thread config, with ``env_key`` naming the variable the binary
    reads its key from. The wire
    API is fixed — the pinned binary rejects ``chat`` as unsupported. ``stream_max_retries`` is
    `STREAM_MAX_RETRIES`, so a rate limit inside the stream does not end the turn after the
    binary's default 5 reconnects (ADR 0018#codex-stream-retries-ride-out).
    """
    if not settings.codex_base_url:
        return None
    provider: dict[str, Any] = {
        "name": "Custom",
        "base_url": settings.codex_base_url,
        "env_key": CODEX_KEY_VAR,
        "wire_api": WIRE_API,
        "stream_max_retries": STREAM_MAX_RETRIES,
    }
    if settings.codex_api_version:
        provider["query_params"] = {"api-version": settings.codex_api_version}
    return provider


def provider_overrides(provider: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The ``-c`` overrides that select ``provider`` on the app-server itself; none for the default one.

    The thread names the provider too, but openai-codex 0.167 refuses every ``turn/start`` when
    only the thread does. Each leaf is one dotted key. A string leaf is a TOML basic string
    (`toml_string`): codex rewrites a value that is not one without an error. An integer leaf is a
    TOML integer, which the binary needs: it refuses a string for an integer field at start.
    """
    if provider is None:
        return ()
    pairs = [("model_provider", CUSTOM_PROVIDER_ID), *_dotted(f"model_providers.{CUSTOM_PROVIDER_ID}", provider)]
    return tuple(
        arg
        for key, value in pairs
        for arg in ("-c", f"{key}={value}" if type(value) is int else f"{key}={toml_string(value)}")
    )


def _dotted(prefix: str, table: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    for key, value in table.items():
        if isinstance(value, Mapping):
            yield from _dotted(f"{prefix}.{key}", value)
        else:
            yield f"{prefix}.{key}", value


def effective_model(config: BaseAgentConfig, settings: CodexSettings) -> str | None:
    """The model this run pins: the task's own, else the `CODEX_MODEL` fallback."""
    return config.model or settings.codex_model
