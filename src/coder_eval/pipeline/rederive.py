"""Rebuild the derived records from the raw stream: `aggregate --rederive` (arch#record-format-atif-superset and
arch#rule-raw-stream-truth).

`trajectory.json` and `execution.json` are pure functions of `stream.jsonl` plus what the plan
and the stored record name. This replays each stream through its harness's decoder, folds the
runner lines again, re-joins a gateway's actual cost, and writes both records through the store.
A key it cannot replay keeps its records and is counted.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from coder_eval.env.workspace import require_contract, require_task
from coder_eval.harness.registry import registry
from coder_eval.harness.replay import UserTurn, replay
from coder_eval.pipeline.execute_records import PIPELINE_COMPONENT, joined_cost
from coder_eval.pipeline.fold import fold_execution
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Cost
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.extension import TrajectoryExtension, UserStepExtension, extension_of
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.schema.records.views import message_text


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rederived:
    """How many keys were rebuilt, and how many had to keep what they had."""

    rebuilt: int
    skipped: int


async def rederive(store: RunStore, session: Session) -> Rederived:
    """Rebuild every key that has a stream and an execution to take its identity from.

    A key with no readable execution record or no stream is skipped; one whose stream will not
    read, that holds a failure the pipeline recorded, that records no contract, that is a dialog
    with no stored user steps, or whose stream its decoder refuses is logged and skipped.
    """
    rebuilt = skipped = 0
    for task_plan in store.read_plan().tasks:
        key = task_plan.key
        replicate = store.load(key)
        if replicate.execution is None:
            skipped += 1
            continue
        try:
            lines = store.read_stream(key)
        except OSError:
            logger.exception("the stream of %s could not be replayed; its records are kept", key)
            skipped += 1
            continue
        if lines is None:
            skipped += 1
            continue
        if _recorded_not_folded(replicate.execution):
            logger.warning("%s holds a failure the pipeline recorded, not a folded execution; kept", key)
            skipped += 1
            continue
        try:
            trajectory = _replayed(lines, task_plan, replicate.execution, replicate.trajectory)
        except Exception:
            logger.exception("the stream of %s could not be replayed; its records are kept", key)
            skipped += 1
            continue
        if trajectory is None:
            logger.warning("%s is a dialog with no stored user steps to replay it with; kept", key)
            skipped += 1
            continue
        identity = replicate.execution.identity
        trajectory, cost = await joined_cost(
            trajectory, run_id=identity.run_id, key=key, nonce=identity.execution_nonce, settings=session.settings
        )
        store.write_trajectory(key, trajectory)
        store.write_execution(key, _refolded(lines, replicate.execution, trajectory, cost))
        rebuilt += 1
    return Rederived(rebuilt=rebuilt, skipped=skipped)


def _replayed(
    lines: list[HarnessLine | RunnerLine], task_plan: TaskPlan, execution: ExecutionRecord, stored: Trajectory | None
) -> Trajectory | None:
    """The trajectory the stream decodes to; ``None`` for a dialog whose user steps are gone."""
    task, contract = require_task(task_plan), require_contract(task_plan)
    harness = registry()[task_plan.harness.kind]()
    user_turns: list[UserTurn] = []
    if task.simulated:
        if stored is None:
            return None
        user_turns = replay_openers(stored)
    return replay(
        [line.model_dump_json() for line in lines],
        harness,
        contract=contract,
        requested=execution.harness.requested,
        prompt=task.initial_prompt or "",
        user_turns=user_turns,
        trust_reported_cost=execution.identity.execution_nonce is None,
    )


def _refolded(
    lines: list[HarnessLine | RunnerLine], execution: ExecutionRecord, trajectory: Trajectory, cost: Cost
) -> ExecutionRecord:
    """The execution folded again from the stream's runner lines, keeping what no line carries."""
    runner_lines = [line for line in lines if not isinstance(line, HarnessLine)]
    totals = extension_of(trajectory.extra, TrajectoryExtension)
    harness = execution.harness
    if totals is not None:
        harness = harness.model_copy(update={"applied": totals.applied})
    return fold_execution(
        runner_lines,
        identity=execution.identity,
        plan_ref=execution.plan_ref,
        environment=execution.environment,
        harness=harness,
        usage=totals.usage if totals is not None else execution.usage,
        cost=cost,
        log_tail=execution.log_tail,
    )


def replay_openers(stored: Trajectory) -> list[UserTurn]:
    """What opened each turn, read from the stored user steps: the first step filed per turn."""
    turns: dict[int, UserTurn] = {}
    for step in stored.steps:
        user = extension_of(step.extra, UserStepExtension) if step.source == "user" else None
        if user is not None and user.turn not in turns:
            turns[user.turn] = UserTurn(message_text(step.message), user if user.simulator is not None else None)
    return [turns[turn] for turn in sorted(turns)]


def _recorded_not_folded(execution: ExecutionRecord) -> bool:
    """A `failed_execution` or a `refused_execution`: the pipeline wrote it without a fold, so no
    stream line can rebuild it."""
    return execution.error is not None and execution.error.component == PIPELINE_COMPONENT
