"""The grade phase: one `grades.jsonl` line from an environment the caller obtained (arch#pipeline-store).

`grade` builds the grading material itself, stages it through `prepare_grade` after the sweep,
runs the checkers, verifies the reference and appends the grade. Where the environment came
from — the execute environment after the reap, a container of the recorded image, a directory
on the host — is the caller's business, and `Grader` records which.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from coder_eval import __version__
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.grade_env import GradeEnvironment, GradeMaterial, prepare_grade, verify_reference
from coder_eval.env.protocol import EnvError, Environment, SweepReport
from coder_eval.env.recorder import workspace_log, write_workspace_log
from coder_eval.env.workspace import require_task
from coder_eval.grading.checkers import Evidence, JudgeServices, TranscriptSink, check_all
from coder_eval.grading.grade import build_grade, diagnostics_for, select_gate, weave_diagnostics
from coder_eval.grading.registry import checkers
from coder_eval.harness.driver import DialogGrader
from coder_eval.kernel.cancel import finished
from coder_eval.kernel.timing import WallClock, elapsed_ms
from coder_eval.pipeline.execute import GraderFactory
from coder_eval.pipeline.run_store import RunStore, replicate_log
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Graded
from coder_eval.schema.inputs.criteria import BaseSuccessCriterion
from coder_eval.schema.inputs.sandbox import GradeIsolation
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import UNMEASURED_TEXT, score_value
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.grade import CriterionResult, Grade, GradedWorkspace, Grader, GraderTrigger
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.stream import HarnessLine
from coder_eval.schema.status import EXECUTION_FACT_OUTCOMES


logger = logging.getLogger(__name__)


def grade_material(task_plan: TaskPlan) -> GradeMaterial:
    """The reference, resolved against the task file; absent when the task declares none or has no file."""
    task = require_task(task_plan)
    task_dir = task_plan.task_dir
    if task.reference is None or task_dir is None:
        return GradeMaterial()
    return GradeMaterial(reference_dir=task.reference.under(task_dir))


def grade_isolation(task_plan: TaskPlan, env: Environment) -> GradeIsolation:
    """Where a grade in ``env`` runs: ``sandbox.docker.grade_isolation`` in a container, ``same`` on the host.

    It follows the environment, not the plan's driver: a detached grade of a docker row on the
    host is ``same``.
    """
    task = require_task(task_plan)
    return task.sandbox.docker.grade_isolation if env.capabilities.isolation != "none" else "same"


def recorder_lines(store: RunStore, task_plan: TaskPlan) -> list[str] | None:
    """Every ``src: recorder`` line of the stored stream; ``None`` when there is no stream."""
    lines = store.read_stream(task_plan.key)
    if lines is None:
        return None
    return [line.line for line in lines if isinstance(line, HarnessLine) and line.src == "recorder"]


async def grade(
    task_plan: TaskPlan,
    execution: ExecutionRecord,
    trajectory: Trajectory | None,
    env: Environment,
    build: WorkspaceBuild,
    *,
    swept: SweepReport,
    store: RunStore,
    session: Session,
    trigger: GraderTrigger,
    workspace_kind: GradedWorkspace,
    record_criteria: bool = False,
) -> Grade | None:
    """Grade ``env``'s workspace and append the grade; ``None`` when grading itself failed.

    ``record_criteria`` writes the task's criteria into `Grader.success_criteria`: the caller sets
    it when they differ from the plan's (ADR 0015#suite-criteria-come-from-grades).
    After a terminal agent failure only the diagnostic subset runs. A failure to grade — a misused
    checker, an unreachable judge, a command that exits with its ``ungraded_exit_code``, a reference
    edited during grading, an environment that stopped while the criteria ran, a container read that
    did not run — is logged to ``grade.log`` with its traceback and appends nothing, so the row
    stays ungraded.
    """
    key = task_plan.key
    with replicate_log(store, key, "grade"):
        try:
            graded = await _graded(
                task_plan,
                execution,
                trajectory,
                env,
                build,
                swept=swept,
                store=store,
                session=session,
                trigger=trigger,
                workspace_kind=workspace_kind,
                record_criteria=record_criteria,
            )
        except Exception:
            logger.exception("grading %s failed; no grade is appended and the row stays ungraded", key)
            return None
    store.append_grade(key, graded)
    return graded


async def _graded(
    task_plan: TaskPlan,
    execution: ExecutionRecord,
    trajectory: Trajectory | None,
    env: Environment,
    build: WorkspaceBuild,
    *,
    swept: SweepReport,
    store: RunStore,
    session: Session,
    trigger: GraderTrigger,
    workspace_kind: GradedWorkspace,
    record_criteria: bool = False,
) -> Grade:
    task = require_task(task_plan)
    clock = WallClock()
    started = clock.now()
    criteria = task.success_criteria
    diagnostic = execution.outcome in EXECUTION_FACT_OUTCOMES
    checked = [criterion for _, criterion in diagnostics_for(criteria)] if diagnostic else list(criteria)
    if diagnostic:
        logger.info(
            "the agent phase ended %s: %d of %d criteria run as diagnostics, and grading cannot change the status",
            execution.outcome.value,
            len(checked),
            len(criteria),
        )
    status = store.status(task_plan.key)
    results, prepared = await _checked(
        task_plan,
        checked,
        trajectory,
        env,
        build,
        swept=swept,
        session=session,
        recorder=recorder_lines(store, task_plan),
        transcript_sink=store.transcript_sink(task_plan.key, status.n + 1 if isinstance(status, Graded) else 1),
        diagnostic=diagnostic,
        integrity=task.sandbox.docker.integrity and trigger == "run",
    )
    integrity = await prepared.integrity()
    graded = build_grade(
        criteria=criteria,
        results=weave_diagnostics(criteria, results) if diagnostic else results,
        execution=execution,
        grader=Grader(
            where="environment" if prepared.env.capabilities.isolation != "none" else "host",
            image_digest=prepared.env.image_digest,
            coder_eval_version=__version__,
            trigger=trigger,
            workspace=workspace_kind,
            success_criteria=list(criteria) if record_criteria else None,
            route=task_plan.routes.judge,
            environment_versions=dict(build.installed_tools),
        ),
        graded_at=clock.now(),
        integrity=integrity,
        duration_ms=elapsed_ms(started, clock.now()),
    )
    if not diagnostic:
        _log_total(graded)
    return graded


def _log_total(graded: Grade) -> None:
    gating = [result for result in graded.criteria if result.gating]
    passed = sum(1 for result in gating if result.passed)
    value = score_value(graded.weighted_score)
    score = f"{value:.3f}" if value is not None else UNMEASURED_TEXT
    logger.info(
        "criteria: %d of %d gating passed, weighted score %s, verdict %s", passed, len(gating), score, graded.verdict
    )


async def _checked(
    task_plan: TaskPlan,
    criteria: Sequence[BaseSuccessCriterion],
    trajectory: Trajectory | None,
    env: Environment,
    build: WorkspaceBuild,
    *,
    swept: SweepReport,
    session: Session,
    recorder: list[str] | None,
    transcript_sink: TranscriptSink | None,
    final: bool = True,
    diagnostic: bool = False,
    integrity: bool = False,
) -> tuple[list[CriterionResult], GradeEnvironment]:
    """Stage the material by the task's isolation, check ``criteria``, verify the reference, clean up.

    The one path a grade and a between-turns check share, so the material is always staged,
    verified and taken away the same way. A between-turns check (``final=False``) copies none of it
    into the environment (the checkers still get the host paths). Only a final check with
    ``integrity`` takes the integrity diff; a caller sets it for an in-run grade of a task that sets
    ``sandbox.docker.integrity``, as a detached grade's container is not the one the agent ran in.
    A final check of a `record_cli` task first replaces the workspace's `cli_mocks/` with
    ``recorder`` at `cli_mocks/calls.jsonl`; with no stream (``recorder`` is ``None``) it leaves
    `cli_mocks/` as it is. A failed write leaves no log; a failed removal fails the grade.
    ``diagnostic`` marks checks that run after a terminal agent failure.
    """
    material = grade_material(task_plan)
    prepared = await prepare_grade(
        env,
        build,
        material,
        swept=swept,
        isolation=grade_isolation(task_plan, env),
        final=final,
        integrity=integrity,
    )
    try:
        if final and require_task(task_plan).sandbox.record_cli:
            await _write_recorder_log(task_plan, prepared.env, recorder)
        results = await check_all(
            criteria,
            Evidence(
                workspace=prepared.workspace,
                trajectory=trajectory,
                criterion_env=prepared.criterion_env,
                reference_dir=prepared.host_reference,
                recorder_lines=recorder,
                judge=JudgeServices(
                    settings=session.settings,
                    route=task_plan.routes.judge,
                    host_home=session.host_home,
                    env=prepared.env,
                    judge_image=env.image_digest,
                    transcript_sink=transcript_sink,
                    harness_settings=session.harness_settings,
                ),
                diagnostic=diagnostic,
            ),
            checkers=checkers(),
        )
        running = await prepared.env.healthy()
        if running is False:
            raise EnvError(
                f"{task_plan.key}: the environment stopped during the grade, so its verdicts cannot be trusted"
            )
        if running is None:
            logger.warning("%s: the environment did not answer the health probe; the grade is kept", task_plan.key)
        await verify_reference(prepared)
    except BaseException:
        try:
            await finished(prepared.close())
        except EnvError as exc:
            logger.warning("%s: could not remove the grading material after a failure: %s", task_plan.key, exc)
        raise
    await prepared.close()
    return results, prepared


async def _write_recorder_log(task_plan: TaskPlan, env: Environment, recorder: list[str] | None) -> None:
    """Put the agent's recorded calls at `cli_mocks/calls.jsonl` (ADR 0011#final-grade-writes-recorder-log)."""
    if recorder is None:
        logger.warning(
            "%s: no stream, so no recorder log is written and the workspace's cli_mocks/ is left as it is",
            task_plan.key,
        )
        return
    text = workspace_log(recorder)
    if text is None:
        logger.warning(
            "%s: a read of the recorder log never recovered, so cli_mocks/ is removed and no log is written",
            task_plan.key,
        )
    await write_workspace_log(env, text)


class _BetweenTurns:
    """A dialog's `DialogGrader`: sweep, check and release, once per question.

    It stages no grading material into the environment: the agent runs there again after the
    check, so a criterion that copied the reference into the workspace would hand it the answer.
    In-process checkers still read the host paths.
    """

    def __init__(
        self,
        task_plan: TaskPlan,
        env: Environment,
        build: WorkspaceBuild,
        snapshot: Callable[[], Trajectory],
        *,
        store: RunStore,
        session: Session,
    ) -> None:
        self._task_plan = task_plan
        self._env = env
        self._build = build
        self._snapshot = snapshot
        self._store = store
        self._session = session

    async def check(self) -> bool | None:
        """Whether the task's gate passes on the workspace as the last turn left it.

        The criteria read the trajectory of the turns so far and the recorder lines the store
        holds, as the final grade reads the whole run's. The agent gets its files back
        afterwards, whether or not the check raised.
        """
        criteria = require_task(self._task_plan).success_criteria
        try:
            results, _ = await _checked(
                self._task_plan,
                criteria,
                self._snapshot(),
                self._env,
                self._build,
                swept=await self._env.sweep(),
                session=self._session,
                recorder=recorder_lines(self._store, self._task_plan),
                transcript_sink=None,
                final=False,
            )
        finally:
            await self._env.hand_over(self._build)
        return select_gate(None, criteria, results).passed


def dialog_grader(task_plan: TaskPlan, *, store: RunStore, session: Session) -> GraderFactory:
    """The `grader_for` a dialog task's `execute` is handed: it binds the material and the store, not execute."""

    def bind(env: Environment, build: WorkspaceBuild, snapshot: Callable[[], Trajectory]) -> DialogGrader:
        return _BetweenTurns(task_plan, env, build, snapshot, store=store, session=session)

    return bind
