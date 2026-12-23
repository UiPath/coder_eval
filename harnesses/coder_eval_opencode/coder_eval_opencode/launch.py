"""The argv one OpenCode turn runs as, the config layer it is injected with, and the prompt file.

Everything configurable travels one of two ways: a flag on the argv, or the `OPENCODE_CONFIG_CONTENT`
JSON the launch puts on its overlay. The system prompt is the one thing that needs a file, and that
file is uploaded into the environment through `config_files` rather than written on the host.
"""

from __future__ import annotations

import json
from typing import Any

from coder_eval.spi import CliLaunch, LaunchSpec
from coder_eval_opencode.config import OpenCodeAgentConfig
from coder_eval_opencode.contract import (
    CONFIG_CONTENT_VAR,
    EXECUTABLE,
    NON_TOOL_PERMISSIONS,
    PERMISSION_KEYS,
    PROMPT_SUBPATH,
)


def build_launch(spec: LaunchSpec) -> CliLaunch:
    """One turn's process: the argv, the injected config layer, and the prompt file it names.

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: a system prompt was asked for and the build recorded no agent HOME.
    """
    config = spec.config_as(OpenCodeAgentConfig)
    prompt_file = prompt_path(spec, config)
    injected = injected_config(spec, config, prompt_file)
    return CliLaunch(
        argv=argv(spec, config),
        env={CONFIG_CONTENT_VAR: json.dumps(injected)} if injected else {},
        config_files=() if prompt_file is None else ((prompt_file, (config.system_prompt or "").encode()),),
    )


def argv(spec: LaunchSpec, config: OpenCodeAgentConfig) -> tuple[str, ...]:
    """``opencode run --format json … -- <prompt>``, the prompt its own element after ``--``."""
    built = [EXECUTABLE, "run", "--format", "json"]
    if config.model:
        built += ["-m", config.model]
    built += ["--dir", spec.workspace_cwd]
    if config.variant:
        built += ["--variant", config.variant]
    if config.pure:
        built.append("--pure")
    built.append("--auto")
    if spec.session:
        built += ["--session", spec.session]
    built += ["--", spec.prompt]
    return tuple(built)


def prompt_path(spec: LaunchSpec, config: OpenCodeAgentConfig) -> str | None:
    """Where the system prompt lands inside the environment, or ``None`` when there is none.

    Raises:
        ValueError: there is a prompt and the build recorded no agent HOME to put it under.
    """
    if not config.system_prompt:
        return None
    return spec.under_home(PROMPT_SUBPATH)


def injected_config(spec: LaunchSpec, config: OpenCodeAgentConfig, prompt_file: str | None) -> dict[str, Any]:
    """The final config layer: the staged skills view, the instructions file and the tool rules.

    Empty when the run asks for none of the three, which leaves the variable off the overlay.
    """
    injected: dict[str, Any] = {}
    if spec.skill_roots:
        injected["skills"] = {"paths": list(spec.skill_roots)}
    if prompt_file is not None:
        injected["instructions"] = [prompt_file]
    permission = permission_config(config)
    if permission:
        injected["permission"] = permission
    return injected


def permission_config(config: OpenCodeAgentConfig) -> dict[str, str]:
    """The ``permission`` rules the uniform tool fields become; empty when none is set.

    An allowlist denies ``*``, re-allows what ``*`` matches that is not a tool, and allows the
    mapped keys. Denials are written last, so a disallowed or plan-denied key always wins — the
    CLI applies the last matching rule.
    """
    permission: dict[str, str] = {}
    if config.allowed_tools:
        permission["*"] = "deny"
        permission.update(dict.fromkeys(NON_TOOL_PERMISSIONS, "allow"))
        for name in config.allowed_tools:
            permission.update(dict.fromkeys(PERMISSION_KEYS[name], "allow"))
    for name in config.denied_tools:
        permission.update(dict.fromkeys(PERMISSION_KEYS[name], "deny"))
    return permission
