"""Batch execution support for running resolved tasks in parallel.

This module provides the unified run_batch() function that accepts pre-resolved
tasks (list[ResolvedTask]) and executes them with concurrency control,
exception handling, and result aggregation.

Task loading, config resolution, and CLI override application are handled
upstream by resolve_all_tasks() in experiment.py.
"""

import asyncio
import json
import logging
import os
import shutil
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from ..errors import AgentConfigError
from ..errors.retry import create_error_context
from ..models import (
    AgentKind,
    EvaluationResult,
    FinalStatus,
    PreservationMode,
    ResolvedTask,
    RunSummary,
    SkippedTask,
    TaskDefinition,
    TaskResult,
)
from ..path_utils import (
    DEFAULT_ARTIFACTS_DIR_TEMPLATE,
    DEFAULT_LOGGING_DIR_TEMPLATE,
    TASK_JSON_FILENAME,
    format_task_log_id,
    write_text_atomic,
)
from ..pricing import unpriced_models
from ..run_record import eval_result_to_task_dict
from ..streaming.callbacks import StreamCallback
from ..utils import get_version_info, looks_like_version
from .config import BatchRunConfig, resolve_preservation_mode


logger = logging.getLogger(__name__)


def _run_models(resolved_tasks: list[ResolvedTask]) -> Iterator[str | None]:
    """Every model id this run pins up front: subject agents and judge criteria.

    A criterion's model is always priced from the rate card (no judge backend
    reports a cost), so it matters more here than the agent's, which only falls
    back to the card on a turn the backend never priced.
    """
    for rt in resolved_tasks:
        yield rt.task.agent.model if rt.task.agent else None
        for criterion in rt.task.success_criteria:
            yield getattr(criterion, "model", None)


def check_pricing_coverage(resolved_tasks: list[ResolvedTask]) -> list[str]:
    """Pre-flight the rate card against the models this run will use.

    The rate card is a static table baked into the installed version, so a model
    released after it has no rate and its tokens book no money. A warning rather
    than a refusal, so a brand-new model stays evaluable the day it ships: cost is
    what degrades, not the evaluation. What the run actually lost is counted after
    the fact by ``RunSummary.tasks_cost_incomplete``.

    Only models pinned in the task YAML are visible here; one deferred to the route
    resolves inside the agent and can't be pre-flighted.

    Returns:
        The sorted, de-duplicated unpriced model ids (empty when all are priced).
    """
    missing = unpriced_models(_run_models(resolved_tasks))
    if not missing:
        return []
    logger.warning(
        "No pricing rate for %s. Turns the agent's own backend prices are unaffected, but any "
        + "judge call, timed-out turn or killed partial will book its tokens with no cost, so "
        + "run-level totals will understate the bill (RunSummary.cost_complete reports false). "
        + "Add the rate to coder_eval.pricing or register it from a plugin via register_pricing().",
        ", ".join(repr(m) for m in missing),
    )
    return missing


async def run_batch(
    resolved_tasks: list[ResolvedTask],
    config: BatchRunConfig,
    on_task_complete: Callable[[TaskResult], None] | None = None,
    on_batch_start: Callable[[int], None] | None = None,
    stream_callback_factory: Callable[[str], StreamCallback] | None = None,
    skipped_tasks: list[SkippedTask] | None = None,
    prior_results: list[TaskResult] | None = None,
    prior_resolved: list[ResolvedTask] | None = None,
) -> tuple[RunSummary, list[TaskResult]]:
    """Run resolved tasks in batch with optional parallelism.

    Tasks must be fully resolved (all config layers applied, tag filtering done).
    This function is a pure executor — no configuration or loading logic.

    Args:
        resolved_tasks: List of fully-resolved tasks from resolve_all_tasks.
        config: Batch configuration (max_parallel, preservation_mode, run_dir).
        on_task_complete: Optional callback invoked after each task finishes.
        on_batch_start: Optional callback invoked with the final task count.
        stream_callback_factory: Optional factory for streaming callbacks.
        skipped_tasks: Task YAMLs that failed to load upstream and should be
            recorded in the run summary (informational; they don't run).
        prior_results: Already-complete TaskResults (loaded from disk on
            --resume) to fold into run.json so the summary covers the whole
            run, not just this batch. These are not re-executed.
        prior_resolved: ResolvedTasks matching prior_results — used only to
            populate tags/source-path in the summary's per-task entries.

    Returns:
        Tuple of (RunSummary, list[TaskResult]) — results cover this batch
        plus any prior_results.
    """
    from ..orchestrator import Orchestrator

    start_time = datetime.now()

    if config.workspace_dir is not None:
        if len(resolved_tasks) != 1:
            raise ValueError(
                f"--workspace-dir requires exactly one resolved task; got {len(resolved_tasks)}. "
                + "It names a single in-place directory every task would otherwise collide on."
            )
        (_workspace_dir_task,) = resolved_tasks
        if _workspace_dir_task.task.sandbox.driver == "docker":
            raise ValueError(
                "--workspace-dir is not for sandbox.driver: docker tasks -- the docker driver already "
                + "aligns automatically via sandbox.docker.working_dir (see DockerRunner)."
            )

    if config.artifacts_dir_template != DEFAULT_ARTIFACTS_DIR_TEMPLATE and any(
        rt.task.sandbox.driver == "docker" for rt in resolved_tasks
    ):
        raise ValueError(
            "--artifacts-dir is not for sandbox.driver: docker tasks -- the in-container Orchestrator "
            + "has no way to receive it (see models/container_context.py); the container's own WORKDIR "
            + "is always what gets captured back."
        )

    if config.logging_dir_template != DEFAULT_LOGGING_DIR_TEMPLATE and any(
        rt.task.sandbox.driver == "docker" for rt in resolved_tasks
    ):
        raise ValueError(
            "--logging-dir is not for sandbox.driver: docker tasks -- the container's artifacts land under "
            + "the resolved logging dir (DockerRunner mounts it as the container's /work/output), so "
            + "clear_rerun_artifacts and --artifacts-dir's default template -- both anchored on config.run_dir "
            + "-- would target a different directory than the one the container actually wrote to."
        )

    if len(resolved_tasks) > 1:
        for flag, resolver in (
            ("--logging-dir", config.resolve_logging_dir),
            ("--artifacts-dir", config.resolve_artifacts_dir),
        ):
            resolved_dirs = [resolver(rt.variant_id, rt.task.task_id, rt.replicate_index) for rt in resolved_tasks]
            if len(set(resolved_dirs)) != len(resolved_dirs):
                raise ValueError(
                    f"{flag}'s template resolves two or more of this run's {len(resolved_tasks)} tasks to "
                    + "the same directory, so they would overwrite each other's task.json/artifacts. Use "
                    + "${variant}/${task}/${repeat} to keep multiple tasks apart."
                )

    check_pricing_coverage(resolved_tasks)

    if on_batch_start is not None:
        on_batch_start(len(resolved_tasks))

    semaphore = asyncio.Semaphore(config.max_parallel)
    # Tags/paths cover both freshly-run and resumed-prior tasks so every entry
    # in run.json carries its metadata.
    metadata_tasks = [*resolved_tasks, *(prior_resolved or [])]
    task_tags: dict[str, list[str]] = {rt.task.task_id: rt.task.tags for rt in metadata_tasks}
    task_paths: dict[str, str] = {rt.task.task_id: str(rt.task_file) for rt in metadata_tasks}

    async def run_single(rt: ResolvedTask) -> TaskResult:
        """Run a single resolved task with semaphore for concurrency control."""
        stream_label = format_task_log_id(rt.variant_id, rt.task.task_id, rt.replicate_index)
        task_callback = stream_callback_factory(stream_label) if stream_callback_factory else None
        async with semaphore:
            try:
                # Rationale: .claude/notes/persistence.md § A flat run_dir needs no special case in run_batch
                effective_run_dir = rt.run_dir
                effective_run_dir.mkdir(parents=True, exist_ok=True)  # noqa: CE002 — mkdir on local FS is nanoseconds
                sandbox_cfg = rt.task.sandbox
                # HERE, where the original driver is still visible: the
                # in-container orchestrator sees it forced to tempdir.
                driver = sandbox_cfg.driver if sandbox_cfg is not None else "tempdir"
                if sandbox_cfg is not None and driver != "docker" and sandbox_cfg.docker.network == "llm_only":
                    raise ValueError(
                        f"sandbox.docker.network: llm_only needs sandbox.driver: docker, not {driver!r}; "
                        + "without the container the agent would get the full host network. "
                        + "Set driver: docker or pass --driver docker."
                    )
                env_error = rt.task.agent.host_env_error(os.environ) if rt.task.agent is not None else None
                if env_error is not None:
                    raise AgentConfigError(env_error)
                preservation_mode = resolve_preservation_mode(config.preservation_mode, driver)
                # DIRECT_WRITE on a non-docker host re-opens the parent-dir
                # node_modules contamination MOVE_ON_WRITE exists to prevent
                # (MST-9795).
                if config.preservation_mode == PreservationMode.DIRECT_WRITE and driver != "docker":
                    logger.warning(
                        "DIRECT_WRITE on driver=%s runs the sandbox under run_dir; parent-dir "
                        + "node_modules can contaminate Node tool resolution (MST-9795).",
                        driver,
                    )
                if sandbox_cfg is not None and sandbox_cfg.driver in ("docker", "floo"):
                    # One container / Floo sandbox per task; its NDJSON stream
                    # events are forwarded to the host callback so --stream
                    # renders identically to the in-process path.
                    if sandbox_cfg.driver == "floo":
                        from ..isolation.floo_runner import FlooRunner as _IsolatedRunner
                    else:
                        from ..isolation.docker_runner import DockerRunner as _IsolatedRunner

                    result = await _IsolatedRunner(
                        rt,
                        preservation_mode=preservation_mode,
                        stream_callback=task_callback,
                        verbose=config.verbose,
                        grade=config.grade,
                    ).run()
                    # The in-container finalize cannot emit telemetry (the
                    # connection-string env vars aren't forwarded), so the host
                    # emits Task.End here.
                    from ..orchestrator import build_task_event
                    from ..telemetry import track_event

                    name, props = build_task_event(result, driver=sandbox_cfg.driver, variant_id=rt.variant_id)
                    track_event(name, props)
                else:
                    orchestrator = Orchestrator(
                        task=rt.task,
                        run_dir=effective_run_dir,
                        preservation_mode=preservation_mode,
                        task_file=rt.task_file,
                        stream_callback=task_callback,
                        variant_id=rt.variant_id,
                        source_yaml=rt.source_yaml,
                        config_lineage=rt.config_lineage,
                        replicate_index=rt.replicate_index,
                        grade=config.grade,
                        workspace_dir=config.workspace_dir,
                        artifacts_dir=config.resolve_artifacts_dir(rt.variant_id, rt.task.task_id, rt.replicate_index),
                    )
                    result = await orchestrator.run()
                tr = TaskResult(
                    task_id=rt.task.task_id,
                    variant_id=rt.variant_id,
                    result=result,
                    duration=result.duration_seconds,
                    suite_id=rt.task.suite_id,
                    row_id=rt.task.row_id,
                    replicate_index=rt.replicate_index,
                )
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:
                agent = rt.task.agent
                tr = _create_error_task_result(
                    rt.task_file,
                    exc,
                    task_id=rt.task.task_id,
                    agent_type=agent.type if agent is not None and agent.type else AgentKind.UNKNOWN,
                    variant_id=rt.variant_id,
                    suite_id=rt.task.suite_id,
                    row_id=rt.task.row_id,
                    replicate_index=rt.replicate_index,
                )
            _safe_notify(on_task_complete, tr)
            return tr

    coroutines = [run_single(rt) for rt in resolved_tasks]
    results: list[TaskResult | BaseException] = await asyncio.gather(*coroutines, return_exceptions=True)

    # Re-raise fatal exceptions before processing results
    for result in results:
        if isinstance(result, (KeyboardInterrupt, SystemExit)):
            raise result

    processed: list[TaskResult] = []
    for i, result in enumerate(results):
        if isinstance(result, BaseException):
            rt = resolved_tasks[i]
            processed.append(
                _create_error_task_result(
                    rt.task_file,
                    result,
                    task_id=rt.task.task_id,
                    variant_id=rt.variant_id,
                    suite_id=rt.task.suite_id,
                    row_id=rt.task.row_id,
                    replicate_index=rt.replicate_index,
                )
            )
        else:
            processed.append(result)

    end_time = datetime.now()
    # Fold in any already-complete results (--resume) so run.json and all
    # downstream reports describe the whole run, not just this batch.
    all_results = [*(prior_results or []), *processed]
    summary = _generate_run_summary(
        config.run_dir,
        all_results,
        start_time,
        end_time,
        task_tags,
        task_paths=task_paths,
        max_parallel=config.max_parallel,
        skipped_tasks=skipped_tasks or [],
    )
    return summary, all_results


def _safe_notify(callback: Callable[[TaskResult], None] | None, result: TaskResult) -> None:
    """Invoke a progress callback, swallowing any exceptions so UI failures never affect task outcomes."""
    if callback is None:
        return
    try:
        callback(result)
    except Exception:
        logger.warning("Progress callback failed (ignored)", exc_info=True)


def _create_error_task_result(
    task_file: Path,
    error: BaseException,
    *,
    task_id: str | None = None,
    agent_type: str = AgentKind.UNKNOWN,
    variant_id: str,
    suite_id: str | None = None,
    row_id: str | None = None,
    replicate_index: int = 0,
) -> TaskResult:
    """Create a TaskResult for a failed task.

    An ``AgentConfigError`` (a pre-dispatch refusal) is recorded as an execution ERROR
    with its ``agent_config_error`` category, not as a task-load failure.

    Args:
        task_file: Path to task file that failed.
        error: Exception that was raised.
        task_id: Explicit task ID; falls back to task_file.stem when unavailable.
        agent_type: The task's agent kind, when the task loaded.
        variant_id: Experiment variant ID.
        suite_id: Parent suite id (dataset expansion).
        row_id: Row id within the suite.
        replicate_index: Replicate index from ResolvedTask.

    Returns:
        TaskResult with error information.
    """
    error_type = type(error).__name__
    # An environment/setup failure, recorded as BUILD_FAILED rather than generic
    # ERROR. The import is lazy so the non-docker path never imports the runner.
    from ..isolation.docker_runner import DockerBuildError

    is_build_failure = isinstance(error, DockerBuildError)
    status = FinalStatus.BUILD_FAILED if is_build_failure else FinalStatus.ERROR
    resolved_task_id = task_id if task_id is not None else task_file.stem
    error_details: dict[str, Any] | None = None
    if is_build_failure:
        description = "Docker image build failed"
    elif isinstance(error, AgentConfigError):
        description = f"Agent config refused before dispatch: {error_type}"
        error_details = create_error_context(
            error=error,
            task_id=resolved_task_id,
            attempt=1,
            component="orchestration.dispatch",
            agent_name=agent_type,
        )
    else:
        description = f"Failed to load task from {task_file}: {error_type}"
    error_result = EvaluationResult(
        task_id=resolved_task_id,
        task_description=description,
        variant_id=variant_id,
        agent_type=agent_type,
        started_at=datetime.now(),
        final_status=status,
        error_phase="execution" if error_details is not None else None,
        error_details=error_details,
        error_message=str(error),
        iteration_count=0,
        environment_info={},
    )
    return TaskResult(
        task_id=error_result.task_id,
        variant_id=error_result.variant_id,
        result=error_result,
        duration=0.0,
        suite_id=suite_id,
        row_id=row_id,
        replicate_index=replicate_index,
    )


class ResumePartition(NamedTuple):
    """How ``--resume`` splits a run's tasks over what each one still needs."""

    to_run: list[ResolvedTask]
    """Never finished executing — re-run from scratch."""

    to_grade: list[ResolvedTask]
    """Executed but never scored. Needs criteria, NOT another agent run."""

    prior_results: list[TaskResult]
    """Genuinely finished — reloaded so run.json covers the whole suite."""

    prior_resolved: list[ResolvedTask]
    """The ResolvedTask for each entry of prior_results, same order."""


def _owes_a_grade(result: EvaluationResult) -> bool:
    """Whether a finalized row is eligible for grading-only resume.

    An ERROR with ``error_phase="grading"`` always qualifies, even with a score
    or partial criteria. Otherwise, a score or criteria vector means grading is
    complete.

    An unscored NOT_GRADED row qualifies regardless of iteration count. Other
    unscored rows qualify only after execution began; synthetic startup failures
    with no iterations do not.

    Rationale: .claude/notes/orchestration.md § `--resume` is command-relative
    """
    if result.final_status is FinalStatus.ERROR and result.error_phase == "grading":
        return True
    if result.weighted_score is not None or result.success_criteria_results:
        return False
    return result.final_status is FinalStatus.NOT_GRADED or result.iteration_count > 0


def partition_for_resume(resolved_tasks: list[ResolvedTask], *, grade: bool = True) -> ResumePartition:
    """Split resolved tasks over what ``--resume`` still owes each one.

    A parseable task.json with a final_status records a finalized task attempt.
    Missing or unreadable records, or records without a status, re-run.

    Under ``grade=True``, executed-but-unscored rows and grading-phase ERROR
    rows go to ``to_grade``. Grading-phase ERROR qualifies even with a score or
    partial criteria. The caller grades the saved trajectory without replaying
    the agent. Other rows with a verdict stay complete under both commands.

    Rationale: .claude/notes/orchestration.md § `--resume` is command-relative

    Args:
        resolved_tasks: Fully-resolved tasks for the whole run.
        grade: Whether the resuming command grades (``run``) or not (``execute``).

    Returns:
        The four-way :class:`ResumePartition`.
    """
    to_run: list[ResolvedTask] = []
    to_grade: list[ResolvedTask] = []
    prior_results: list[TaskResult] = []
    prior_resolved: list[ResolvedTask] = []
    for rt in resolved_tasks:
        tr = _load_completed_result(rt)
        if tr is None:
            to_run.append(rt)
        elif grade and _owes_a_grade(tr.result):
            to_grade.append(rt)
        else:
            prior_results.append(tr)
            prior_resolved.append(rt)
    return ResumePartition(to_run, to_grade, prior_results, prior_resolved)


def clear_rerun_artifacts(to_run: list[ResolvedTask], *, config: BatchRunConfig) -> int:
    """Remove stale artifacts dirs for tasks about to re-run under --resume.

    ``config`` supplies ``resolve_artifacts_dir``, so this clears the SAME path the
    run will write to even when ``artifacts_dir_template`` was overridden.

    A task in ``to_run`` is non-finalized (``partition_for_resume`` excluded every
    finalized task), so it re-executes from scratch and any leftover artifacts are
    unwanted. Only DIRECT_WRITE writes into ``artifacts/<task_id>`` live (a container
    killed mid-run leaves partial files there); MOVE_ON_WRITE/NONE only create it at
    finalize, which a non-finalized task never reached — so a pre-existing dir here is
    always a stale DIRECT_WRITE partial. Clearing it prevents stale files from
    satisfying file-based criteria and skewing the resumed task's score. Host-side, so
    it covers both the docker bind-mount and the tempdir path. Returns the count cleared.
    """
    cleared = 0
    for rt in to_run:
        # Through the config chokepoint, NOT a hand-built run_dir/artifacts/<task_id>:
        # an overridden template puts artifacts somewhere else entirely, and clearing
        # the wrong path would leave a partial run's output in place for a file-based
        # criterion to pass on.
        artifacts = config.resolve_artifacts_dir(rt.variant_id, rt.task.task_id, rt.replicate_index)
        if artifacts.exists():
            shutil.rmtree(artifacts, ignore_errors=True)
            cleared += 1
    return cleared


def _load_completed_result(rt: ResolvedTask) -> TaskResult | None:
    """Reconstruct a TaskResult from a finalized task.json, or None if absent/incomplete."""
    report_path = rt.run_dir / TASK_JSON_FILENAME
    try:
        text = report_path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        result = EvaluationResult.model_validate_json(text)
    except ValueError:
        # Malformed JSON or schema mismatch (pydantic ValidationError subclasses
        # ValueError) → treat as not-yet-complete so the task re-runs.
        return None
    if not result.final_status:
        return None
    return TaskResult(
        task_id=rt.task.task_id,
        variant_id=rt.variant_id,
        result=result,
        duration=result.duration_seconds or 0.0,
        suite_id=rt.task.suite_id,
        row_id=rt.task.row_id,
        replicate_index=rt.replicate_index,
    )


def recover_task_results(run_dir: Path) -> list[TaskResult]:
    """Reconstruct ``TaskResult``s from every finalized ``task.json`` under ``run_dir``.

    The disk half of the run-summary seam. A file that is missing, unparseable or
    carries no ``final_status`` is skipped as not-yet-finalized. ``replicate_index``
    is recovered from the ``<variant_id>/<task_id>/<NN>/`` layout; ``suite_id`` and
    ``row_id`` are not stored in ``task.json`` and stay ``None``.

    Sorted by ``(variant_id, task_id, replicate_index)`` so the rebuilt ``run.json``
    ordering is deterministic rather than filesystem-walk order.

    A ``task.json`` under a NESTED run dir — a subdirectory carrying its own
    ``run.json`` — belongs to that sub-run and is excluded, so a parent summary
    never absorbs a nested suite's tasks.
    """
    nested_roots = [p.parent for p in run_dir.rglob("run.json") if p.parent != run_dir]
    recovered: list[TaskResult] = []
    for task_json in run_dir.rglob(TASK_JSON_FILENAME):
        if any(root in task_json.parents for root in nested_roots):
            continue  # belongs to a nested sub-run (its own run.json), not this one
        try:
            result = EvaluationResult.model_validate_json(task_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # Skip so one corrupt file cannot abort the rebuild, but WARN:
            # silently dropping it shrinks tasks_run with no signal.
            logger.warning("skipping unreadable/malformed task.json %s: %s", task_json, exc)
            continue
        if not result.final_status:
            # Written but incomplete (no terminal status) → skip, same as --resume.
            continue
        # The leaf dir is the zero-padded replicate index (build_task_run_dir);
        # tolerate non-standard layouts by falling back to replicate 0.
        leaf = task_json.parent.name
        replicate_index = int(leaf) if leaf.isdigit() else 0
        recovered.append(
            TaskResult(
                task_id=result.task_id,
                variant_id=result.variant_id,
                result=result,
                duration=result.duration_seconds or 0.0,
                replicate_index=replicate_index,
            )
        )
    recovered.sort(key=lambda r: (r.variant_id, r.task_id, r.replicate_index))
    return recovered


# --- resume config fingerprint ------------------------------------------------
# The per-task path key does NOT encode result-affecting run config, so --resume
# would otherwise fold results produced under a DIFFERENT config into the new run.
# The config is stamped on every run and a differing resume WARNS rather than
# refuses, so the mixed-config run.json is surfaced rather than silent.
RESUME_FINGERPRINT_FILE = "resume_fingerprint.json"


def compute_run_fingerprint(
    config: BatchRunConfig,
    experiment_id: str,
    backend: str,
    bedrock_model: str | None,
) -> dict[str, object]:
    """Snapshot the run config for the --resume drift warning.

    Dumps the whole config plus the model-selection context that lives outside it.
    Best-effort and informational only — any difference on resume produces a
    warning (resume always proceeds), so this is intentionally not exhaustive about
    which keys are "result-affecting". A benign diff (e.g. --max-parallel) just
    warns harmlessly. mode="json" yields JSON-comparable scalars that match what is
    written to / read back from disk.
    """
    return config.model_dump(mode="json") | {
        "experiment_id": experiment_id,
        "backend": backend,
        "bedrock_model": bedrock_model,
    }


def write_run_fingerprint(run_dir: Path, fingerprint: dict[str, object]) -> None:
    """Stamp the run config at the run root for a future --resume to validate against."""
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / RESUME_FINGERPRINT_FILE).write_text(json.dumps(fingerprint, indent=2, sort_keys=True), encoding="utf-8")


def read_run_fingerprint(run_dir: Path) -> dict[str, object] | None:
    """Load a prior run's config stamp, or None if absent/unreadable (e.g. a pre-feature run).

    A stamp that parses to a non-object (a bare number/string/list from external
    corruption) is folded into the tolerated missing-stamp path rather than reaching
    fingerprint_diff, where a non-dict would raise TypeError or silently no-op the guard.
    """
    try:
        data = json.loads((run_dir / RESUME_FINGERPRINT_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


# `grade` is excluded: `execute` then `run --resume` is a SUPPORTED flow, and the
# warning's text is actively wrong for it — those rows ARE re-graded.
_FINGERPRINT_DIFF_EXEMPT = frozenset({"grade"})


def fingerprint_diff(prior: dict[str, object], current: dict[str, object]) -> dict[str, tuple[object, object]]:
    """Keys present in BOTH stamps that disagree, as ``{key: (prior, current)}``.

    Only keys present in ``prior`` are compared, so adding fingerprint fields in a
    later version never false-flags a resume of an older run.
    """
    return {
        k: (prior[k], current[k])
        for k in current
        if k in prior and prior[k] != current[k] and k not in _FINGERPRINT_DIFF_EXEMPT
    }


def _override_uip_versions_from_tasks(version_info: dict[str, Any], task_results: list[TaskResult]) -> None:
    """Replace host-captured uip versions with the per-task (container) truth.

    ``cli_version`` and ``tool_plugins`` in ``version_info`` were resolved on
    the machine running this process; the tasks ran inside containers that
    auto-install the latest alpha tool plugins on first use, so only the
    per-task ``environment_info`` (captured in-container, post-task) describes
    what actually executed. Mutates ``version_info`` in place: each key is
    overridden by the consensus across tasks; when tasks disagree (e.g. an
    alpha published mid-run) the sorted distinct versions are joined with
    ``" | "`` and a warning is logged. Host values are kept only when no task
    reported one — for ``cli_version`` that means no value besides ``""`` /
    ``"unknown"``, and for ``tool_plugins`` no non-empty plugin entry at all
    (legacy results, or every task errored before env capture).
    """
    # Defence-in-depth alongside the chokepoint fix: filter to version-shaped
    # strings so junk already on disk cannot leak in on --resume.
    cli_versions = sorted(
        {
            v
            for r in task_results
            if (env := r.result.environment_info) and looks_like_version(v := env.get("cli_version"))
        }
    )
    if cli_versions:
        if len(cli_versions) > 1:
            logger.warning("cli_version drifted across task containers: %s", cli_versions)
        version_info["cli_version"] = " | ".join(cli_versions)

    plugin_versions: dict[str, set[str]] = {}
    for r in task_results:
        plugins = (r.result.environment_info or {}).get("tool_plugins")
        if not isinstance(plugins, dict):
            continue
        for name, plugin_version in plugins.items():
            if isinstance(plugin_version, str) and plugin_version:
                plugin_versions.setdefault(name, set()).add(plugin_version)
    # Gate on COLLECTED entries: an all-empty consensus must not stomp the host
    # fallback.
    if plugin_versions:
        drifted = {name: sorted(versions) for name, versions in plugin_versions.items() if len(versions) > 1}
        if drifted:
            logger.warning("tool_plugins drifted across task containers: %s", drifted)
        version_info["tool_plugins"] = {
            name: " | ".join(sorted(versions)) for name, versions in sorted(plugin_versions.items())
        }


def _generate_run_summary(
    run_dir: Path,
    task_results: list[TaskResult],
    start_time: datetime,
    end_time: datetime,
    task_tags: dict[str, list[str]] | None = None,
    *,
    task_paths: dict[str, str] | None = None,
    max_parallel: int = 1,
    skipped_tasks: list[SkippedTask] | None = None,
) -> RunSummary:
    """Generate run-level summary from batch results.

    Args:
        run_dir: Run directory path.
        task_results: List of typed task results.
        start_time: Batch start time.
        end_time: Batch end time.
        task_tags: Optional mapping of task_id -> tags.
        task_paths: Optional mapping of task_id -> source YAML path (string).
        skipped_tasks: Task YAMLs that failed to load upstream.

    Returns:
        RunSummary with aggregated statistics.
    """
    summary = build_run_summary(
        run_dir.name,
        task_results,
        start_time,
        end_time,
        task_tags,
        task_paths=task_paths,
        max_parallel=max_parallel,
        skipped_tasks=skipped_tasks,
    )
    write_run_summary(summary, run_dir)
    return summary


def build_run_summary(
    run_id: str,
    task_results: list[TaskResult],
    start_time: datetime,
    end_time: datetime,
    task_tags: dict[str, list[str]] | None = None,
    *,
    task_paths: dict[str, str] | None = None,
    max_parallel: int = 1,
    skipped_tasks: list[SkippedTask] | None = None,
) -> RunSummary:
    """Aggregate task results into a ``RunSummary`` — pure, no disk I/O.

    The run-summary builder, decoupled from execution so a run can be summarised
    from any source of ``TaskResult``s: a live batch (``run_batch``), results
    recovered from finalized ``task.json`` files on disk (``recover_task_results``),
    or a combination of the two (e.g. splicing the slices of a split run). Pairs
    with ``write_run_summary`` for the persist half.

    Status buckets use the canonical ``FinalStatus.category`` mapping and the version
    chip is reconciled from the per-task (in-container) captures, so callers never
    re-implement either — the single source of truth for run-level aggregation.
    """
    statuses = [r.result.final_status for r in task_results]

    version_info = get_version_info()
    # Must describe what the TASKS executed, not this process's host installs:
    # under docker each task's container auto-installs the latest alpha plugins,
    # so the host's tree can differ arbitrarily (#366 recorded host values by
    # mistake). Host values survive only as a fallback.
    _override_uip_versions_from_tasks(version_info, task_results)
    host_coder_eval = version_info.get("coder_eval", "unknown")
    # Without this, framework_version silently mis-attributes the runtime: under
    # docker the agent ran against the image's version, not the host's.
    container_versions = {
        (r.result.environment_info or {}).get("coder_eval") for r in task_results if r.result.environment_info
    }
    container_versions.discard(None)
    container_versions.discard(host_coder_eval)
    if container_versions:
        logger.warning(
            "Container coder_eval %s != host %s; framework_version is host. Per-task versions in task.json.",
            sorted(v for v in container_versions if v),
            host_coder_eval,
        )
    return RunSummary(
        run_id=run_id,
        start_time=start_time,
        end_time=end_time,
        total_duration_seconds=(end_time - start_time).total_seconds(),
        tasks_run=len(task_results),
        tasks_succeeded=sum(1 for s in statuses if s.category == "succeeded"),
        tasks_failed=sum(1 for s in statuses if s.category == "failed"),
        tasks_error=sum(1 for s in statuses if s.category == "error"),
        tasks_not_graded=sum(1 for s in statuses if s.category == "ungraded"),
        tasks_token_budget_exceeded=sum(1 for s in statuses if s == FinalStatus.TOKEN_BUDGET_EXCEEDED),
        tasks_cost_budget_exceeded=sum(1 for s in statuses if s == FinalStatus.COST_BUDGET_EXCEEDED),
        # Verdict evidence: a TIMEOUT lands in `failed` with no criterion having
        # run, so the buckets alone cannot answer this.
        tasks_measured=sum(1 for r in task_results if r.result.weighted_score is not None),
        skipped_tasks=skipped_tasks or [],
        max_parallel=max_parallel,
        task_results=[
            eval_result_to_task_dict(
                r.result,
                variant_id=r.variant_id,
                tags=(task_tags or {}).get(r.task_id, []),
                task_path=(task_paths or {}).get(r.task_id),
                duration_override=r.duration,
                replicate_index=r.replicate_index,
            )
            for r in task_results
        ],
        framework_version=version_info.get("coder_eval", "unknown"),
        environment_info=version_info,
    )


def write_run_summary(summary: RunSummary, run_dir: Path) -> None:
    """Persist a ``RunSummary`` to ``run_dir``: ``run.json`` + the ``run.md`` report.

    The persist half of the run-summary seam (see ``build_run_summary``). ``run.md``
    carries command statistics rendered from the per-task data under ``run_dir``.
    """
    from ..reports import ReportGenerator

    # Create run directory first to eliminate race condition
    run_dir.mkdir(parents=True, exist_ok=True)

    # run.json — run-level summary (distinct from experiment.json from ExperimentReportGenerator)
    # Atomic: an interrupted write would leave a torn run.json, and the next rebuild
    # silently loses the tags, paths and window it carries forward from it.
    write_text_atomic(run_dir / "run.json", summary.model_dump_json(indent=2))

    # run.md — command statistics
    report_md = ReportGenerator.generate_markdown(summary, run_dir=run_dir)
    write_text_atomic(run_dir / "run.md", report_md)


def filter_tasks_by_tags(
    tasks: list[tuple[Path, TaskDefinition]],
    include_tags: set[str] | None = None,
    exclude_tags: set[str] | None = None,
) -> list[tuple[Path, TaskDefinition]]:
    """Filter tasks by tag inclusion/exclusion (OR logic).

    Args:
        tasks: List of (task_file, task_definition) tuples.
        include_tags: If set, only keep tasks matching ANY of these tags.
        exclude_tags: If set, remove tasks matching ANY of these tags.

    Returns:
        Filtered list of (task_file, task_definition) tuples.
    """
    result = tasks
    if include_tags:
        result = [(p, t) for p, t in result if include_tags & set(t.tags)]
        skipped = len(tasks) - len(result)
        if skipped:
            logger.info("Tag filter: included %d/%d tasks (tags: %s)", len(result), len(tasks), ", ".join(include_tags))
    if exclude_tags:
        before = len(result)
        result = [(p, t) for p, t in result if not (exclude_tags & set(t.tags))]
        skipped = before - len(result)
        if skipped:
            logger.info("Tag filter: excluded %d tasks (tags: %s)", skipped, ", ".join(exclude_tags))
    return result
