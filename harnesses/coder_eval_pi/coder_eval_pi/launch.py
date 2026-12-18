"""The argv one Pi turn runs as, and the tool flags the uniform fields become.

``-p`` exits after the run; ``--no-context-files`` and ``--no-approve`` isolate the workspace
from a host ``AGENTS.md`` and from an approval prompt that would hang an unattended run.
``--session-dir`` plus a stable ``--session-id`` are what give one replicate continuity across
turns — never ``--no-session``, which would defeat it. Pi uploads no config file: it creates the
session directory itself.
"""

from __future__ import annotations

from uuid import uuid4

from coder_eval.spi import CliLaunch, LaunchSpec
from coder_eval_pi.config import PiAgentConfig
from coder_eval_pi.contract import DEFAULT_TOOLS, EXECUTABLE, SESSION_SUBDIR, TOOL_NAMES


SESSION_PREFIX = "coder-eval-"
"""What a minted session id opens with, so a stray directory is recognisable as ours."""


def mint_session_id() -> str:
    """One replicate's session id. Minted once per harness instance and reused every turn."""
    return f"{SESSION_PREFIX}{uuid4().hex[:12]}"


def build_launch(spec: LaunchSpec, *, session_id: str) -> CliLaunch:
    """One turn's process. ``session_id`` is the harness's own, so successive turns share it.

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: the build recorded no agent HOME to put the session directory under.
    """
    config = spec.config_as(PiAgentConfig)
    return CliLaunch(argv=argv(spec, config, session_id=session_id))


def argv(spec: LaunchSpec, config: PiAgentConfig, *, session_id: str) -> tuple[str, ...]:
    """``pi -p --mode json … -- <prompt>``, the prompt its own element after ``--``.

    Raises:
        ValueError: the build recorded no agent HOME.
    """
    built = [
        EXECUTABLE,
        "-p",
        "--mode",
        "json",
        "--no-context-files",
        "--no-approve",
        "--session-dir",
        spec.under_home(SESSION_SUBDIR),
        "--session-id",
        session_id,
    ]
    if config.model:
        built += ["--model", config.model]
    built += ["--thinking", config.thinking_level]
    for root in spec.skill_roots:
        built += ["--skill", root]
    built += tool_flags(config)
    if config.system_prompt:
        built += ["--append-system-prompt", config.system_prompt]
    built += ["--", spec.prompt]
    return tuple(built)


def tool_flags(config: PiAgentConfig) -> list[str]:
    """``--tools`` / ``--no-tools`` / ``--exclude-tools`` from the uniform tool fields.

    A deny always wins: denied names are subtracted from the allowlist, and ``permission_mode:
    plan`` denies the Write, Edit and Bash equivalents. An allowlist whose canonical names Pi has
    no tool for leaves it with none at all rather than with everything.
    """
    allowed, denied = _tool_sets(config)
    if allowed is not None:
        return ["--tools", ",".join(sorted(allowed))] if allowed else ["--no-tools"]
    return ["--exclude-tools", ",".join(sorted(denied))] if denied else []


def active_tools(config: PiAgentConfig) -> frozenset[str]:
    """The native tools Pi runs with under `tool_flags`: the allowlist, else Pi's default set, less every deny."""
    allowed, denied = _tool_sets(config)
    return allowed if allowed is not None else DEFAULT_TOOLS - denied


def _tool_sets(config: PiAgentConfig) -> tuple[frozenset[str] | None, frozenset[str]]:
    """``(allowlist less the denied names, or None when no allowlist is set; the denied names)``, native."""
    denied = TOOL_NAMES.native(config.denied_tools)
    if not config.allowed_tools:
        return None, denied
    return TOOL_NAMES.native(config.allowed_tools) - denied, denied
