"""``run_command``: run one command against the graded workspace and score what it produced.

Either a binary check on the exit code (with optional stdout matching) or a continuous score
read off the first line of stdout. A timeout is a result, never an exception: the command result
comes back with no exit code and the reason set. A command that could not start escalates, and so
does the criterion's ``ungraded_exit_code`` (ADR 0013#grader-says-it-could-not-grade).
"""

from __future__ import annotations

import logging
import math
import re

from coder_eval.grading.checkers import Evidence, result, scored_zero
from coder_eval.kernel.errors import JudgeInfrastructureError, cut_head, cut_tail
from coder_eval.schema.inputs.criteria import RunCommandCriterion
from coder_eval.schema.records.execution import CommandResult
from coder_eval.schema.records.grade import CommandDetail, CriterionResult


logger = logging.getLogger(__name__)


OUTPUT_BUDGET_CHARS = 4000
"""Per-stream budget in a criterion's details: enough to diagnose, bounded against a runaway."""


def format_stream(label: str, text: str) -> str:
    """One stream, with an explicit truncation marker and an explicit empty marker."""
    if not text:
        return f"{label}: (empty)"
    if len(text) > OUTPUT_BUDGET_CHARS:
        kept = cut_head(text, OUTPUT_BUDGET_CHARS)
        text = kept + f"\n… ({len(text) - len(kept)} more chars truncated)"
    return f"{label}:\n{text}"


def build_exec_details(command: str, exit_code: int | None, expected_exit: int, stdout: str, stderr: str) -> str:
    """The stable details block: the command, both exit codes, and both streams."""
    return (
        f"Command: {command}\n"
        + f"Exit code: {exit_code} (expected: {expected_exit})\n"
        + f"{format_stream('Stdout', stdout)}\n"
        + f"{format_stream('Stderr', stderr)}"
    )


def tail(text: str, budget: int = OUTPUT_BUDGET_CHARS) -> str | None:
    """The stream's tail within ``budget`` characters, or ``None`` when nothing was written."""
    if not text:
        return None
    return cut_tail(text, budget)


class RunCommand:
    """``run_command``: the exit code, or a float the command printed."""

    async def check(self, criterion: RunCommandCriterion, ev: Evidence) -> CriterionResult:
        """Run the command once and score it.

        Raises:
            JudgeInfrastructureError: the command exited with the criterion's ``ungraded_exit_code``.
            EnvError: the command could not start.
        """
        logger.debug("running %r for criterion %r", criterion.command, criterion.description)
        outcome = await ev.workspace.run(criterion.command, timeout_seconds=criterion.timeout, env=ev.criterion_env)
        logger.debug(
            "%r exited %s; stdout: %s; stderr: %s",
            criterion.command,
            outcome.exit_code,
            tail(outcome.stdout) or "(empty)",
            tail(outcome.stderr) or "(empty)",
        )
        if criterion.ungraded_exit_code is not None and outcome.exit_code == criterion.ungraded_exit_code:
            raise JudgeInfrastructureError(
                f"run_command {criterion.command!r} exited {outcome.exit_code} (ungraded_exit_code), so it could not "
                + f"grade; stderr: {tail(outcome.stderr) or '(empty)'}"
            )
        if criterion.score_from_stdout:
            return _score_from_stdout(criterion, outcome)
        return _binary_check(criterion, outcome)


def command_detail(outcome: CommandResult, *, budget: int = OUTPUT_BUDGET_CHARS) -> CommandDetail:
    """A command's exit code and the tail of each stream, each within ``budget`` characters."""
    return CommandDetail(
        exit_code=outcome.exit_code, stdout_tail=tail(outcome.stdout, budget), stderr_tail=tail(outcome.stderr, budget)
    )


def _binary_check(criterion: RunCommandCriterion, outcome: CommandResult) -> CriterionResult:
    """Pass on the expected exit code, and on ``expected_stdout`` when one is declared."""
    details = build_exec_details(
        criterion.command, outcome.exit_code, criterion.expected_exit_code, outcome.stdout, outcome.stderr
    )
    exit_ok = outcome.exit_code == criterion.expected_exit_code

    stdout_ok = True
    if criterion.expected_stdout is not None:
        stdout_ok = match_stdout(outcome.stdout, criterion.expected_stdout, criterion.stdout_match)
        details += f"\nStdout match ({criterion.stdout_match}): {'pass' if stdout_ok else 'FAIL'}"
        if not stdout_ok:
            details += f"\nExpected: {cut_head(criterion.expected_stdout, 200)}"

    return result(
        criterion,
        score=1.0 if (exit_ok and stdout_ok) else 0.0,
        details=details,
        error=outcome.error,
        detail=command_detail(outcome),
    )


def _score_from_stdout(criterion: RunCommandCriterion, outcome: CommandResult) -> CriterionResult:
    """Read a 0-1 float off the first line of stdout; anything unreadable scores zero and says so."""
    details = build_exec_details(
        criterion.command, outcome.exit_code, criterion.expected_exit_code, outcome.stdout, outcome.stderr
    )
    raw_score, failure = _first_line_score(criterion, outcome)
    if failure is not None:
        return scored_zero(
            criterion,
            details=details,
            error=failure,
            detail=command_detail(outcome),
        )

    assert raw_score is not None  # noqa: S101 — exactly one of the pair is set
    score = max(0.0, min(1.0, raw_score))
    header = f"Score: {score:.3f}"
    if score != raw_score:
        header += f" (clamped from {raw_score:.3f})"
    return result(
        criterion,
        score=score,
        details=f"{header}\n{details}",
        detail=command_detail(outcome),
    )


def _first_line_score(criterion: RunCommandCriterion, outcome: CommandResult) -> tuple[float | None, str | None]:
    """The float the command printed, or why its first stdout line is not one."""
    if outcome.exit_code != criterion.expected_exit_code:
        if outcome.error is not None:
            return None, outcome.error
        return None, f"Command exited with code {outcome.exit_code} (expected {criterion.expected_exit_code})"
    lines = outcome.stdout.splitlines()
    if not lines or not lines[0].strip():
        return None, "No output from command (empty stdout)"
    first_line = lines[0].strip()
    try:
        raw_score = float(first_line)
    except ValueError:
        return None, f"Could not parse score from first line: {first_line!r}"
    if not math.isfinite(raw_score):
        return None, f"Invalid score value from stdout: {first_line!r}"
    return raw_score, None


def match_stdout(actual: str, expected: str, mode: str) -> bool:
    """Compare stdout to what the task expected.

    Only ``exact`` and ``contains`` strip both sides; ``regex`` reaches ``re.search`` verbatim so
    authored whitespace survives. Load already refused a ``regex`` that does not compile.
    """
    if mode == "exact":
        return actual.strip() == expected.strip()
    if mode == "contains":
        return expected.strip() in actual.strip()
    if mode == "regex":
        return re.search(expected, actual) is not None
    raise ValueError(f"Unknown stdout_match mode: {mode!r}")
