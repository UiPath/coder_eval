"""``coder-eval evaluate`` as a pipeline entry: the target's shape, the request, the admission, the grade.

``evaluate`` accepts shapes that look alike on the command line:

    coder-eval evaluate tasks/hello.yaml ./my_solution   # grade a directory
    coder-eval evaluate runs/latest/default/hello/00     # re-grade a finished replicate
    coder-eval evaluate runs/latest                      # re-grade every replicate of a run

A replicate directory holds ``execution.json``; a run root holds ``plan.json``. The shape is
detected from the target rather than from a flag the caller has to remember. `admit_evaluate`
decides everything before anything runs, as `admit` does for `run`; `evaluate` runs what it
admitted. A run directory is untrusted input: what its stored plan would run here is refused
unless allowed (arch#resume).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from coder_eval.pipeline.admit import Admission, admit
from coder_eval.pipeline.evaluate import Adopt, Copy, GradeMode, grade_path, grade_requests, stored_target
from coder_eval.pipeline.options import GRADE_ONLY, RunOptions
from coder_eval.pipeline.recorded_gate import DetachedGradeError
from coder_eval.pipeline.run import FinishedHook, GradedKey, RunResult, notify_finished, run
from coder_eval.pipeline.run_layout import EXECUTION_JSON, PLAN_JSON, is_run_root
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.plan import Plan


class EvaluateMode(StrEnum):
    """Which shape the caller asked for."""

    WORK_DIR = "work_dir"
    """Grade a plain directory against a task file."""

    RUN_DIR = "run_dir"
    """Re-grade one finished replicate: the store supplies its plan entry and trajectory."""

    RUN_ROOT = "run_root"
    """Re-grade every executed replicate of a run."""


@dataclass(frozen=True)
class EvaluateTarget:
    """The resolved intent behind ``evaluate``'s positional arguments."""

    mode: EvaluateMode
    target: Path
    """The replicate or run directory (RUN_DIR, RUN_ROOT) or the directory to grade (WORK_DIR)."""

    task_file: Path | None
    """Explicit task YAML. Required in WORK_DIR mode; an optional override otherwise."""


class EvaluateTargetError(ValueError):
    """The positionals do not describe a supported shape."""


def is_run_dir(path: Path) -> bool:
    """Whether ``path`` is a finished replicate directory (it holds ``execution.json``)."""
    return (path / EXECUTION_JSON).is_file()


def resolve_evaluate_target(first: Path, second: Path | None) -> EvaluateTarget:
    """Map ``evaluate``'s one-or-two positionals onto a mode and a target.

    Raises:
        EvaluateTargetError: the arguments match no shape. The message names what was passed
            and what to pass instead.
    """
    if second is None:
        if not first.is_dir():
            raise EvaluateTargetError(
                f"{first} is not a directory. With a single argument, pass a finished run "
                + f"directory (one containing {EXECUTION_JSON} or {PLAN_JSON}). To grade a directory "
                + "against a task, pass both: coder-eval evaluate <task.yaml> <directory>"
            )
        if is_run_root(first):
            return EvaluateTarget(mode=EvaluateMode.RUN_ROOT, target=first, task_file=None)
        if not is_run_dir(first):
            raise EvaluateTargetError(
                f"{first} holds no {EXECUTION_JSON}, so it is not a run directory. Pass the task "
                + f"file too: coder-eval evaluate <task.yaml> {first}"
            )
        return EvaluateTarget(mode=EvaluateMode.RUN_DIR, target=first, task_file=None)
    if second.is_dir() and is_run_root(second):
        return EvaluateTarget(mode=EvaluateMode.RUN_ROOT, target=second, task_file=first)
    mode = EvaluateMode.RUN_DIR if second.is_dir() and is_run_dir(second) else EvaluateMode.WORK_DIR
    return EvaluateTarget(mode=mode, target=second, task_file=first)


class EvaluateRequest(BaseModel):
    """What ``evaluate`` was asked to grade, and how. Frozen; an option that does not apply to the
    target's shape is refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: EvaluateTarget
    workspace: Path | None = None
    in_place: bool | None = None
    preserve: bool = True
    allow_recorded_commands: bool = False
    allow_host_grading: bool = False
    run_dir: Path | None = None

    @model_validator(mode="after")
    def _refuse_what_does_not_apply(self) -> Self:
        """``--workspace`` names one replicate's directory, and ``--in-place``/``--copy`` a plain directory."""
        if self.workspace is not None and self.target.mode is EvaluateMode.WORK_DIR:
            raise ValueError(
                "--workspace applies to a run directory only; in the two-argument form the directory to grade is "
                + "already the second argument."
            )
        if self.workspace is not None and self.target.mode is EvaluateMode.RUN_ROOT:
            raise ValueError(
                "--workspace names one replicate's directory; pass that replicate's run directory, not the run root."
            )
        if self.in_place is not None and self.target.mode is not EvaluateMode.WORK_DIR:
            raise ValueError(
                "--in-place/--copy applies to a plain directory; a run directory's artifacts/ are graded on an "
                + "unfiltered copy."
            )
        return self


@dataclass(frozen=True)
class DirectoryEvaluation:
    """``evaluate <task> <dir>``, admitted: the plan's one entry, written to a fresh store."""

    store: RunStore
    plan: Plan
    directory: Path
    mode: GradeMode
    trajectory: Trajectory | None


@dataclass(frozen=True)
class StoredEvaluation:
    """``evaluate <run_dir>`` or ``evaluate <run_root>``, admitted into the run's own store."""

    store: RunStore
    plan: Plan
    admission: Admission
    unexecuted: int
    """The planned replicates of a whole run that hold no execution to grade."""
    unplanned: tuple[ReplicateKey, ...]
    """The executed keys an explicit task file plans no entry for; they are not graded."""
    run_dir_ignored: bool
    """``--run-dir`` was given: the grade lands in the run's own directory instead."""


type EvaluateAdmission = DirectoryEvaluation | StoredEvaluation
type Compile = Callable[[Path, Plan | None], Plan]
"""The caller's compile of an explicit task file, under a stored plan's identity when one is given."""


def admit_evaluate(
    request: EvaluateRequest, session: Session, *, compile_task: Compile, trajectory: Trajectory | None
) -> EvaluateAdmission:
    """Decide what ``evaluate`` grades before anything runs.

    A directory: it must exist, the task file must plan one entry, and the plan is written to
    ``request.run_dir`` (else ``<runs_dir>/<run_id>``). A stored run: the target's plan is read, an
    explicit task file compiles under that plan's identity, and the keys are admitted `GRADE_ONLY`.

    Raises:
        DetachedGradeError: the directory is missing, the plan holds other than one entry, or the
            stored target is not a replicate of a run.
        RunStoreError: the run directory holds a different plan, or a stored plan cannot be read.
        ValidationError: a stored plan does not parse, or a grade line of any key names a criterion type
            that is not installed: the reindex after a paid grade would refuse it.
        InlineCredentialError: the directory's plan holds a credential inline.
    """
    target = request.target
    if target.mode is EvaluateMode.WORK_DIR:
        task_file = target.task_file
        assert task_file is not None  # noqa: S101 — the WORK_DIR shape always carries one
        if not target.target.is_dir():
            raise DetachedGradeError(f"{target.target} is not a directory to grade")
        plan = compile_task(task_file, None)
        if len(plan.tasks) != 1:
            raise DetachedGradeError(
                f"{task_file} plans {len(plan.tasks)} entries; `evaluate <task> <dir>` grades one directory "
                + "against one"
            )
        store = session.store(request.run_dir or session.settings.runs_dir / plan.run_id)
        store.write_plan(plan)
        mode = Adopt() if request.in_place else Copy(keep=request.preserve)
        return DirectoryEvaluation(store, plan, target.target, mode, trajectory)
    whole_run = target.mode is EvaluateMode.RUN_ROOT
    selected = stored_target(target.target, whole_run=whole_run, session=session)
    plan = selected.store.read_plan()
    selected.store.index()
    explicit = compile_task(target.task_file, plan).tasks if target.task_file is not None else []
    requests, unplanned = grade_requests(
        selected.keys,
        explicit,
        whole_run=whole_run,
        workspace=request.workspace,
        allow_recorded_commands=request.allow_recorded_commands,
    )
    options = RunOptions(phases=GRADE_ONLY, allow_host_grading=request.allow_host_grading)
    admission = admit(plan, options, selected.store, session, requests=requests)
    return StoredEvaluation(
        selected.store, plan, admission, selected.unexecuted, unplanned, run_dir_ignored=request.run_dir is not None
    )


async def evaluate(
    admission: EvaluateAdmission, session: Session, *, on_finished: FinishedHook | None = None
) -> RunResult:
    """Grade what `admit_evaluate` admitted, and reindex.

    A directory grades against the credential-free environment; a stored run grades through the
    run's scheduler, one key at a time. A row on an execution fact never passes: its grade is the
    diagnostics, and `build_grade` makes that ``FAIL``, so grading cannot overturn a crash.
    ``on_finished`` hears of each entry whose grade finished, as in a grade-only `run`.

    Raises:
        EnvError: the directory's grade environment could not start, or a copy or an install failed.
        RunStoreError: the store refused a write.
    """
    match admission:
        case DirectoryEvaluation(store=store, plan=plan):
            graded = await grade_path(
                session,
                store,
                plan,
                admission.directory,
                environ=session.plan_environ,
                mode=admission.mode,
                trajectory=admission.trajectory,
            )
            index = store.reindex()
            key = plan.tasks[0].key
            if graded is not None:
                notify_finished(on_finished, key, next((row for row in index.rows if row.key == key), None))
            return RunResult(index, index, GRADE_ONLY, graded=(GradedKey(key, graded),))
        case StoredEvaluation():
            return await run(admission.admission, session, on_finished=on_finished)
