"""The `none` harness runs `tasks/agentless_smoke_test.yaml` through the store.

It runs the pipeline's `execute`, which composes `compile_plan`'s entry, a `RunStore`, a
`LocalEnvironment`, `build_workspace`, a `TurnRunner` whose sink is the store, and
`fold_execution` over the runner's own lines.

The differential gate is the last assertion: a replay of the stored ``stream.jsonl`` equals the
stored trajectory field for field, which is only true while one clock reading per runner event
is latched and shared with the reducer.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from coder_eval.cli.task_files import expand_task_files
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvSpec
from coder_eval.harness.attempt import RunnerBudgets
from coder_eval.harness.launch import requested_of
from coder_eval.harness.runner import TurnRunner
from coder_eval.pipeline.execute import execute, finalize
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import EXECUTION_JSON, PLAN_JSON, STREAM_JSONL, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Executed
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.records.common import Outcome, Usage
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.stream import HarnessLine, RunnerEvent, RunnerLine
from coder_eval.schema.records.views import turn_entries
from coder_eval.schema.settings import Settings
from coder_eval.testing import replay
from coder_eval.testing.conformance import conformance_spec
from coder_eval_none.config import NoneAgentConfig
from coder_eval_none.harness import NoneHarness
from tests.hermetic import hermetic_path
from tests.unit.resolve.conftest import REPO


SMOKE_TASK = "agentless_smoke_test"
RUN_ID = "none-end-to-end"
PROOF = "proof.txt"
SMOKE_FILE = REPO / "tasks" / f"{SMOKE_TASK}.yaml"
SMOKE_PRE_RUN = yaml.safe_load(SMOKE_FILE.read_text(encoding="utf-8"))["pre_run"][0]["command"]


@pytest.fixture(scope="module")
def entry_plan() -> tuple[Plan, TaskPlan]:
    """The compiled plan for the agentless smoke task, and its single replicate."""
    experiment, default_experiment = load_experiments(None, environ={})
    result = compile_plan(
        expand_task_files([SMOKE_FILE]),
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=REPO),
        settings=Settings(anthropic_api_key="test-key"),
        run_id=RUN_ID,
        created_at=datetime(2026, 3, 3, 12, 0, tzinfo=UTC),
    )
    assert isinstance(result, Plan), f"the smoke task must compile: {result}"
    return result, result.tasks[0]


async def test_the_agentless_task_produces_four_records_and_replays_to_the_same_trajectory(
    entry_plan: tuple[Plan, TaskPlan], tmp_path: Path
) -> None:
    plan, entry = entry_plan
    assert entry.task is not None
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    executed = await execute(
        entry,
        session=Session.from_environ({"PATH": hermetic_path()}, settings=Settings(), host_home=tmp_path / "home"),
        store=store,
    )
    try:
        execution, build = executed.execution, executed.build
        assert build is not None
        replicate_dir = store.replicate_dir(entry.key)
        assert sorted(path.name for path in replicate_dir.iterdir()) == sorted(
            [EXECUTION_JSON, STREAM_JSONL, TRAJECTORY_JSON]
        )
        assert (tmp_path / "run" / PLAN_JSON).exists()
        assert isinstance(store.status(entry.key), Executed)
        assert execution.outcome is Outcome.COMPLETED
        assert executed.trajectory is not None
        assert [(e.attempt, e.outcome) for e in turn_entries(executed.trajectory)] == [(1, Outcome.COMPLETED)]
        assert [(result.command, result.exit_code) for result in execution.pre_run] == [(SMOKE_PRE_RUN, 0)]
        assert execution.post_run == [], "the default experiment declares no post_run (ADR 0011)"
        assert (await executed.env.read(f"{build.root}/{PROOF}")).decode().rstrip() == "coder-eval-ran-without-a-coder"

        stored = store.load(entry.key).trajectory
        assert stored is not None
        assert entry.task.agent is not None
        rederived = replay(
            store.stream_path(entry.key),
            NoneHarness(),
            requested=requested_of(entry.task.agent, entry.staged_plugins, model=entry.task.agent.model),
            prompt=entry.task.initial_prompt or "",
        )
        assert rederived.model_dump() == stored.model_dump()
    finally:
        await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())


async def test_lifecycle_returns_empty_turn(tmp_path: Path) -> None:
    """No process, no output, one completed turn.

    The prompt is read and stored as the turn's user step, and nothing else is: the agentless
    kind makes no model call, so the attempt carries no generation, no call and no usage.
    """
    env = LocalEnvironment(
        EnvSpec(
            workspace=tmp_path / "workspace",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id="contract/none",
            capture_ignore=frozenset(),
            environ={},
        )
    )
    await env.start()
    try:
        harness = NoneHarness()
        lines: list[HarnessLine | RunnerLine] = []
        runner = TurnRunner(
            harness,
            env,
            requested=Requested(),
            contract=harness.contract,
            limits=None,
            armed=(),
            stream=lines.append,
            budgets=RunnerBudgets(),
        )
        await runner.open()
        attempted = await runner.run_turn(
            conformance_spec(
                NoneAgentConfig(type="none"),
                workspace_cwd=str(env.workspace_root),
                prompt="this prompt is ignored",
                isolation=env.capabilities.isolation,
            )
        )
        assert attempted.closed is not None
        entry = attempted.closed.entry
        assert (entry.turn, entry.attempt, entry.outcome) == (1, 1, Outcome.COMPLETED)
        assert (entry.agent_output, entry.error, entry.usage) == (None, None, Usage())
        assert [step.source for step in attempted.closed.steps] == ["user"]
        assert [line.event for line in lines if isinstance(line, RunnerEvent)] == [
            "stream_opened",
            "attempt_started",
            "attempt_ended",
        ]
    finally:
        await env.stop()
