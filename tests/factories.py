"""Builders for the record shapes the contract tests exercise.

Each helper returns the smallest valid instance and takes overrides, so a test names only the
field it is about.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from coder_eval.env.protocol import EnvSpec
from coder_eval.resolve.plan import harness_class_of
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.sandbox import SandboxConfig, SandboxDriverName
from coder_eval.schema.inputs.task import ReferenceSource, TaskDefinition
from coder_eval.schema.records.atif import (
    AtifAgent,
    ContentPart,
    Observation,
    ObservationResult,
    Step,
    ToolCall,
    Trajectory,
)
from coder_eval.schema.records.common import Cost, Measured, Outcome, ReplicateKey, Timing, Usage
from coder_eval.schema.records.execution import EnvironmentInfo, ExecutionRecord, Identity, PlanRef
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    HarnessInfo,
    HarnessRef,
    ObservationExtension,
    SimulatorInfo,
    ToolCallExtension,
    TrajectoryExtension,
    TurnEntry,
    UserStepExtension,
    with_extension,
)
from coder_eval.schema.records.grade import CriterionResult, Gate, Grade, Grader
from coder_eval.schema.records.plan import Plan, TaskPlan


T0 = datetime(2026, 3, 1, 10, 0, 0)  # noqa: DTZ001 — naive UTC, the one stamp basis

KEY = ReplicateKey(variant_id="default", task_id="smoke", replicate=0)


def task(**overrides: Any) -> TaskDefinition:
    """A resolved task with one file check; ``overrides`` replace its fields."""
    defaults: dict[str, Any] = {
        "task_id": "smoke",
        "description": "d",
        "initial_prompt": "go",
        "success_criteria": [{"type": "file_exists", "description": "c", "path": "out.txt"}],
    }
    return TaskDefinition(**(defaults | overrides))


def hooked_judge_agent(script: str) -> dict[str, Any]:
    """An agent judge's ``agent:`` block whose hook runs ``script`` before each tool call."""
    hook = {"matcher": "*", "hooks": [{"type": "command", "command": f'python3 "{script}" || exit 2'}]}
    return {"type": "claude-code", "claude_settings": {"hooks": {"PreToolUse": [hook]}}}


def class_contract(task: TaskDefinition) -> HarnessContract | None:
    """The class constant of the task's registered kind; ``None`` for no kind or an unregistered one."""
    harness_cls = harness_class_of(task)
    return harness_cls.contract if harness_cls is not None else None


def env_spec(tmp_path: Path, **overrides: Any) -> EnvSpec:
    """An `EnvSpec` over ``tmp_path/workspace`` on the default sandbox; ``overrides`` replace its fields."""
    defaults: dict[str, Any] = {
        "workspace": tmp_path / "workspace",
        "preservation": PreservationMode.NONE,
        "sandbox": SandboxConfig(),
        "task_id": "t",
        "capture_ignore": frozenset(),
        "environ": {},
    }
    return EnvSpec(**(defaults | overrides))


def score_of(result: CriterionResult) -> float:
    """The measured score of ``result``; any other score fails the test."""
    assert isinstance(result.score, Measured), f"expected a measurement, got {result.score!r}"
    return result.score.value


def task_plan(**overrides: Any) -> TaskPlan:
    defaults: dict[str, Any] = {
        "key": KEY,
        "load_error": "no task was loaded",
        "harness": HarnessRef(kind="claude-code", version="2.1.0"),
        "preservation": "NONE",
    }
    return TaskPlan(**(defaults | overrides))


def reaching_entry(tmp_path: Path, replicate: int = 0) -> TaskPlan:
    """An entry of task ``smoke`` whose `run_command` runs a reference script that puts the reference's
    parent on sys.path."""
    script = tmp_path / "ref" / "check.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "ROOT = Path(__file__).resolve().parent.parent\nsys.path.insert(0, str(ROOT))\n", encoding="utf-8"
    )
    reaching = task(
        success_criteria=[{"type": "run_command", "description": "c", "command": "python3 $REFERENCE_DIR/check.py"}],
        reference=ReferenceSource(directory="ref"),
    )
    return task_plan(
        key=ReplicateKey(variant_id="default", task_id="smoke", replicate=replicate),
        load_error=None,
        task=reaching,
        source_file=str(tmp_path / "task.yaml"),
    )


def with_driver(entry: TaskPlan, driver: SandboxDriverName) -> TaskPlan:
    """``entry`` whose task runs under ``driver``: the plan entry reads its driver off the task."""
    assert entry.task is not None
    sandbox = entry.task.sandbox.model_copy(update={"driver": driver})
    return entry.model_copy(update={"task": entry.task.model_copy(update={"sandbox": sandbox})})


def plan(**overrides: Any) -> Plan:
    defaults: dict[str, Any] = {
        "run_id": "2026-03-01_10-00-00",
        "created_at": T0,
        "experiment_id": "default",
        "tasks": [task_plan()],
    }
    return Plan(**(defaults | overrides))


def execution(**overrides: Any) -> ExecutionRecord:
    defaults: dict[str, Any] = {
        "identity": Identity(run_id="2026-03-01_10-00-00", task_id="smoke", variant_id="default", replicate=0),
        "plan_ref": PlanRef(task_key=KEY, plan_digest="0" * 64),
        "outcome": Outcome.COMPLETED,
        "environment": EnvironmentInfo(kind="local", isolation="none"),
        "harness": HarnessInfo(kind="claude-code", version="2.1.0"),
    }
    return ExecutionRecord(**(defaults | overrides))


def grade(**overrides: Any) -> Grade:
    defaults: dict[str, Any] = {
        "graded_at": T0,
        "grader": Grader(where="host", trigger="run", workspace="path"),
        "weighted_score": Measured(value=1.0),
        "gate": Gate(kind="all", passed=True, threshold=1.0),
        "verdict": "PASS",
    }
    return Grade(**(defaults | overrides))


def agent_step(step_id: int, turn: int, *, message: str = "working", attempt: int = 1, **extension: Any) -> Step:
    return Step(
        step_id=step_id,
        source="agent",
        message=message,
        extra=with_extension(None, AgentStepExtension(turn=turn, attempt=attempt, **extension)),
    )


def user_step(
    step_id: int, turn: int, *, message: str = "do the thing", attempt: int = 1, simulator: SimulatorInfo | None = None
) -> Step:
    return Step(
        step_id=step_id,
        source="user",
        message=message,
        extra=with_extension(None, UserStepExtension(turn=turn, attempt=attempt, simulator=simulator)),
    )


def tool_step(
    step_id: int,
    turn: int,
    *,
    tool: str = "Bash",
    call_id: str = "toolu_01",
    duration_ms: float | None = 12.0,
    status: str = "success",
    result: str | list[str] | None = "ok",
    canonical: str | None = "",
    sequence: int = 0,
    attempt: int = 1,
    assistant_turn_index: int | None = None,
    arguments: dict[str, Any] | None = None,
) -> Step:
    return Step(
        step_id=step_id,
        source="agent",
        message="",
        tool_calls=[
            ToolCall(
                tool_call_id=call_id,
                function_name=tool,
                arguments=arguments if arguments is not None else {"command": "ls"},
                extra=with_extension(
                    None,
                    ToolCallExtension(
                        canonical_name=tool if canonical == "" else canonical,
                        native_name=tool,
                        assistant_turn_index=assistant_turn_index,
                        sequence=sequence,
                        issued_at=T0,
                    ),
                ),
            )
        ],
        observation=Observation(
            results=[
                ObservationResult(
                    source_call_id=call_id,
                    content=[ContentPart(type="text", text=part) for part in result]
                    if isinstance(result, list)
                    else result,
                    extra=with_extension(None, ObservationExtension(status=status, duration_ms=duration_ms)),
                )
            ]
        ),
        extra=with_extension(None, AgentStepExtension(turn=turn, attempt=attempt)),
    )


def turn_entry(turn: int = 1, **overrides: Any) -> TurnEntry:
    defaults: dict[str, Any] = {
        "turn": turn,
        "outcome": Outcome.COMPLETED,
        "timing": Timing(head_ms=100.0, generation_ms=200.0, tool_ms=50.0, tail_ms=10.0),
        "harness_reported_turns": 2,
        "assistant_turns": 2,
        "final_reply": "done",
        "duration_ms": 400.0,
    }
    return TurnEntry(**(defaults | overrides))


def trajectory(steps: list[Step] | None = None, **extension: Any) -> Trajectory:
    defaults: dict[str, Any] = {
        "harness": HarnessRef(kind="claude-code", version="2.1.0"),
        "usage": Usage(uncached_input=10, output=5),
        "cost": Cost(usd=0.5, source="rate_card"),
        "turns": [turn_entry()],
    }
    return Trajectory(
        agent=AtifAgent(name="claude-code", version="2.1.0"),
        steps=steps or [user_step(1, 1), agent_step(2, 1)],
        extra=with_extension(None, TrajectoryExtension(**(defaults | extension))),
    )


STOP_REQUESTED = SimulatorInfo(model="sim", stop_requested=True)


def dialog_with_a_stop_only_attempt() -> Trajectory:
    """Two answered turns, then 0.12.7's post-grade stop record: turn 2, attempt 2, no agent step."""
    steps = [
        user_step(1, 1, message="hello"),
        agent_step(2, 1, message="hi"),
        user_step(3, 2, message="echo this"),
        agent_step(4, 2, message="echoed"),
        user_step(5, 2, message="", attempt=2, simulator=STOP_REQUESTED),
    ]
    turns = [
        turn_entry(1, final_reply="hi"),
        turn_entry(2, final_reply="echoed"),
        turn_entry(2, attempt=2, final_reply=None),
    ]
    return trajectory(steps, turns=turns)
