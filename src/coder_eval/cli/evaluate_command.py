"""``coder-eval evaluate``: grade a directory against a task, or re-grade a stored run.

The request, its admission and the grade are `pipeline/evaluation.py`'s; this module prints. A
run directory is untrusted input: what its stored plan would run here is refused unless
``--allow-recorded-commands`` (arch#resume).
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from pydantic import ValidationError

from coder_eval.cli.console import compiled_or_exit, configure_logging, exits_on, first_message, session_of
from coder_eval.cli.interrupts import run_async
from coder_eval.cli.options import FrameworkFormat, VerboseOption
from coder_eval.cli.summary import finish
from coder_eval.cli.telemetry import report_run, task_end_reporter
from coder_eval.env.protocol import EnvError
from coder_eval.pipeline.evaluation import (
    EvaluateAdmission,
    EvaluateMode,
    EvaluateRequest,
    EvaluateTarget,
    EvaluateTargetError,
    StoredEvaluation,
    admit_evaluate,
    resolve_evaluate_target,
)
from coder_eval.pipeline.evaluation import evaluate as evaluate_admitted
from coder_eval.pipeline.options import GRADE_ONLY, RunOptions
from coder_eval.pipeline.recorded_gate import DetachedGradeError
from coder_eval.pipeline.redact import InlineCredentialError
from coder_eval.pipeline.run import GradedKey
from coder_eval.pipeline.run_layout import GRADE_LOG, RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.reports.harbor.atif_input import read_trajectory
from coder_eval.reports.row_facts import criterion_mark
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.status import EXECUTION_FACT_OUTCOMES, status


def evaluate(
    ctx: typer.Context,
    task_or_run_dir: Annotated[
        Path,
        typer.Argument(
            metavar="TASK_FILE_OR_RUN_DIR",
            exists=True,
            help="Task YAML file, or (when it is the only argument) a finished run directory.",
        ),
    ],
    work_dir: Annotated[
        Path | None,
        typer.Argument(help="Directory containing the code to evaluate. Omit when TASK_FILE is a run directory."),
    ] = None,
    workspace: Annotated[
        Path | None,
        typer.Option(
            "--workspace",
            help=(
                "Grade this directory instead of the run's own artifacts. One replicate's run directory only (e.g. "
                "a verifier's /app)."
            ),
        ),
    ] = None,
    in_place: Annotated[
        bool | None,
        typer.Option(
            "--in-place/--copy",
            help=(
                "For a plain work directory: grade it where it is, or copy it into a fresh sandbox first (the "
                "default). Copying filters build output (node_modules, dist, build, .venv). The grade installs a "
                "declared env_packages tree into the copy again; a criterion that reads other filtered output needs "
                "--in-place. A run directory's artifacts/ are graded on an unfiltered copy, so no criterion writes "
                "into them; --in-place/--copy applies to a plain directory only."
            ),
        ),
    ] = None,
    verbose: VerboseOption = 0,
    preserve: Annotated[
        bool,
        typer.Option(
            "--preserve/--no-preserve",
            "-p/-P",
            help=(
                "Move sandbox artifacts to run directory (default: preserve). The temp sandbox is always removed. "
                "Ignored for a run directory, whose graded copy is always removed, and when grading a plain "
                "directory in place — an adopted directory is never moved or deleted."
            ),
        ),
    ] = True,
    allow_recorded_commands: Annotated[
        bool,
        typer.Option(
            "--allow-recorded-commands",
            help=(
                "Accept what the run directory's own plan.json would do on this host: shell (run_command and "
                "every other criterion outside the read-only checks), judges on your credentials, host files "
                "copied into the grade, an `install env_packages` of a declared tree the graded workspace lost "
                "and, for a `driver: docker` row, starting a container of the image the record names. A run "
                "directory is a shareable artifact, so its recorded config is untrusted input; without this, "
                "grading refuses rather than running it here."
            ),
        ),
    ] = False,
    allow_host_grading: Annotated[
        bool,
        typer.Option(
            "--allow-host-grading",
            help=(
                "Grade a `driver: docker` run on THIS HOST instead of in a container of the task's own image (the "
                "default). For a machine with no docker, or criteria you know are host-portable. The criteria then "
                "run against a filesystem lacking the container's paths and toolchain, so scores may differ from "
                "the run; such grades are stamped as graded on the host."
            ),
        ),
    ] = False,
    run_dir: Annotated[
        Path | None,
        typer.Option(
            "--run-dir",
            help="Where the graded records land (default: auto-generated timestamped directory in runs/)",
        ),
    ] = None,
    trajectory_format: Annotated[
        FrameworkFormat | None,
        typer.Option(
            "--format",
            help=(
                "Only 'harbor': grade the directory with an ATIF trajectory.json from an agent phase that ran "
                "elsewhere. Requires --trajectory and the two-argument TASK_FILE WORK_DIR form."
            ),
        ),
    ] = None,
    trajectory: Annotated[
        Path | None,
        typer.Option(
            "--trajectory",
            exists=True,
            dir_okay=False,
            help="An ATIF trajectory.json the trajectory criteria read. Required with --format harbor.",
        ),
    ] = None,
) -> NoReturn:
    """Evaluate criteria against a directory, or re-grade a finished run.

    Three shapes, told apart by what the target holds:

    Grade a directory against a task (no agent runs):
        coder-eval evaluate tasks/hello.yaml ./my_solution

    Re-grade a finished replicate — including one produced by `coder-eval execute`,
    which leaves every row ungraded. The run's own records supply the resolved config
    AND the trajectory, so criteria that read the agent's tool calls score exactly as
    they would have during the run:
        coder-eval execute tasks/hello.yaml --run-dir ./r
        coder-eval evaluate ./r/default/hello/00

    Re-grade every executed replicate of a run:
        coder-eval evaluate ./r

    Iterate on criteria against a run you already paid for, by passing a task
    file over a run directory (its trajectory and workspace are still used):
        coder-eval evaluate tasks/hello.edited.yaml ./r/default/hello/00
    """
    try:
        request = EvaluateRequest(
            target=resolve_evaluate_target(task_or_run_dir, work_dir),
            workspace=workspace,
            in_place=in_place,
            preserve=preserve,
            allow_recorded_commands=allow_recorded_commands,
            allow_host_grading=allow_host_grading,
            run_dir=run_dir,
        )
    except EvaluateTargetError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except ValidationError as exc:
        raise typer.BadParameter(first_message(exc)) from exc
    _refuse_trajectory_options(request.target, trajectory_format, trajectory)
    session = session_of(ctx).for_evaluate()
    configure_logging(session, verbose=verbose, log_file=None)
    admission = _admitted(request, session, trajectory=_read_trajectory(trajectory) if trajectory is not None else None)
    if isinstance(admission, StoredEvaluation):
        _echo_notes(admission, request)
    with exits_on(RunStoreError, EnvError):
        outcome = run_async(evaluate_admitted(admission, session, on_finished=task_end_reporter(admission.plan)))
    if isinstance(admission, StoredEvaluation):
        for graded in outcome.graded:
            _echo_graded(graded, admission.store)
        options = admission.admission.options
    else:
        (directory,) = outcome.graded
        if directory.grade is None:
            typer.echo(f"grading failed; see the run's {GRADE_LOG}", err=True)
        else:
            _report(directory.grade, admission.store.run_dir)
        options = RunOptions(phases=GRADE_ONLY)
    report_run(outcome, admission.plan, options)
    finish(outcome, admission.store, plan=admission.plan)


def _admitted(request: EvaluateRequest, session: Session, *, trajectory: Trajectory | None) -> EvaluateAdmission:
    """The admission, or exit 1 with why not; a stored run that cannot be read says so first.

    Raises:
        typer.Exit: the target, the plan or the store refused the grade (exit 1).
    """
    admitting = functools.partial(
        admit_evaluate,
        request,
        session,
        compile_task=lambda task_file, resumed: compiled_or_exit([task_file], session=session, resumed=resumed),
        trajectory=trajectory,
    )
    if request.target.mode is EvaluateMode.WORK_DIR:
        with exits_on(DetachedGradeError, InlineCredentialError, RunStoreError):
            return admitting()
    try:
        with exits_on(DetachedGradeError):
            return admitting()
    except (RunStoreError, ValidationError) as exc:
        typer.echo(f"{request.target.target} is not a readable run: {exc}", err=True)
        raise typer.Exit(1) from exc


def _echo_notes(admission: StoredEvaluation, request: EvaluateRequest) -> None:
    """What a stored grade leaves out, before it grades."""
    if admission.run_dir_ignored:
        typer.echo(f"--run-dir is ignored: the grade lands in {request.target.target}'s own run", err=True)
    if admission.unexecuted:
        typer.echo(f"{admission.unexecuted} planned replicate(s) hold no execution to grade; skipped", err=True)
    for key in admission.unplanned:
        typer.echo(f"{key.label}: {request.target.task_file} plans no such task; not graded", err=True)


def _refuse_trajectory_options(
    target: EvaluateTarget, trajectory_format: FrameworkFormat | None, trajectory: Path | None
) -> None:
    """``--format harbor`` and ``--trajectory`` go together, and only in the two-argument form.

    Raises:
        typer.BadParameter: any other combination (exit 2).
    """
    if trajectory_format is not None and trajectory is None:
        raise typer.BadParameter("--format harbor needs --trajectory FILE: the ATIF trajectory.json to grade with.")
    if trajectory is not None and trajectory_format is None:
        raise typer.BadParameter("--trajectory needs --format harbor.")
    if trajectory is not None and target.mode is not EvaluateMode.WORK_DIR:
        raise typer.BadParameter(
            "--format harbor grades a plain directory (TASK_FILE WORK_DIR); a run directory has its own trajectory."
        )


def _read_trajectory(path: Path) -> Trajectory:
    """The ATIF file, normalized for the checkers.

    Raises:
        typer.Exit: the file cannot be read or is not ATIF v1 (exit 1, with the first validation message).
    """
    try:
        return read_trajectory(path)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        typer.echo(f"{path} is not an ATIF v1 trajectory: {where}: {first['msg']}", err=True)
        raise typer.Exit(1) from exc
    except OSError as exc:
        typer.echo(f"{path} cannot be read: {exc}", err=True)
        raise typer.Exit(1) from exc


def _echo_graded(graded: GradedKey, store: RunStore) -> None:
    """One key's result: its refusal, the line of a grade that did not finish, or its criteria table."""
    if graded.refusal is not None:
        typer.echo(f"{graded.key.label}: {graded.refusal}", err=True)
    elif graded.grade is None:
        typer.echo(f"{graded.key.label}: grading failed; see its {GRADE_LOG}", err=True)
    else:
        execution = store.load(graded.key).execution
        _report(graded.grade, store.replicate_dir(graded.key), shown=_shown(graded.grade, execution))


def _shown(graded: Grade, execution: ExecutionRecord | None) -> str:
    """The word the last line names: the row's status when an execution fact decides it (a crash,
    a stop before the first turn), because the diagnostics' FAIL is no verdict; else the verdict."""
    if execution is not None and execution.outcome in EXECUTION_FACT_OUTCOMES:
        return status(execution, [graded]).value
    return graded.verdict


def _report(graded: Grade, where: Path, *, shown: str | None = None) -> None:
    """The criteria table: ``<mark>  type  description`` and each failure's reason, then ``shown``
    (the verdict by default) and ``where``."""
    for result in graded.criteria or graded.diagnostics:
        mark = criterion_mark(result, diagnostic=not graded.criteria)
        typer.echo(f"  {mark}  {result.type}  {result.description}")
        reason = result.error or (result.details if result.passed is False else None)
        if reason and mark in ("FAIL", "DIAGNOSTIC FAIL"):
            for line in reason.splitlines()[:5]:
                typer.echo(f"        > {line}")
    typer.echo(f"{shown or graded.verdict}  {where}")
