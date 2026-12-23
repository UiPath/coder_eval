"""`pre_run` and `post_run`: `CommandsStep` and the authored commands it runs.

A command sees the workspace and the build overlay, and no task directory, mock directory or recorder shim.

Rationale: docs/adr/0011-material-home-and-the-workspace.md#task-directory-never-staged
Rationale: docs/adr/0011-material-home-and-the-workspace.md#commands-run-on-environment-path
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, overload

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.protocol import BuildError, Environment, why_failed
from coder_eval.kernel.errors import cut_head, truncate_log
from coder_eval.schema.inputs.task import PostRunCommand, PreRunCommand
from coder_eval.schema.records.common import UNMEASURED_TEXT, FailureBoundary
from coder_eval.schema.records.execution import CommandResult


logger = logging.getLogger(__name__)

COMMAND_OUTPUT_MAX_CHARS = 100_000
"""How much of one command's stdout and stderr is kept, per stream.

The whole output would otherwise reach the record and, through it, a judge prompt. 0.12.7
truncated at the same 100 KB.
"""


async def _run_commands(
    env: Environment,
    commands: Sequence[PreRunCommand | PostRunCommand],
    *,
    cwd: str,
    overlay: Mapping[str, str],
) -> list[CommandResult]:
    """Run authored commands in order.

    A `PreRunCommand` with `fail_on_error` that times out, exits non-zero or could not start
    stops the sequence: the result is appended first, so the caller sees what ran. A
    `PostRunCommand` never stops anything — it runs after the agent's outcome is fixed and after
    the grade, when one runs, and cannot change the outcome.

    Raises:
        BuildError: a `fail_on_error` command failed, or a command raised. Carries every result so far.
    """
    results: list[CommandResult] = []
    for command in commands:
        try:
            result = await env.exec(
                command.command,
                cwd=cwd,
                env=overlay,
                timeout_seconds=command.timeout,
            )
        except Exception as exc:
            raise BuildError(
                f"a command did not run ({exc}): {command.command!r}", results, boundary=FailureBoundary.FRAMEWORK
            ) from exc
        results.append(_truncated(result))
        if _aborts(command, results[-1]):
            raise BuildError(
                f"pre_run command failed ({why_failed(results[-1])}): {command.command!r}",
                results,
                boundary=FailureBoundary.TASK,
            )
    return results


def _truncated(result: CommandResult) -> CommandResult:
    if len(result.stdout) <= COMMAND_OUTPUT_MAX_CHARS and len(result.stderr) <= COMMAND_OUTPUT_MAX_CHARS:
        return result
    return result.model_copy(
        update={
            "stdout": cut_head(result.stdout, COMMAND_OUTPUT_MAX_CHARS),
            "stderr": cut_head(result.stderr, COMMAND_OUTPUT_MAX_CHARS),
        }
    )


def _aborts(command: PreRunCommand | PostRunCommand, result: CommandResult) -> bool:
    """Whether this result stops the sequence. Only a `pre_run` command can."""
    if not isinstance(command, PreRunCommand) or not command.fail_on_error:
        return False
    return result.error is not None or result.exit_code != 0


type CommandsPhase = Literal["pre_run", "post_run"]
"""Which of the task's command lists a `CommandsStep` runs."""


@dataclass(frozen=True, init=False)
class CommandsStep:
    """Run the task's ``pre_run`` or ``post_run`` commands over the build overlay.

    The results land on the build's list for ``phase``, and are logged, even when the step raises.
    The phase takes only its own command type, so a ``post_run`` step never holds a command that
    can abort the replicate.
    """

    phase: CommandsPhase
    commands: Sequence[PreRunCommand] | Sequence[PostRunCommand]

    @overload
    def __init__(self, phase: Literal["pre_run"], commands: Sequence[PreRunCommand]) -> None: ...
    @overload
    def __init__(self, phase: Literal["post_run"], commands: Sequence[PostRunCommand]) -> None: ...
    def __init__(self, phase: CommandsPhase, commands: Sequence[PreRunCommand] | Sequence[PostRunCommand]) -> None:
        object.__setattr__(self, "phase", phase)
        object.__setattr__(self, "commands", commands)

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        target = build.pre_run if self.phase == "pre_run" else build.post_run
        results: Sequence[CommandResult] = ()
        try:
            results = await _run_commands(
                env,
                self.commands,
                cwd=str(build.root),
                overlay=build.env_overlay,
            )
        except BuildError as exc:
            results = exc.results
            raise
        finally:
            target.extend(results)
            _log_results(self.phase, results)


def _log_results(label: str, results: Sequence[CommandResult]) -> None:
    for result in results:
        exit_code = result.exit_code if result.exit_code is not None else "never"
        took = f"{result.duration_ms:.0f} ms" if result.duration_ms is not None else f"{UNMEASURED_TEXT} time"
        failed = result.exit_code != 0 or result.error is not None
        because = f": {result.error}" if result.error is not None else ""
        level = logging.WARNING if failed else logging.INFO
        logger.log(level, "%s command %r exited %s in %s%s", label, result.command, exit_code, took, because)
        for stream, text in (("stdout", result.stdout), ("stderr", result.stderr)):
            if text:
                logger.debug("%s command %r %s:\n%s", label, result.command, stream, truncate_log(text))
