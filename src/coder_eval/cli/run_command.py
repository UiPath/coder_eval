"""``coder-eval run`` and ``coder-eval execute``: one body over `RunOptions`, two signatures.

Each option is declared once, as an `Annotated` alias both signatures list, because Typer builds
its parser from a signature: the shared ones in `cli/options.py`, the two only ``run`` takes here.
`execute` is `run` with grading left out: it lists every option but ``--allow-host-grading``
and ``--junit-xml``, and the phase set is its only other difference.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from pydantic import ValidationError

from coder_eval.cli.console import (
    RunProgress,
    compiled_or_exit,
    configure_logging,
    exits_on,
    first_message,
    session_of,
    stderr_is_terminal,
)
from coder_eval.cli.interrupts import run_async
from coder_eval.cli.options import (
    ArtifactsDirOption,
    BackendOption,
    DriverOption,
    ExcludeTagsOption,
    ExperimentOption,
    FormatOption,
    FrameworkFormat,
    IncludeSkippedOption,
    LogFileOption,
    LoggingDirOption,
    MaxParallelOption,
    ModelOption,
    PreservationOption,
    RepeatsOption,
    ResumeOption,
    RetryErrorsOption,
    RunDirOption,
    SampleOption,
    SamplePerStratumOption,
    SandboxDriver,
    SetOption,
    StreamOption,
    StreamVerbosity,
    StrictOption,
    TagsOption,
    TaskFiles,
    TypeOption,
    VerboseOption,
    WorkspaceDirOption,
)
from coder_eval.cli.stream import StreamRenderer
from coder_eval.cli.summary import finish, start_line
from coder_eval.cli.task_files import task_files_or_default
from coder_eval.cli.telemetry import report_run, report_run_start, task_end_reporter
from coder_eval.pipeline.admit import Admission, RunRefusedError, admit
from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.redact import InlineCredentialError
from coder_eval.pipeline.run import RunResult, run
from coder_eval.pipeline.run_layout import RunStoreError, run_id_of
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.resolve.merge import MergeError
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import OverrideError, build_overrides
from coder_eval.resolve.plan import Plan
from coder_eval.schema.inputs.enums import ApiBackend, PreservationMode
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.index import RowSummary


AllowHostGradingOption = Annotated[
    bool,
    typer.Option(
        "--allow-host-grading",
        help=(
            "When --resume grades a `driver: docker` row, grade it on this host instead of in a container of "
            "the task's own image (the default). Such criteria then run against a filesystem lacking the "
            "container's paths and toolchain and may score differently than the run did, so those grades are "
            "stamped as graded on the host. Use it for a machine with no docker, or for criteria you know are "
            "host-portable."
        ),
    ),
]
JunitXmlOption = Annotated[
    Path | None,
    typer.Option(
        "--junit-xml",
        help="Write a JUnit XML report of task results to this path (for CI test-report ingestion).",
    ),
]


def run_tasks(
    ctx: typer.Context,
    task_files: TaskFiles = None,
    preservation_mode: PreservationOption = None,
    run_dir: RunDirOption = None,
    resume: ResumeOption = False,
    retry_errors: RetryErrorsOption = False,
    allow_host_grading: AllowHostGradingOption = False,
    max_parallel: MaxParallelOption = 1,
    verbose: VerboseOption = 0,
    log_file: LogFileOption = None,
    junit_xml: JunitXmlOption = None,
    tags: TagsOption = None,
    exclude_tags: ExcludeTagsOption = None,
    include_skipped: IncludeSkippedOption = False,
    strict: StrictOption = False,
    agent_type: TypeOption = None,
    model: ModelOption = None,
    stream: StreamOption = None,
    backend: BackendOption = None,
    experiment: ExperimentOption = None,
    sample: SampleOption = None,
    sample_per_stratum: SamplePerStratumOption = None,
    repeats: RepeatsOption = None,
    driver: DriverOption = None,
    set_overrides: SetOption = None,
    format: FormatOption = None,  # noqa: A002 — the flag's own name
    workspace_dir: WorkspaceDirOption = None,
    logging_dir: LoggingDirOption = None,
    artifacts_dir: ArtifactsDirOption = None,
) -> None:
    """Run evaluation tasks (optionally in parallel).

    When no TASK_FILES are provided, every .yaml file under tasks/ in a source checkout is discovered.

    Sandboxes are preserved by default for debugging (driver-derived mode).
    Use --preservation-mode NONE to clean up.

    Examples:

        coder-eval run

        coder-eval run tasks/hello_date.yaml

        coder-eval run tasks/*.yaml --preservation-mode NONE

        coder-eval run tasks/*.yaml --run-dir ./my-custom-run

        coder-eval run tasks/*.yaml --max-parallel 3

        coder-eval run tasks/*.yaml --verbose --log-file debug.log

        coder-eval run tasks/*.yaml --tags smoke

        coder-eval run tasks/*.yaml --tags golden,basic --exclude-tags example
    """
    del logging_dir, artifacts_dir
    run_pipeline(EXECUTE_AND_GRADE, **locals())


def execute_tasks(
    ctx: typer.Context,
    task_files: TaskFiles = None,
    preservation_mode: PreservationOption = None,
    run_dir: RunDirOption = None,
    resume: ResumeOption = False,
    retry_errors: RetryErrorsOption = False,
    max_parallel: MaxParallelOption = 1,
    verbose: VerboseOption = 0,
    log_file: LogFileOption = None,
    tags: TagsOption = None,
    exclude_tags: ExcludeTagsOption = None,
    include_skipped: IncludeSkippedOption = False,
    strict: StrictOption = False,
    agent_type: TypeOption = None,
    model: ModelOption = None,
    stream: StreamOption = None,
    backend: BackendOption = None,
    experiment: ExperimentOption = None,
    sample: SampleOption = None,
    sample_per_stratum: SamplePerStratumOption = None,
    repeats: RepeatsOption = None,
    driver: DriverOption = None,
    set_overrides: SetOption = None,
    format: FormatOption = None,  # noqa: A002 — the flag's own name
    workspace_dir: WorkspaceDirOption = None,
    logging_dir: LoggingDirOption = None,
    artifacts_dir: ArtifactsDirOption = None,
) -> None:
    """Run evaluation tasks WITHOUT checking their success criteria.

    Identical to `coder-eval run` except that nothing is graded: each task
    executes, its full trajectory is captured to trajectory.json, and the row
    stays ungraded with no weighted_score. Use it when an external
    harness owns the verdict, or to separate an expensive agent run from
    grading you want to iterate on afterwards.

    Grade the results afterwards with `coder-eval evaluate`.

    Execution failures still fail: a crash, timeout, or budget breach reports
    ERROR / TIMEOUT / TOKEN_BUDGET and exits non-zero exactly as under
    `run`. Only the verdict is withheld, never the facts of the run.

    Not supported here: --allow-host-grading (nothing is graded, so there is no
    host-grading decision to make — pass it to `coder-eval run --resume` or
    `coder-eval evaluate` instead), and simulation tasks (their turn-continuation
    logic reads criteria results).

    Examples:

        coder-eval execute tasks/hello_date.yaml

        coder-eval execute tasks/*.yaml --run-dir ./my-run --max-parallel 3
    """
    del logging_dir, artifacts_dir
    run_pipeline(EXECUTE_ONLY, allow_host_grading=False, **locals())


def run_pipeline(
    phases: frozenset[RunPhase],
    *,
    ctx: typer.Context,
    task_files: list[Path] | None,
    preservation_mode: PreservationMode | None,
    run_dir: Path | None,
    resume: bool,
    retry_errors: bool,
    allow_host_grading: bool,
    max_parallel: int,
    verbose: int,
    log_file: Path | None,
    tags: str | None,
    exclude_tags: str | None,
    include_skipped: bool,
    strict: bool,
    agent_type: str | None,
    model: str | None,
    stream: StreamVerbosity | None,
    backend: ApiBackend | None,
    experiment: Path | None,
    sample: int | None,
    sample_per_stratum: int | None,
    repeats: int | None,
    driver: SandboxDriver | None,
    set_overrides: list[str] | None,
    format: FrameworkFormat | None,  # noqa: A002 — the flag's own name
    workspace_dir: Path | None,
    junit_xml: Path | None = None,
) -> NoReturn:
    """The one body of ``run`` and ``execute``: options, plan, store, run, `finish`.

    Raises:
        typer.BadParameter: an option, a combination of options or an override is refused (exit 2).
        typer.Exit: always: the experiment or the plan does not compile, the run directory holds
            another plan (exit 1), or `finish` ends the run with `RunResult.exit_code`.
    """
    session = session_of(ctx)
    configure_logging(session, verbose=verbose, log_file=log_file)
    try:
        options = RunOptions(
            plan=plan_options(
                model=model,
                driver=driver,
                agent_type=agent_type,
                set_overrides=set_overrides,
                backend=backend,
                repeats=repeats,
                environ=session.plan_environ,
                cwd=Path.cwd(),
                strict=strict,
                max_rows=sample,
                sample_per_stratum=sample_per_stratum,
                include_tags=_tag_set(tags),
                exclude_tags=_tag_set(exclude_tags),
                include_skipped=include_skipped,
                preservation_mode=preservation_mode,
                max_parallel=max_parallel,
                refusals_as_rows=True,
            ),
            phases=phases,
            run_dir=run_dir,
            resume=resume,
            retry_errors=retry_errors,
            allow_host_grading=allow_host_grading,
            workspace_dir=workspace_dir,
        )
    except ValidationError as exc:
        raise typer.BadParameter(first_message(exc)) from exc
    files = task_files_or_default(task_files)
    report_run_start(
        options,
        task_files=len(files),
        stream=stream.value if stream is not None else None,
        experiment=experiment is not None,
    )
    plan = _compile(options, session, files=files, experiment=experiment, resumed=_resumed(options, session))
    store = session.store(run_dir or session.settings.runs_dir / plan.run_id)
    admission = _admit(plan, options, store, session)
    sinks = (
        (StreamRenderer(stream.value, batch=len(plan.tasks) > 1, redactor=session.redactor),)
        if stream is not None
        else ()
    )
    outcome = _run_under_the_bar(admission, session, sinks=sinks)
    report_run(outcome, plan, options)
    finish(outcome, store, plan=plan, junit_xml=junit_xml, harbor=format is FrameworkFormat.HARBOR)


def plan_options(
    *,
    model: str | None,
    driver: SandboxDriver | None,
    agent_type: str | None,
    set_overrides: list[str] | None,
    backend: ApiBackend | None,
    repeats: int | None,
    environ: Mapping[str, str],
    cwd: Path,
    strict: bool,
    **fields: Any,
) -> PlanOptions:
    """The `PlanOptions` of ``run``, ``execute`` and ``plan``: the override flags folded by
    `build_overrides`, and ``fields`` for the options only a run takes.

    Raises:
        typer.BadParameter: an override or an option is refused (exit 2).
    """
    try:
        return PlanOptions(
            overrides=build_overrides(
                model=model,
                driver=driver.value if driver else None,
                agent_type=agent_type,
                set_overrides=set_overrides or (),
            ),
            agent_type=agent_type,
            repeats=repeats,
            backend=backend,
            environ=environ,
            cwd=cwd,
            strict=strict,
            **fields,
        )
    except (OverrideError, MergeError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    except ValidationError as exc:
        raise typer.BadParameter(first_message(exc)) from exc


def _admit(plan: Plan, options: RunOptions, store: RunStore, session: Session) -> Admission:
    """The plan admitted into ``store``, its proxy probed first.

    Raises:
        typer.BadParameter: the options or a dead proxy refuse the plan (exit 2).
        typer.Exit: the store refused the plan: a different plan, a reserved name, or a credential held
            inline (exit 1).
    """
    with exits_on(RunStoreError, InlineCredentialError, ValidationError):
        try:
            return admit(plan, options, store, session)
        except RunRefusedError as exc:
            raise typer.BadParameter(str(exc)) from exc


def _run_under_the_bar(admission: Admission, session: Session, *, sinks: tuple[StreamRenderer, ...]) -> RunResult:
    """Print the start banner, and run under the progress bar.

    The bar is drawn on a terminal, without ``-s``, and when something runs.

    Raises:
        typer.Exit: the store refused a write during the run (exit 1).
    """
    decisions = admission.decisions.values()
    typer.echo(f"Run directory: {admission.store.run_dir}", err=True)
    typer.echo(start_line(decisions, max_parallel=admission.plan.max_parallel), err=True)
    drawn = not sinks and stderr_is_terminal() and any(decision != "skip" for decision in decisions)
    ended = task_end_reporter(admission.plan, decisions=admission.decisions)
    with exits_on(RunStoreError), RunProgress(len(admission.plan.tasks), enabled=drawn) as progress:

        def finished(key: ReplicateKey, row: RowSummary | None) -> None:
            progress.finished(key, row)
            ended(key, row)

        return run_async(
            run(
                admission,
                session,
                sinks=sinks,
                on_finished=finished,
            )
        )


def _resumed(options: RunOptions, session: Session) -> Plan | None:
    """The stored plan ``--resume`` continues, whose identity the recompiled plan takes.

    Raises:
        typer.Exit: the run directory holds no readable plan to resume (exit 1).
    """
    if not options.resume or options.run_dir is None:
        return None
    try:
        return session.store(options.run_dir).read_plan()
    except (RunStoreError, ValidationError) as exc:
        typer.echo(f"--resume found no plan to continue in {options.run_dir}: {exc}", err=True)
        raise typer.Exit(1) from exc


def _compile(
    options: RunOptions,
    session: Session,
    *,
    files: list[Path],
    experiment: Path | None,
    resumed: Plan | None,
) -> Plan:
    """The plan, its warnings printed, or exit 1 with the refusals printed.

    A task file the plan refuses is planned as one error row per variant; the refusals that stop
    the whole plan (no file resolved, two entries with one key, an experiment that does not load)
    still exit 1.

    A resumed plan compiles under the stored run's id, compile time and ``-j``, so an equal task
    set digests equal; a different ``-j`` is a warning, as in 0.12.7, and the run keeps its own.
    """
    if resumed is not None and resumed.max_parallel != options.plan.max_parallel:
        typer.echo(
            f"--resume keeps the run's --max-parallel {resumed.max_parallel} (asked for {options.plan.max_parallel})",
            err=True,
        )
    return compiled_or_exit(
        files,
        session=session,
        experiment=experiment,
        options=options.plan,
        resumed=resumed,
        run_id=run_id_of(options.run_dir) if options.run_dir is not None else None,
    )


def _tag_set(tags: str | None) -> frozenset[str] | None:
    return frozenset(tag.strip() for tag in tags.split(",") if tag.strip()) if tags else None
