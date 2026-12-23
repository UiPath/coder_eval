"""``CoderEvalAgent``: the command it runs in the trial container, and the totals it reads back.

``coder-eval-harbor`` depends on the ``harbor`` package, so these cases subclass the real
``BaseInstalledAgent``. An instance is built without Harbor's ``__init__``, which wants a
trial's directories. The command also names the identity experiment (arch#harbor).
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
from pathlib import Path, PurePosixPath

import pytest


pytest.importorskip("harbor")

from harbor.models.agent.context import AgentContext

from coder_eval.harness.replay import ScriptedClock
from coder_eval.kernel.facts import GenerationEnded
from coder_eval.kernel.reducer import TurnReducer
from coder_eval.schema.inputs.harness_contract import TimingBasis, UsageGranularity
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Outcome, Usage
from coder_eval.schema.records.extension import HarnessRef, Requested
from coder_eval.schema.records.views import trajectory_extension
from coder_eval.spi import AGENT_EXPERIMENT_YAML, AGENT_TASK_YAML
from coder_eval.testing import STAMP
from coder_eval_harbor.agent import CoderEvalAgent


def make_agent(logs_dir: Path) -> CoderEvalAgent:
    agent = object.__new__(CoderEvalAgent)
    agent.logs_dir = logs_dir
    agent.logger = logging.getLogger("test-coder-eval-agent")
    return agent


def write_trajectory(path: Path, final_metrics: dict[str, object] | None) -> None:
    trajectory: dict[str, object] = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "coder-eval", "version": "0.0.0"},
        "steps": [{"step_id": 1, "source": "agent", "message": "did the thing"}],
    }
    if final_metrics is not None:
        trajectory["final_metrics"] = final_metrics
    path.write_text(json.dumps(trajectory), encoding="utf-8")


def reduced_trajectory() -> Trajectory:
    """One priced turn folded by the kernel's reducer, as ``coder-eval execute`` writes it."""
    fold = TurnReducer(
        harness=HarnessRef(kind="claude-code", version="1.0.0"),
        requested=Requested(model="claude-haiku-4-5-20251001"),
        basis=TimingBasis.TURN_CLOCK,
        granularity=UsageGranularity.STEP,
        clock=ScriptedClock(STAMP),
    )
    fold.begin_turn(1, 1, "go")
    fold.apply(GenerationEnded(blocks=(), usage_delta=Usage(uncached_input=1000, output=500)))
    fold.end_turn(Outcome.COMPLETED)
    return fold.snapshot()


class TestRunCommandConstruction:
    async def test_run_shells_out_to_execute_with_workspace_dir_and_run_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = make_agent(tmp_path)
        agent.environment_logs_dir = PurePosixPath("/logs/agent logs")
        captured: dict[str, object] = {}

        async def fake_exec(environment: object, command: str) -> None:
            captured.update(environment=environment, command=command)

        monkeypatch.setattr(agent, "_exec", fake_exec)
        environment = object()
        await agent.run("unused instruction", environment, context=None)  # type: ignore[arg-type]

        assert captured["environment"] is environment
        assert captured["command"] == (
            f"coder-eval execute {AGENT_TASK_YAML} -e {AGENT_EXPERIMENT_YAML} --format harbor "
            + "--run-dir '/logs/agent logs' --workspace-dir \"$(pwd)\""
        )


class TestPopulateContextPostRun:
    def test_fills_cost_and_token_fields_from_trajectory_json(self, tmp_path: Path) -> None:
        metrics = {
            "total_prompt_tokens": 100,
            "total_completion_tokens": 50,
            "total_cached_tokens": 10,
            "total_cost_usd": 0.25,
        }
        write_trajectory(tmp_path / "trajectory.json", metrics)
        context = AgentContext()
        make_agent(tmp_path).populate_context_post_run(context)
        assert (context.cost_usd, context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (
            0.25,
            100,
            10,
            50,
        )

    def test_a_reducer_trajectory_gives_harbor_its_recorded_cost(self, tmp_path: Path) -> None:
        trajectory = reduced_trajectory()
        extension = trajectory_extension(trajectory)
        assert extension is not None
        assert extension.cost.usd is not None
        (tmp_path / "trajectory.json").write_text(trajectory.model_dump_json(), encoding="utf-8")
        context = AgentContext()
        make_agent(tmp_path).populate_context_post_run(context)
        assert (context.cost_usd, context.n_input_tokens, context.n_output_tokens) == (extension.cost.usd, 1000, 500)

    def test_no_trajectory_json_is_a_silent_noop(self, tmp_path: Path) -> None:
        context = AgentContext()
        make_agent(tmp_path).populate_context_post_run(context)
        assert context.is_empty()

    def test_trajectory_with_no_final_metrics_is_a_silent_noop(self, tmp_path: Path) -> None:
        write_trajectory(tmp_path / "trajectory.json", None)
        context = AgentContext()
        make_agent(tmp_path).populate_context_post_run(context)
        assert context.is_empty()

    @pytest.mark.parametrize(
        ("content", "error"),
        [(b"not json", "ValidationError"), (b"\xe2\x82", "UnicodeDecodeError")],
        ids=["malformed", "torn multibyte"],
    )
    def test_an_unreadable_trajectory_json_is_one_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content: bytes, error: str
    ) -> None:
        path = tmp_path / "trajectory.json"
        path.write_bytes(content)
        context = AgentContext()
        with caplog.at_level(logging.DEBUG, logger="test-coder-eval-agent"):
            make_agent(tmp_path).populate_context_post_run(context)
        assert context.is_empty()
        assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
            (logging.WARNING, f"cannot read {path} ({error}); the trial's token and cost totals stay unset")
        ]

    def test_an_unmeasured_token_count_stays_none(self, tmp_path: Path) -> None:
        write_trajectory(tmp_path / "trajectory.json", {"total_cost_usd": 0.1})
        context = AgentContext()
        make_agent(tmp_path).populate_context_post_run(context)
        assert (context.cost_usd, context.n_input_tokens, context.n_output_tokens) == (0.1, None, None)


def test_name_and_version() -> None:
    assert CoderEvalAgent.name() == "coder-eval"
    assert object.__new__(CoderEvalAgent).version() == importlib.metadata.version("coder-eval")


def test_the_agent_says_it_writes_atif() -> None:
    """Harbor reads the trajectory only from an agent whose capabilities say ATIF."""
    assert CoderEvalAgent.capabilities.atif is True
