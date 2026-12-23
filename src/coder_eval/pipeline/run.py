"""The run loop: every plan entry through `execute` and `grade`, under one task group (arch#pipeline-store).

A task body never raises: whatever fails becomes an outcome on its own row, so one replicate
cannot stop its siblings. Ctrl-C cancels the group; the started replicates stop their
environments, the waiting ones never start, and `run` returns an interrupted `RunResult`
rather than letting the cancellation escape.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from coder_eval.env.docker_owner import remove_orphaned_containers
from coder_eval.env.docker_proc import DOCKER
from coder_eval.env.plugins import skill_trees
from coder_eval.env.protocol import EnvError
from coder_eval.env.workspace import declared_dependency_trees, require_task
from coder_eval.grading.suite import gate_verdict
from coder_eval.kernel.errors import failure_text
from coder_eval.kernel.reducer import Sink
from coder_eval.pipeline.admit import Admission
from coder_eval.pipeline.environments import agent_credentials
from coder_eval.pipeline.evaluate import GradeRequest, OperatorTrust, grade_stored
from coder_eval.pipeline.execute import ExecutedReplicate, execute, graded_and_finalized
from coder_eval.pipeline.execute_records import failed_execution, refused_execution
from coder_eval.pipeline.grade import dialog_grader, grade, grade_isolation
from coder_eval.pipeline.options import GRADE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.recorded_gate import DetachedGradeError
from coder_eval.pipeline.resume import Decision, decide
from coder_eval.pipeline.run_layout import RunStoreError
from coder_eval.pipeline.run_store import RunStore, current_replicate, replicate_log
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Pending
from coder_eval.schema.records.common import UNMEASURED_TEXT, ErrorCategory, ReplicateKey
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.plan import Plan, TaskPlan, plan_digest
from coder_eval.schema.status import ERROR_BUCKETS


logger = logging.getLogger(__name__)

type FinishedHook = Callable[[ReplicateKey, RowSummary | None], None]
"""What `run` calls as each entry ends: its key, and its row or ``None`` when the row could not be read."""

RUN_WIDE_ERRORS: frozenset[ErrorCategory] = frozenset(
    {ErrorCategory.AGENT_BILLING_ERROR, ErrorCategory.AGENT_AUTH_ERROR}
)
"""The error categories that every later replicate on the same harness likely shares."""

RUN_WIDE_WARNING = (
    "%s is run-wide: the %d replicate(s) still to run on %s will likely fail the same way; press Ctrl-C to stop"
)

NOTHING_GRADED = "no replicate was graded"
"""The exit reason of a grade-only run that tried no key."""


@dataclass(frozen=True)
class GradedKey:
    """One key a grade-only run tried to grade, when its grade arm ended: the grade it appended
    (``None`` when grading failed or was refused), and the refusal, if any."""

    key: ReplicateKey
    grade: Grade | None
    refusal: str | None = None


@dataclass(frozen=True)
class RunResult:
    """What a run ended with: its index, the index it reports, what it was asked to do, whether it
    was cut short, and each key a grade-only run tried to grade.

    Never written: the index is the record, and the exit code is read off ``reported``. ``index`` is
    the whole run's (publish writes every page); ``reported`` is the whole index for `run` and
    `execute`, and for `GRADE_ONLY` the index narrowed to the keys this invocation tried.
    """

    index: RunIndex
    reported: RunIndex
    phases: frozenset[RunPhase]
    interrupted: bool = False
    graded: tuple[GradedKey, ...] = ()

    def exit_reasons(self) -> tuple[str, ...]:
        """Why the run is not a pass, in a fixed order, each with its count: failed, errored and
        infra-errored rows of ``reported``; then, only when grading was asked, failed and unevaluated
        suite gates (not for `GRADE_ONLY`) and rows that were not graded; then a grade-only run's grades
        that did not finish (refused or broken: the row may still read an older grade), or that it
        graded nothing. A grade-only run reads no gate (a gate over a subset means nothing) and counts
        a key it could not grade once, as a grade that did not finish, not also as a row not graded.
        Empty for a pass. It does not read ``interrupted``. The run's exit line names them.
        """
        tally = self.reported.tallies.run
        grading = "grade" in self.phases
        grade_only = self.phases == GRADE_ONLY
        suites = self.reported.tallies.by_variant_suite.values() if grading and not grade_only else ()
        gates = [gate_verdict(suite) for suite in suites]
        unfinished = [graded.key for graded in self.graded if graded.grade is None]
        ungraded = (
            sum(1 for row in self.reported.rows if row.category == "ungraded" and row.key not in unfinished)
            if grade_only
            else tally.ungraded
        )
        counts = (
            (tally.failed, "row(s) failed"),
            (tally.error, "row(s) error"),
            (tally.infra_error, "row(s) infra_error"),
            (gates.count("failed"), "suite gate(s) failed"),
            (gates.count("not evaluated"), "suite gate(s) not evaluated"),
            (ungraded if grading else 0, "row(s) not graded"),
            (len(unfinished), "grade(s) did not finish"),
        )
        nothing = (NOTHING_GRADED,) if grade_only and not self.graded else ()
        return tuple(f"{count} {what}" for count, what in counts if count) + nothing

    def exit_code(self) -> int:
        """2 when interrupted; 1 when `exit_reasons` names anything; else 0 — 0.12.7's gate."""
        if self.interrupted:
            return 2
        return 1 if self.exit_reasons() else 0


def parallelism(plan: Plan, phases: frozenset[RunPhase]) -> int:
    """How many replicates `run` works on at once: the plan's ``max_parallel`` when an agent runs,
    else one key at a time."""
    return plan.max_parallel if "execute" in phases else 1


def start_order(plan: Plan) -> list[TaskPlan]:
    """The plan's entries in the order `run` starts them: by replicate, then by
    ``sha256(run_id NUL task_id)``, then in plan order (ADR 0015#run-start-order-seeded)."""
    return sorted(
        plan.tasks,
        key=lambda entry: (
            entry.key.replicate,
            hashlib.sha256(f"{plan.run_id}\0{entry.key.task_id}".encode()).digest(),
        ),
    )


async def run(
    admission: Admission,
    session: Session,
    *,
    sinks: Sequence[Sink] = (),
    on_finished: FinishedHook | None = None,
) -> RunResult:
    """Run each admitted entry its decision does not skip, and reindex.

    When an agent runs, a plan with a docker task first removes this host's containers whose owner
    process is dead, and a run under ``runs_dir`` becomes ``runs/latest``; a grade-only run grades
    one key at a time and does neither. ``on_finished`` hears of every entry that ends, run, graded,
    skipped or failed, with its row (``None`` when the row could not be read); a grade-only run
    reports only an entry whose grade finished, and a cancelled entry is not reported.
    """
    plan, options, store, decisions = admission.plan, admission.options, admission.store, admission.decisions
    executes = "execute" in options.phases
    executed = [entry for entry in plan.tasks if decisions[entry.key] == "execute"]
    _log_shadowed_credentials(executed, session.host_environ)
    if executes and store.run_dir.parent.resolve() == session.settings.runs_dir.resolve():
        store.link_latest()
    semaphore = asyncio.Semaphore(parallelism(plan, options.phases))
    interrupted = False
    with skill_trees() as trees:
        replicate = _Replicate(
            plan,
            options,
            store,
            session=session,
            sinks=sinks,
            trees=trees,
            on_finished=on_finished,
            decisions=decisions,
            requests=admission.requests,
        )
        try:
            if executes and any(entry.driver == "docker" for entry in plan.tasks):
                await asyncio.to_thread(remove_orphaned_containers, DOCKER)
            async with asyncio.TaskGroup() as group:
                for task_plan in start_order(plan):
                    group.create_task(replicate.run(task_plan, semaphore))
        except asyncio.CancelledError:
            interrupted = True
            logger.warning("the run was interrupted; the replicates already started have stopped")
    index = store.reindex()
    graded = tuple(replicate.graded)
    tried = frozenset(each.key for each in graded)
    reported = store.index(where=lambda key: key in tried) if options.phases == GRADE_ONLY else index
    return RunResult(index, reported, options.phases, interrupted=interrupted, graded=graded)


def notify_finished(hook: FinishedHook | None, key: ReplicateKey, row: RowSummary | None) -> None:
    """Tell ``hook`` that ``key`` ended; a hook that raises is logged and never ends the run."""
    if hook is None:
        return
    try:
        hook(key, row)
    except Exception:
        logger.exception("the on_finished hook failed")


def _log_shadowed_credentials(entries: Sequence[TaskPlan], environ: Mapping[str, str]) -> None:
    """One INFO line for each distinct (kind, names) whose agent would inherit two or more of its
    harness's credential variables: the first one wins, and the launch blanks the rest.
    ``entries`` are the ones whose agent runs."""
    shadowed = {
        (entry.harness.kind, found)
        for entry in entries
        if (found := agent_credentials(entry, environ)) is not None and len(found) > 1
    }
    for kind, found in sorted(shadowed):
        logger.info(
            "%s are set; %s authenticates with %s; the agent does not see %s",
            " and ".join(found),
            kind,
            found[0],
            ", ".join(found[1:]),
        )


class _Replicate:
    """One plan entry's task body. It never raises for the entry it runs."""

    def __init__(
        self,
        plan: Plan,
        options: RunOptions,
        store: RunStore,
        *,
        session: Session,
        sinks: Sequence[Sink],
        trees: Path,
        on_finished: FinishedHook | None,
        decisions: Mapping[ReplicateKey, Decision | None],
        requests: Mapping[ReplicateKey, GradeRequest],
    ) -> None:
        """``decisions`` is what `admit` read before the run; an entry planned to execute, or whose
        status could not be read (``None``, which is still tried), counts as still to run on its
        harness kind until it ends. Every replicate runs on one event loop, so the counts need no
        lock. ``graded`` collects the ended grade arms of a grade-only run."""
        self._plan = plan
        self._options = options
        self._store = store
        self._session = session
        self._sinks = sinks
        self._trees = trees
        self._on_finished = on_finished
        self._planned = decisions
        self._requests = requests
        self._logs_rows = "execute" in options.phases
        self.graded: list[GradedKey] = []
        self._finished_grades: set[ReplicateKey] = set()
        self._kinds = {entry.key: entry.harness.kind for entry in plan.tasks}
        self._to_run = Counter(self._kinds[key] for key, decision in decisions.items() if decision in ("execute", None))
        self._run_wide_warned: set[tuple[str, ErrorCategory]] = set()

    async def run(self, task_plan: TaskPlan, semaphore: asyncio.Semaphore) -> None:
        """Decide and act on one entry, then report it. Only a cancellation leaves; any exception is
        logged here."""
        async with semaphore:
            decision: Decision | None = None
            try:
                decision = await self._decided(task_plan)
            except Exception:
                logger.exception("%s could not be run at all", task_plan.key)
            self._finish(task_plan.key, decision)

    async def _decided(self, task_plan: TaskPlan) -> Decision:
        """Act on the admitted decision. An entry whose status could not be read is read again, so
        the store's refusal is raised here and logged by `run`."""
        decision = self._planned[task_plan.key]
        if decision is None:
            decision = decide(self._store.status(task_plan.key), self._options.phases)
        match decision:
            case "execute":
                await self._execute(task_plan)
            case "grade":
                await self._grade_stored(task_plan)
            case "skip":
                if self._logs_rows:
                    logger.info("%s is already done; skipped", task_plan.key)
            case _:
                assert_never(decision)
        return decision

    def _finish(self, key: ReplicateKey, decision: Decision | None) -> None:
        """Read the row once, logged as the replicate's own: the end line of an entry that executed
        or graded (a WARNING with the failure for an errored row), then the ``on_finished`` hook for
        every entry, except an entry whose grade did not finish in a grade-only run: its row is not read.
        A faulty hook is logged and never ends the run."""
        token = current_replicate.set(key)
        try:
            if self._planned[key] in ("execute", None):
                self._to_run[self._kinds[key]] -= 1
            if self._options.phases == GRADE_ONLY and key not in self._finished_grades:
                return
            logged = self._logs_rows and decision in ("execute", "grade")
            used = logged or decision == "execute" or self._on_finished is not None
            row = self._row(key) if used else None
            if row is not None and logged:
                self._log_row(row)
            if row is not None and decision == "execute":
                self._warn_run_wide(row, self._kinds[key])
            notify_finished(self._on_finished, key, row)
        finally:
            current_replicate.reset(token)

    def _warn_run_wide(self, row: RowSummary, kind: str) -> None:
        """One WARNING for each (harness kind, category) of a run-wide error that a
        replicate executed in this run ended with, while replicates of that kind are still to run."""
        category = row.error_category
        if category is None or category not in RUN_WIDE_ERRORS or self._to_run[kind] <= 0:
            return
        if (kind, category) in self._run_wide_warned:
            return
        self._run_wide_warned.add((kind, category))
        logger.warning(RUN_WIDE_WARNING, category.value, self._to_run[kind], kind)

    def _row(self, key: ReplicateKey) -> RowSummary | None:
        try:
            return self._store.row(key)
        except Exception:
            logger.exception("finished, and its row could not be read")
            return None

    @staticmethod
    def _log_row(row: RowSummary) -> None:
        failed = row.category in ERROR_BUCKETS
        because = f"; {failure_text(row.error_category, row.error_message)}" if failed else ""
        took = f"{row.duration:.1f}s" if row.duration is not None else f"{UNMEASURED_TEXT} time"
        level = logging.WARNING if failed else logging.INFO
        message = "finished: %s (%s) in %s, %d turn(s)%s"
        logger.log(level, message, row.status.value, row.category, took, row.iteration_count, because)

    async def _grade_stored(self, task_plan: TaskPlan) -> None:
        """Grade what the store holds; a row the rules leave ungraded stays so. On resume, the
        admitted entry with the host's environ; under `GRADE_ONLY`, the key's `GradeRequest`."""
        request = self._requests.get(task_plan.key)
        if request is not None:
            await self._requested(task_plan.key, request)
            return
        try:
            await grade_stored(
                self._session,
                self._store,
                task_plan.key,
                environ=self._session.host_environ,
                trust=OperatorTrust(task_plan),
                trigger="resume",
                allow_host_grading=self._options.allow_host_grading,
            )
        except DetachedGradeError as refused:
            logger.info("%s is not graded on resume: %s", task_plan.key, refused)

    async def _requested(self, key: ReplicateKey, request: GradeRequest) -> None:
        """`evaluate`'s arm, with the credential-free environ: a stored run is untrusted input. Each
        arm that ends is recorded in ``graded``: a refusal with its reason, an unexpected error as a
        grade that did not finish, its traceback in the key's ``grade.log``; a cancelled arm is not
        recorded."""
        try:
            grade = await grade_stored(
                self._session,
                self._store,
                key,
                environ=self._session.plan_environ,
                trust=request.trust,
                trigger="evaluate",
                allow_host_grading=self._options.allow_host_grading,
                workspace=request.workspace,
            )
        except (DetachedGradeError, EnvError, RunStoreError) as refused:
            self.graded.append(GradedKey(key, None, str(refused)))
        except Exception:
            with replicate_log(self._store, key, "grade"):
                logger.exception("grading %s failed; no grade is appended", key)
            self.graded.append(GradedKey(key, None))
        else:
            self.graded.append(GradedKey(key, grade))
            if grade is not None:
                self._finished_grades.add(key)

    async def _execute(self, task_plan: TaskPlan) -> None:
        """Execute, then grade when asked; an entry the plan refused gets its record and starts nothing."""
        if task_plan.task is None:
            record = refused_execution(task_plan, run_id=self._plan.run_id, plan_digest=plan_digest(self._plan))
            self._store.write_execution(task_plan.key, record)
            return
        try:
            executed = await execute(
                task_plan,
                store=self._store,
                session=self._session,
                workspace_dir=self._options.workspace_dir,
                sinks=self._sinks,
                skill_trees=self._trees,
                grader_for=dialog_grader(task_plan, store=self._store, session=self._session)
                if "grade" in self._options.phases
                else None,
            )
            preservation = task_plan.preservation if self._options.workspace_dir is None else None
            await graded_and_finalized(
                self._graded_then_post_run(task_plan, executed),
                executed.env,
                task_plan.key,
                store=self._store,
                kept=lambda graded: (
                    preservation,
                    declared_dependency_trees(require_task(task_plan)) if graded is not None else None,
                ),
            )
        except Exception as exc:
            logger.exception("%s failed outside its own outcome", task_plan.key)
            self._record_failure(task_plan, exc)

    async def _graded_then_post_run(self, task_plan: TaskPlan, executed: ExecutedReplicate) -> Grade | None:
        """The grade, then `post_run`, also after a grade that raised; a cancel skips `post_run`."""
        try:
            graded = await self._graded(task_plan, executed)
        except Exception:
            await executed.post_run()
            raise
        await executed.post_run()
        return graded

    async def _graded(self, task_plan: TaskPlan, executed: ExecutedReplicate) -> Grade | None:
        """The grade of an executed replicate; ``None`` when grading was not asked or the build or the
        sweep did not happen."""
        if "grade" not in self._options.phases or executed.build is None or executed.swept is None:
            return None
        return await grade(
            task_plan,
            executed.execution,
            executed.trajectory,
            executed.env,
            executed.build,
            swept=executed.swept,
            store=self._store,
            session=self._session,
            trigger="run",
            workspace_kind="snapshot" if grade_isolation(task_plan, executed.env) == "fresh" else "adopted",
        )

    def _record_failure(self, task_plan: TaskPlan, exc: Exception) -> None:
        """A replicate that raised before writing its execution gets one, so its row says why."""
        try:
            if isinstance(self._store.status(task_plan.key), Pending):
                record = failed_execution(
                    task_plan, run_id=self._plan.run_id, plan_digest=plan_digest(self._plan), exc=exc
                )
                self._store.write_execution(task_plan.key, record)
        except Exception:
            logger.exception("%s: its failure could not be recorded either", task_plan.key)
