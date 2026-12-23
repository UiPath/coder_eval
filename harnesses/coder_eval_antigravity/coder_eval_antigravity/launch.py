"""One Antigravity turn as the adapter's data: the binary, the conversation, and the agent's config.

Nothing here starts a process and nothing imports the SDK: `build_launch` is the `AdapterLaunch`
that `coder_eval_antigravity/adapter.py` reads, `conversation_of` says which conversation one
attempt opens, and `config_data` is the `LocalAgentConfig` as JSON values. The key comes from the
run's `AntigravitySettings` and travels as a value only the adapter uses: the SDK sends it in its
own handshake, so it reaches no environment and no argv (R06).
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from coder_eval.spi import AdapterLaunch, BaseAgentConfig, LaunchSpec
from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_antigravity.contract import (
    ALWAYS_ALLOWED_TOOLS,
    APP_DATA_SUBDIR,
    BINARY_IN_IMAGE,
    CONVERSATION_PREFIX,
    DEFAULT_MODEL,
    IDLE_NOTIFICATION,
    NONINTERACTIVE_ENV,
    SESSION_NOTIFICATION,
    SESSIONS_SUBDIR,
    STEP_NOTIFICATION,
    SUBAGENT_CALLS,
    TOOL_NAMES,
    USAGE_NOTIFICATION,
)
from coder_eval_antigravity.settings import AntigravitySettings


SDK_MODULE = "google.antigravity"
"""The package whose ``bin/localharness`` a local run spawns."""

PACKAGED_BINARY = ("bin", "localharness.exe" if os.name == "nt" else "localharness")
"""Where that package keeps the binary: ``localharness.exe`` on Windows."""

KEY_VAR = "GEMINI_API_KEY"
"""The credential the adapter puts in the SDK's config, and in no environment."""

METHODS = {
    "session": SESSION_NOTIFICATION,
    "usage": USAGE_NOTIFICATION,
    "step": STEP_NOTIFICATION,
    "idle": IDLE_NOTIFICATION,
}
"""The `AdapterLaunch.methods` the adapter notifies its lines under, by the keys it reads."""

type PolicyStep = tuple[str, str]
"""One tool-call policy as data: ``allow_all``, ``deny_all``, ``allow`` or ``deny``, and the tool."""

WILDCARD = "*"
"""The tool a wildcard policy names."""


@dataclass(frozen=True, slots=True)
class Conversation:
    """Which conversation one attempt opens, and where the harness keeps it.

    ``resume`` is set exactly when the runner carried a session in from an earlier turn: the
    harness refuses to resume a conversation it never saved, and one it opened with no mode at
    all it never saves.
    """

    conversation_id: str
    save_dir: str
    resume: bool


def build_launch(spec: LaunchSpec) -> AdapterLaunch:
    """The binary the adapter's SDK spawns, its overlay, the key, and the config of this attempt's conversation.

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: the build recorded no agent HOME, so no conversation could be kept.
    """
    spec.config_as(AntigravityAgentConfig)
    settings = AntigravitySettings.of(spec.harness_settings)
    request: dict[str, Any] = {
        "binary": binary_path(spec),
        "key_credential": KEY_VAR,
        "config": config_data(spec, conversation_of(spec)),
    }
    key = {KEY_VAR: settings.gemini_api_key} if settings.gemini_api_key else {}
    return AdapterLaunch(request=request, env=dict(NONINTERACTIVE_ENV), credentials=key, methods=METHODS)


def binary_path(spec: LaunchSpec) -> str:
    """The `localharness` to spawn: the image's own under an isolated driver, the SDK's own locally.

    Resolved from the installed package, never from the host's ``ANTIGRAVITY_HARNESS_PATH``: a
    launch never reads the host environment (R06). The adapter names it to the SDK in that
    variable of the env it hands the SDK.
    """
    return BINARY_IN_IMAGE if spec.isolation != "none" else packaged_binary()


def packaged_binary() -> str:
    """The binary the installed `google-antigravity` wheel ships, as a host path, found without importing it."""
    found = importlib.util.find_spec(SDK_MODULE)
    locations = list(found.submodule_search_locations or []) if found is not None else []
    if not locations:
        raise ValueError(f"{SDK_MODULE} is not installed, so it ships no binary")
    return str(Path(locations[0]).joinpath(*PACKAGED_BINARY))


def conversation_of(spec: LaunchSpec) -> Conversation:
    """The conversation this attempt opens: the runner's session resumed, or a new one minted.

    Raises:
        ValueError: the build recorded no agent HOME to keep the conversation under.
    """
    minted = spec.session or f"{CONVERSATION_PREFIX}{uuid.uuid4().hex}"
    return Conversation(
        conversation_id=minted, save_dir=spec.under_home(SESSIONS_SUBDIR), resume=spec.session is not None
    )


def config_data(spec: LaunchSpec, conversation: Conversation) -> dict[str, Any]:
    """What the SDK connects with, as JSON values: model, workspaces, policies, prompt, skills and session.

    The key is not here: it travels as a credential. ``vertex`` is the adapter's to pin off. The
    subagents stay the SDK's default (on); `policy_plan` denies their calls under a restriction.

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: the build recorded no agent HOME.
    """
    config = spec.config_as(AntigravityAgentConfig)
    settings = AntigravitySettings.of(spec.harness_settings)
    return {
        "model": effective_model(config, settings),
        "workspaces": workspaces(spec),
        "policies": [list(found) for found in policy_plan(config)],
        "system_instructions": config.system_prompt or None,
        "skills_paths": skills_paths(spec),
        "conversation_id": conversation.conversation_id,
        "resume": conversation.resume,
        "save_dir": conversation.save_dir,
        "app_data_dir": spec.under_home(APP_DATA_SUBDIR),
        "thinking_level": config.thinking_level,
    }


def workspaces(spec: LaunchSpec) -> list[str]:
    """The roots the binary admits file access in: the workspace, and the skills.

    ``skills_paths`` only drives discovery; a skill outside every workspace is found and then
    unreadable. The skill folders are the staged copy under docker and the authored
    source under tempdir, so each folder itself is enough. The binary limits file access to
    these roots, except that the pinned SDK switches that containment off for a run with no
    allowlist (``allow_all``), which can then read outside them (arch#antigravity).
    """
    return [spec.workspace_cwd, *skills_paths(spec)]


def skills_paths(spec: LaunchSpec) -> list[str]:
    """The skill folders the build offers, in order, or nothing when it offers no plugin."""
    return list(spec.skill_roots)


def policy_plan(config: AntigravityAgentConfig) -> list[PolicyStep]:
    """The tool-call policies the uniform tool fields and the permission mode ask for, in order.

    No allowlist approves every call: the harness runs autonomously, and the SDK's own default
    would deny ``run_command``. A specific deny outranks a specific allow, and a specific allow
    outranks ``deny_all``, in the binary (measured, docs/agents/ANTIGRAVITY.md), so a denied tool, or one
    ``plan`` denies, stays denied whatever an allowlist admits. `ALWAYS_ALLOWED_TOOLS` are never
    denied. A restriction ends with a deny of each of `SUBAGENT_CALLS`, which a denied ``Agent`` maps
    to as well.
    """
    if config.allowed_tools:
        allowed = TOOL_NAMES.native(config.allowed_tools) | ALWAYS_ALLOWED_TOOLS
        chosen = [("deny_all", WILDCARD), *(("allow", native) for native in sorted(allowed))]
    else:
        chosen = [("allow_all", WILDCARD)]
    denied = TOOL_NAMES.native(config.denied_tools) - ALWAYS_ALLOWED_TOOLS - SUBAGENT_CALLS
    subagent = [("deny", native) for native in sorted(SUBAGENT_CALLS)] if restricts_tools(config) else []
    return chosen + [("deny", native) for native in sorted(denied)] + subagent


def restricts_tools(config: AntigravityAgentConfig) -> bool:
    """Whether an allowlist, a deny list or ``plan`` restricts the tools, so no subagent may run.

    The SDK's policies hold on the root agent only, so a subagent's own calls escape them
    (ADR 0018#antigravity-restriction-denies-subagent).
    """
    return bool(config.allowed_tools or config.denied_tools)


def effective_model(config: BaseAgentConfig, settings: AntigravitySettings) -> str:
    """The model this run pins: the task's own, else ``ANTIGRAVITY_MODEL``, else the default."""
    return config.model or settings.antigravity_model or DEFAULT_MODEL
