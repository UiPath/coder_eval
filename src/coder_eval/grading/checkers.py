"""The checker protocol, the evidence it is handed, and the one runner over a criteria list.

A checker is one callable object per YAML ``type``. It reads the `Evidence` of one run — the
workspace the agent left, the trajectory it produced, and the rest — and returns one
:class:`~coder_eval.schema.records.grade.CriterionResult`. :func:`check_all` runs them in
declaration order, one at a time, turns a `MissingEvidenceError` into an unrunnable result and
any other exception into an ``error`` result — except the three kinds that must escalate, which
are not verdicts about the agent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

from coder_eval.env.protocol import EnvError
from coder_eval.kernel.errors import JudgeInfrastructureError, cut_head
from coder_eval.kernel.ports import Workspace
from coder_eval.kernel.timing import WallClock, elapsed_ms
from coder_eval.schema.inputs.criteria import BaseSuccessCriterion
from coder_eval.schema.inputs.criteria.judges import JudgeCriterion
from coder_eval.schema.inputs.routing import ApiRoute
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import UNMEASURED_TEXT, Cost, Measured, Score, Unmeasured, Usage
from coder_eval.schema.records.grade import (
    CriterionDetail,
    CriterionResult,
    CriterionStatus,
    JudgeDetail,
    JudgeTranscript,
)


if TYPE_CHECKING:
    from coder_eval.env.protocol import Environment
    from coder_eval.schema.settings import HarnessSettings, Settings


logger = logging.getLogger(__name__)


class CheckerMisuseError(RuntimeError):
    """The framework or the task asked for something no checker can answer.

    Never a verdict about the agent: a criterion naming a reference file outside the reference
    directory, a judge handed no services, a type with no registered checker. It escalates out of
    :func:`check_all` rather than being recorded as a score of zero.
    """


ESCALATING: tuple[type[Exception], ...] = (JudgeInfrastructureError, CheckerMisuseError, EnvError)
"""The three exception kinds :func:`check_one` re-raises instead of recording."""


TranscriptSink = Callable[[int, JudgeTranscript], str]
"""Write one judge transcript beside the grade and answer with the sibling name the result
carries. Bound over the store, because `grading` spells no filename (R02)."""


@dataclass(frozen=True)
class JudgeServices:
    """What a judge needs beside the workspace. A plugin's checker reads its ``env`` as `Evidence.host_env`.

    The pipeline builds it from the grade environment, the plan and the run store; a test builds
    it by hand. ``settings`` is required: `Settings()` reads the process environment, and a grade
    must not depend on who ran it (R06). With no ``transcript_sink`` no transcript is built.
    ``judge_image`` is the image a judge container runs: the executed environment's digest, never
    that of ``env``, which under `fresh` is a commit of the agent's container. A ``dockerfile_path`` is
    never built again.
    """

    settings: Settings
    route: ApiRoute | None = None
    host_home: Path | None = None
    env: Environment | None = None
    judge_image: str | None = None
    transcript_sink: TranscriptSink | None = None
    harness_settings: Mapping[str, HarnessSettings] = field(default=MappingProxyType({}))
    """Kind → that kind's own settings, as `Session.harness_settings`; the judge's turn gets its kind's entry."""


NO_TRAJECTORY = "No trajectory available"
"""What a trajectory criterion says when the run left none to read; the criterion fails."""

NO_RECORDER_LINES = "cli_called needs the run's stream: no recorder lines were available"
"""What `cli_called` says when the run has no stream to read the recorder's lines from."""

MISSING_EVIDENCE = frozenset({NO_TRAJECTORY, NO_RECORDER_LINES})
"""The reasons a criterion gives when the run left no evidence for it, read back by their text."""


class MissingEvidenceError(Exception):
    """A checker needs a piece of evidence the run did not leave. :func:`check_one` makes it unrunnable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Evidence:
    """Everything one run leaves for its criteria: the workspace, the trajectory and the rest.

    Every field but ``workspace`` has a default, so a checker's own test builds only the part it
    reads. ``criterion_index`` is set by :func:`check_all`; a checker reads it to name its own
    transcript. ``diagnostic`` is set when the agent phase ended in a terminal failure; the
    criterion runs only as a diagnostic.
    """

    workspace: Workspace
    trajectory: Trajectory | None = None
    criterion_env: Mapping[str, str] = field(default_factory=dict)
    reference_dir: Path | None = None
    recorder_lines: Sequence[str] | None = None
    criterion_index: int = 0
    judge: JudgeServices | None = None
    diagnostic: bool = False

    @property
    def host_env(self) -> Environment | None:
        """The environment the workspace is in, for a checker that grades a host copy; ``None`` when there is none.

        It has no path containment: the checker names only paths under ``workspace.root``.
        """
        return self.judge.env if self.judge is not None else None

    def require_trajectory(self) -> Trajectory:
        """The trajectory.

        Raises:
            MissingEvidenceError: the run left none (`NO_TRAJECTORY`).
        """
        if self.trajectory is None:
            raise MissingEvidenceError(NO_TRAJECTORY)
        return self.trajectory

    def require_recorder_lines(self) -> Sequence[str]:
        """The recorder's lines.

        Raises:
            MissingEvidenceError: the run left no stream to read them from (`NO_RECORDER_LINES`).
        """
        if self.recorder_lines is None:
            raise MissingEvidenceError(NO_RECORDER_LINES)
        return self.recorder_lines


class Checker[C: BaseSuccessCriterion](Protocol):
    """What every criterion type's checker answers, bound to the model it grades."""

    async def check(self, criterion: C, ev: Evidence) -> CriterionResult:
        """Grade one criterion.

        Raises:
            MissingEvidenceError: the run left no evidence this criterion can read.
            CheckerMisuseError: the task or the framework asked for something unanswerable.
            JudgeInfrastructureError: a judge transport could not be reached, or a grader command said that
                it could not grade.
        """
        ...


type AnyChecker = Checker[Any]
"""A checker of some criterion type, as a registry keyed by ``type`` name must hold it.

Python has no existential type, so the heterogeneous map is the one place the binding is lost;
the registry re-establishes it by pairing each checker with its model in a `CriterionEntry`.
"""


def result(
    criterion: BaseSuccessCriterion,
    *,
    score: float | None,
    passed: bool | None = None,
    status: CriterionStatus = "evaluated",
    details: str | None = None,
    error: str | None = None,
    detail: CriterionDetail | None = None,
    usage: Usage | None = None,
    cost: Cost | None = None,
) -> CriterionResult:
    """The one constructor of a criterion result.

    ``score`` is the measurement or ``None`` for the absence of one. ``passed`` defaults to
    whether a measured score cleared the criterion's own threshold, and stays ``None`` when
    nothing was measured. Weight, threshold and gating come off the criterion, so a checker
    cannot return a result that disagrees with what it graded. ``duration_ms`` is not a keyword
    here: :func:`check_one` stamps it, because only the caller sees the whole check. A judge that
    gives no ``detail``, a plugin's judge included, gets an empty `JudgeDetail`, so a report reads it as a judge.
    """
    if detail is None and isinstance(criterion, JudgeCriterion):
        detail = JudgeDetail()
    measured: Score = Unmeasured() if score is None else Measured(value=score)
    if passed is None and isinstance(measured, Measured):
        passed = measured.value >= criterion.pass_threshold
    return CriterionResult(
        type=criterion.type,
        description=criterion.description,
        weight=criterion.weight,
        pass_threshold=criterion.pass_threshold,
        gating=criterion.is_gating,
        score=measured,
        passed=passed,
        status=status,
        details=details,
        error=error,
        detail=detail,
        usage=usage,
        cost=cost,
    )


def error_result(criterion: BaseSuccessCriterion, exc: Exception) -> CriterionResult:
    """The result a captured checker exception becomes. :func:`check_one` stamps its duration.

    The cost of a check that makes paid calls is a floor, because it can raise after it paid.
    """
    exc_info = f"{type(exc).__name__}: {exc}"
    return result(
        criterion,
        score=0.0,
        passed=False,
        status="error",
        details=f"Error during check: {exc_info}",
        error=exc_info,
        cost=Cost(complete=False) if criterion.makes_paid_calls else None,
    )


def scored_zero(
    criterion: BaseSuccessCriterion,
    *,
    details: str | None = None,
    error: str | None = None,
    status: CriterionStatus = "evaluated",
    detail: CriterionDetail | None = None,
    usage: Usage | None = None,
    cost: Cost | None = None,
) -> CriterionResult:
    """A 0.0 the checker could not measure, which never passes, whatever the criterion's threshold.

    For a failure the checker measured as zero (no verdict, no score line, a log it cannot trust):
    ``passed`` is not left to ``0.0 >= pass_threshold``, which holds at a threshold of 0.
    """
    return result(
        criterion,
        score=0.0,
        passed=False,
        status=status,
        details=details,
        error=error,
        detail=detail,
        usage=usage,
        cost=cost,
    )


def unrunnable(
    criterion: BaseSuccessCriterion,
    reason: str,
    *,
    detail: CriterionDetail | None = None,
    usage: Usage | None = None,
    cost: Cost | None = None,
) -> CriterionResult:
    """A failed result whose score stays unmeasured (R04): missing evidence, or no judge score in range.

    ``reason`` names the missing evidence or the refused score, in ``details`` and in ``error``.
    A gating result of this kind fails every gate and counts as a failed row in a suite.
    """
    return result(
        criterion,
        score=None,
        passed=False,
        status="error",
        details=reason,
        error=reason,
        detail=detail,
        usage=usage,
        cost=cost,
    )


FAILURE_REASON_MAX = 200
"""How much of a failure a log line carries before it is cut."""

NO_DETAILS = "no details"
"""What a result that says nothing reads as in the log."""


def short_failure_reason(result_to_read: CriterionResult, max_len: int = FAILURE_REASON_MAX) -> str:
    """One capped line saying why a criterion did not pass.

    The error first, then the first ``stderr:`` line of the details, then the first non-empty
    details line. Multi-line text is joined with ``" | "`` before it is cut, so a log line stays
    one line.
    """

    def collapse(text: str) -> str:
        collapsed = " | ".join(line for line in (raw.strip() for raw in text.splitlines()) if line)
        return cut_head(collapsed, max_len - 1) + "…" if len(collapsed) > max_len else collapsed

    if result_to_read.error:
        return collapse(result_to_read.error) or NO_DETAILS
    for line in (result_to_read.details or "").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("stderr:") and stripped[len("stderr:") :].strip():
            return collapse(stripped[len("stderr:") :].strip())
    for line in (result_to_read.details or "").splitlines():
        if line.strip():
            return collapse(line.strip())
    return NO_DETAILS


def _log_outcome(criterion: BaseSuccessCriterion, outcome: CriterionResult, *, diagnostic: bool) -> None:
    """One INFO line for a measured score that did not pass; else one DEBUG line with the score.

    A result with no measured score (``not_evaluated`` or unrunnable) and a passing one get the
    DEBUG line only. A non-gating criterion says "below threshold (informational)": logging it as
    failed would contradict a verdict it cannot change. A ``diagnostic`` check says so in the same
    place.
    """
    value = outcome.score.value if isinstance(outcome.score, Measured) else None
    if value is None or outcome.passed is not False:
        logger.debug("criterion %r score: %s", criterion.type, UNMEASURED_TEXT if value is None else f"{value:.2f}")
        return
    if criterion.is_gating:
        verdict = "FAILED (diagnostic)" if diagnostic else "FAILED"
    else:
        verdict = f"below threshold (informational{', diagnostic' if diagnostic else ''})"
    logger.info(
        "Criterion '%s' %s (score=%.2f, threshold=%.2f): %s",
        criterion.type,
        verdict,
        value,
        criterion.pass_threshold,
        short_failure_reason(outcome),
    )


def _raise_if_cancelled(exc: Exception) -> None:
    """Raise the cancel of this task that ``exc`` replaced, when there is one."""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError from exc


async def check_one(
    criterion: BaseSuccessCriterion,
    ev: Evidence,
    *,
    checkers: Mapping[str, AnyChecker],
) -> CriterionResult:
    """Run one criterion's checker, timing it and capturing what it raised.

    A `MissingEvidenceError` becomes `unrunnable` with its reason, and never escalates. An evaluated check that
    makes paid calls and reports no spend at all gets an incomplete cost.

    Raises:
        CheckerMisuseError: no checker serves ``criterion.type`` (the load already refused it), the
            checker returned no result or an undeclared spend, or it raised one.
        JudgeInfrastructureError: the checker could not reach its transport, or its command said that
            it could not grade.
        EnvError: the environment did not answer a read, or a grade command could not start.
        asyncio.CancelledError: the task is cancelled, also when the checker raised another error in
            its place: that error is no verdict.
    """
    checker = checkers.get(criterion.type)
    if checker is None:
        raise CheckerMisuseError(
            f"no checker is registered for criterion type {criterion.type!r}; "
            + "the load refuses such a task, so reaching a check means the registry was bypassed."
        )
    clock = WallClock()
    started = clock.now()
    try:
        outcome = await checker.check(criterion, ev)
    except MissingEvidenceError as missing:
        _raise_if_cancelled(missing)
        outcome = unrunnable(criterion, missing.reason)
    except ESCALATING as exc:
        _raise_if_cancelled(exc)
        raise
    except Exception as exc:
        _raise_if_cancelled(exc)
        # Every other failure is this criterion's verdict, not the run's: it is recorded, not raised.
        logger.exception("criterion %r failed to check", criterion.type)
        outcome = error_result(criterion, exc)
    if not isinstance(outcome, CriterionResult):  # pyright: ignore[reportUnnecessaryIsInstance] — a plugin's checker
        raise CheckerMisuseError(f"the checker of {criterion.type!r} returned {outcome!r}, not a CriterionResult")
    spent = outcome.usage is not None or outcome.cost is not None
    if criterion.makes_paid_calls and outcome.status == "evaluated" and not spent:
        outcome = outcome.model_copy(update={"cost": Cost(complete=False)})
    if spent and not criterion.makes_paid_calls:
        raise CheckerMisuseError(
            f"criterion {criterion.type!r} reported a usage or a cost, but its model's `makes_paid_calls` is false; "
            + "a run that checks it between turns would report an incomplete cost as complete."
        )
    _log_outcome(criterion, outcome, diagnostic=ev.diagnostic)
    # Stamped here and nowhere else: only the caller sees the whole check, and a checker that
    # timed one step of its own work would be a second answer to one question.
    return outcome.model_copy(update={"duration_ms": elapsed_ms(started, clock.now())})


async def check_all(
    criteria: Sequence[BaseSuccessCriterion],
    ev: Evidence,
    *,
    checkers: Mapping[str, AnyChecker],
) -> list[CriterionResult]:
    """Every criterion, in declaration order, one at a time.

    Sequential by design, as in 0.12.7: two criteria running commands against one workspace
    is a race. ``checkers`` is explicit so a test can pass a subset and
    this module never imports the registry.
    """
    results: list[CriterionResult] = []
    for index, criterion in enumerate(criteria):
        results.append(await check_one(criterion, replace(ev, criterion_index=index), checkers=checkers))
    return results
