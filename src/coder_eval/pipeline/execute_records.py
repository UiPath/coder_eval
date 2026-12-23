"""The execution record `execute` folds, and the actual-cost join it applies first.

Apart from `execute.py` because the record names many facts the phase gathers along the way;
`ExecutionFacts` is where they accumulate, and `execution_record` reads nothing else.
"""

from __future__ import annotations

import asyncio
import logging
import platform
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from coder_eval import __version__
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.protocol import BuildError, Environment
from coder_eval.harness.base import Harness
from coder_eval.kernel.errors import JudgeInfrastructureError, execution_error, truncate_log
from coder_eval.pipeline.cost_join import apply_actual_cost, load_cost_records
from coder_eval.pipeline.fold import fold_execution
from coder_eval.pipeline.host_versions import (
    coder_eval_commit,
    harness_packages,
    host_packages,
    judge_packages,
    skills_commit,
)
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Cost, ErrorCategory, FailureBoundary, Outcome, ReplicateKey, Usage
from coder_eval.schema.records.execution import (
    EnvironmentInfo,
    ExecutionError,
    ExecutionRecord,
    PlanRef,
    Versions,
    identity_of,
)
from coder_eval.schema.records.extension import Applied, HarnessInfo, Requested, TrajectoryExtension, extension_of
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.stream import RunnerLine
from coder_eval.schema.settings import Settings


logger = logging.getLogger(__name__)

PIPELINE_COMPONENT = "pipeline"
"""The ``ExecutionError.component`` of a failure the pipeline recorded because no fold could."""


@dataclass
class ExecutionFacts:
    """What the execute phase learned that no runner line carries, filled in as it runs."""

    task_plan: TaskPlan
    run_id: str
    plan_digest: str
    env: Environment
    harness: Harness
    requested: Requested
    nonce: str | None
    log_file: Path
    version: str | None = None
    build: WorkspaceBuild | None = None
    withheld: tuple[str, ...] = ()
    """The credential variables the agent's launch blanks."""


async def joined_cost(
    trajectory: Trajectory, *, run_id: str, key: ReplicateKey, nonce: str | None, settings: Settings
) -> tuple[Trajectory, Cost]:
    """The trajectory and its cost, re-priced from the proxy's log when this execution was tagged.

    The join runs only on a gateway route with a cost log configured. A log that cannot be read,
    a malformed matching row, or a log that credits nothing, leaves the static pricing in place
    (ruff BLE001); a log row that matches no turn marks that pricing incomplete.
    """
    totals = extension_of(trajectory.extra, TrajectoryExtension)
    estimate = totals.cost if totals is not None else Cost()
    if nonce is None or not settings.litellm_cost_log:
        return trajectory, estimate
    try:
        records = await asyncio.to_thread(load_cost_records, settings.litellm_cost_log)
    except OSError:
        logger.exception(
            "the LiteLLM cost log %s could not be read; the static estimate of %s stays", settings.litellm_cost_log, key
        )
        return trajectory, estimate
    try:
        joined, cost, credited = apply_actual_cost(trajectory, run_id=run_id, key=key, nonce=nonce, records=records)
    except ValueError:
        logger.exception("the LiteLLM cost log holds a malformed row for %s; the static estimate stays", key)
        return trajectory, estimate
    if credited == 0:
        logger.info("the LiteLLM cost log credited no turn of %s; the static estimate stays", key)
        return trajectory, estimate.model_copy(update={"complete": estimate.complete and cost.complete})
    return joined, cost


def execution_record(
    lines: Sequence[RunnerLine], facts: ExecutionFacts, *, cost: Cost | None, trajectory: Trajectory | None
) -> ExecutionRecord:
    """``execution.json`` for this replicate, folded from its runner lines and its facts."""
    task_plan, env, build = facts.task_plan, facts.env, facts.build
    task = task_plan.task
    key = task_plan.key
    totals = extension_of(trajectory.extra, TrajectoryExtension) if trajectory is not None else None
    container = env.capabilities.isolation == "container"
    return fold_execution(
        lines,
        identity=identity_of(key, run_id=facts.run_id, task=task, nonce=facts.nonce),
        plan_ref=PlanRef(task_key=key, plan_digest=facts.plan_digest),
        environment=EnvironmentInfo(
            kind="docker" if container else "local",
            isolation=env.capabilities.isolation,
            image=task_plan.image.name if container and task_plan.image is not None else None,
            image_digest=env.image_digest,
            user=env.capabilities.user,
            versions=Versions(
                coder_eval=__version__,
                python=platform.python_version(),
                harness_cli=facts.version,
                git_commit=coder_eval_commit(),
                skills_git_commit=skills_commit(task_plan.staged_plugins),
                packages=host_packages() | harness_packages(facts.harness) | judge_packages(task),
                tool_plugins=build.tool_plugins if build is not None else None,
                installed_tools=dict(build.installed_tools) if build is not None else None,
                image_versions=build.image_versions if build is not None else None,
            ),
        ),
        harness=HarnessInfo(
            kind=facts.harness.kind,
            version=facts.version,
            contract=task_plan.harness.contract,
            requested=facts.requested,
            applied=totals.applied if totals is not None else Applied(),
        ),
        usage=totals.usage if totals is not None else Usage(),
        cost=cost if cost is not None else Cost(),
        log_tail=_log_tail(facts.log_file),
    )


def _log_tail(path: Path) -> str | None:
    """The head and tail of what this replicate logged, or ``None`` when it logged nothing."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return truncate_log(text) if text else None


def failed_execution(task_plan: TaskPlan, *, run_id: str, plan_digest: str, exc: BaseException) -> ExecutionRecord:
    """The record of an execute phase that raised before it could write its own.

    A `BuildError` — an environment that would not start — is ``BUILD_FAILED`` with its own
    boundary; anything else is ``CRASHED`` on the framework, a `JudgeInfrastructureError` (a
    simulator or judge transport the host cannot reach or configure) as ``agent_config_error``.
    No runner line exists to fold, so the record carries only what the plan knows.
    """
    outcome = Outcome.BUILD_FAILED if isinstance(exc, BuildError) else Outcome.CRASHED
    error = execution_error(
        outcome=outcome,
        message=str(exc) or type(exc).__name__,
        kind=ErrorCategory.AGENT_CONFIG_ERROR if isinstance(exc, JudgeInfrastructureError) else None,
        boundary=exc.boundary if isinstance(exc, BuildError) else FailureBoundary.FRAMEWORK,
        component=PIPELINE_COMPONENT,
        exception=exc,
    )
    return _plan_only_record(task_plan, run_id=run_id, plan_digest=plan_digest, outcome=outcome, error=error)


def refused_execution(task_plan: TaskPlan, *, run_id: str, plan_digest: str) -> ExecutionRecord:
    """The record of an entry the plan refused: ``REFUSED``, a ``task_invalid`` error whose message
    is the entry's ``load_error``, and no traceback. Nothing ran, so it records no version.

    Raises:
        ValueError: the entry resolved, so it has no ``load_error``.
    """
    if task_plan.load_error is None:
        raise ValueError(f"{task_plan.key} resolved; only an entry the plan refused has a refused record")
    error = execution_error(outcome=Outcome.REFUSED, message=task_plan.load_error, component=PIPELINE_COMPONENT)
    return _plan_only_record(task_plan, run_id=run_id, plan_digest=plan_digest, outcome=Outcome.REFUSED, error=error)


def _plan_only_record(
    task_plan: TaskPlan, *, run_id: str, plan_digest: str, outcome: Outcome, error: ExecutionError
) -> ExecutionRecord:
    """An execution record with no runner line behind it: what the plan knows, ``outcome`` and ``error``."""
    key = task_plan.key
    docker = task_plan.driver == "docker"
    return ExecutionRecord(
        identity=identity_of(key, run_id=run_id, task=task_plan.task),
        plan_ref=PlanRef(task_key=key, plan_digest=plan_digest),
        outcome=outcome,
        error=error,
        environment=EnvironmentInfo(kind="docker" if docker else "local", isolation="container" if docker else "none"),
        harness=HarnessInfo(kind=task_plan.harness.kind, contract=task_plan.harness.contract),
    )
