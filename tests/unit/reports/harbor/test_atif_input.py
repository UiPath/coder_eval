"""``reports.harbor.atif_input``: a foreign ATIF file becomes a trajectory the checkers can read.

Each case starts from a plain ATIF trajectory with no coder-eval extension, the shape another
agent writes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.grading.checkers import Evidence
from coder_eval.grading.live_cases import ToolCallSpec, trajectory_of
from coder_eval.grading.trajectory import CommandExecuted, CommandsEfficiency, SkillTriggered
from coder_eval.reports.harbor.atif_input import read_trajectory, with_extension
from coder_eval.schema.inputs.criteria import (
    CommandExecutedCriterion,
    CommandsEfficiencyCriterion,
    SkillTriggeredCriterion,
)
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Measured
from coder_eval.schema.records.grade import CriterionResult


FIXTURES = Path(__file__).resolve().parent / "fixtures"
KNOWN_GOOD = (
    Path(__file__).resolve().parents[3] / "contract" / "schema" / "fixtures" / "atif" / "known_good_trajectory.json"
)
NORMALIZED = FIXTURES / "known_good_normalized.json"


def _call(call_id: str, name: str, arguments: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"tool_call_id": call_id, "function_name": name, "arguments": arguments, "extra": extra or None}


def _agent(step_id: int, calls: list[dict[str, Any]], results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "source": "agent",
        "message": "working",
        "tool_calls": calls,
        "observation": {"results": results},
    }


def _foreign(*, user_steps: int = 1) -> Trajectory:
    """A Bash call running pytest and a Skill call, as an ATIF writer with no coder-eval extension writes them."""
    steps: list[dict[str, Any]] = []
    for turn in range(user_steps):
        steps.append({"step_id": len(steps) + 1, "source": "user", "message": f"turn {turn + 1}"})
        steps.append(
            _agent(
                len(steps) + 1,
                [_call(f"toolu_a{turn}", "Bash", {"command": "uv run pytest"}, result_status="success")],
                [{"source_call_id": f"toolu_a{turn}", "content": "ran uv run pytest"}],
            )
        )
    steps.append(
        _agent(
            len(steps) + 1,
            [_call("toolu_b", "Skill", {"skill": "my-skill"})],
            [{"source_call_id": "toolu_b", "content": "ok", "extra": {"result_status": "success"}}],
        )
    )
    return Trajectory.model_validate(
        {"schema_version": "ATIF-v1.7", "agent": {"name": "other-agent", "version": "1"}, "steps": steps}
    )


def _score(result: CriterionResult) -> float:
    assert isinstance(result.score, Measured), result
    return result.score.value


class TestRoundTrip:
    def test_tool_calls_survive_normalization(self) -> None:
        calls = views.tool_calls(with_extension(_foreign()))
        assert {call.tool_id for call in calls} == {"toolu_a0", "toolu_b"}
        assert {call.tool_name for call in calls} == {"Bash", "Skill"}
        assert [call.result_status for call in calls] == ["success", "success"]

    def test_normalized_trajectory_revalidates(self) -> None:
        normalized = with_extension(_foreign())
        assert Trajectory.model_validate(normalized.model_dump(mode="json")) == normalized


class TestCriteriaAgainstHydratedTrajectory:
    async def test_command_executed_matches_hydrated_bash_call(self) -> None:
        criterion = CommandExecutedCriterion(
            description="ran pytest", tool_name="Bash", command_pattern="pytest", min_count=1, require_success=True
        )
        result = await CommandExecuted().check(
            criterion,
            Evidence(workspace=None, trajectory=with_extension(_foreign())),  # type: ignore[arg-type]
        )
        assert _score(result) == 1.0

    async def test_commands_efficiency_counts_hydrated_commands(self) -> None:
        criterion = CommandsEfficiencyCriterion(description="efficiency", expected_commands=2)
        result = await CommandsEfficiency().check(
            criterion,
            Evidence(workspace=None, trajectory=with_extension(_foreign())),  # type: ignore[arg-type]
        )
        assert _score(result) == 1.0

    async def test_skill_triggered_sees_hydrated_skill_call(self) -> None:
        criterion = SkillTriggeredCriterion(description="skill", skill_name="my-skill", expected_skill="my-skill")
        result = await SkillTriggered().check(
            criterion,
            Evidence(workspace=None, trajectory=with_extension(_foreign())),  # type: ignore[arg-type]
        )
        assert _score(result) == 1.0


class TestNormalizer:
    def test_a_native_trajectory_is_unchanged(self) -> None:
        native = trajectory_of([ToolCallSpec(tool="Bash", parameters={"command": "ls"})])
        assert with_extension(native) == native

    def test_turns_follow_user_steps(self) -> None:
        calls = views.tool_calls(with_extension(_foreign(user_steps=2)))
        assert [(call.tool_id, call.turn) for call in calls] == [("toolu_a0", 1), ("toolu_a1", 2), ("toolu_b", 2)]

    def test_no_user_step_puts_every_agent_step_in_turn_1(self) -> None:
        trajectory = _foreign(user_steps=0)
        assert [call.turn for call in views.tool_calls(with_extension(trajectory))] == [1]

    def test_result_status_is_read_from_the_result_or_the_call(self) -> None:
        by_id = {call.tool_id: call for call in views.tool_calls(with_extension(_foreign()))}
        assert by_id["toolu_a0"].result_status == "success"
        assert by_id["toolu_b"].result_status == "success"

    async def test_an_unknown_result_status_is_none(self) -> None:
        raw = _foreign().model_dump(mode="json")
        raw["steps"][1]["tool_calls"][0]["extra"] = {"result_status": "ok"}
        normalized = with_extension(Trajectory.model_validate(raw))
        assert views.tool_calls(normalized)[0].result_status is None
        criterion = CommandExecutedCriterion(
            description="ran pytest", tool_name="Bash", command_pattern="pytest", min_count=1, require_success=True
        )
        result = await CommandExecuted().check(criterion, Evidence(workspace=None, trajectory=normalized))  # type: ignore[arg-type]
        assert _score(result) == 0.0

    def test_an_observation_extension_already_present_is_kept(self) -> None:
        raw = _foreign().model_dump(mode="json")
        raw["steps"][1]["observation"]["results"][0]["extra"] = {"coder_eval": {"status": "error"}}
        normalized = with_extension(Trajectory.model_validate(raw))
        assert views.tool_calls(normalized)[0].result_status == "error"

    def test_a_result_without_its_extension_is_normalized_under_an_extended_step(self) -> None:
        raw = _foreign().model_dump(mode="json")
        raw["steps"][1]["extra"] = {"coder_eval": {"turn": 1}}
        call = views.tool_calls(with_extension(Trajectory.model_validate(raw)))[0]
        assert call.result_status == "success"

    def test_a_result_duration_is_carried(self) -> None:
        by_id = {call.tool_id: call for call in views.tool_calls(read_trajectory(KNOWN_GOOD))}
        assert by_id["toolu_01"].duration_ms == 12.5

    def test_a_system_step_before_the_first_user_step_does_not_count(self) -> None:
        raw = _foreign().model_dump(mode="json")
        raw["steps"].insert(0, {"step_id": 0, "source": "system", "message": "you are an agent"})
        for step_id, step in enumerate(raw["steps"], start=1):
            step["step_id"] = step_id
        assert [call.turn for call in views.tool_calls(with_extension(Trajectory.model_validate(raw)))] == [1, 1]

    def test_a_status_outside_the_set_on_the_result_falls_back_to_the_call(self) -> None:
        raw = _foreign().model_dump(mode="json")
        raw["steps"][1]["observation"]["results"][0]["extra"] = {"result_status": ["not", "a", "status"]}
        assert views.tool_calls(with_extension(Trajectory.model_validate(raw)))[0].result_status == "success"

    @pytest.mark.parametrize("duration", [True, "12", 10**400, float("nan"), None])
    def test_a_duration_that_is_not_a_finite_number_is_none(self, duration: object) -> None:
        raw = _foreign().model_dump(mode="json")
        raw["steps"][1]["observation"]["results"][0]["extra"] = {"duration_ms": duration}
        assert views.tool_calls(with_extension(Trajectory.model_validate(raw)))[0].duration_ms is None

    @pytest.mark.parametrize(
        "plant",
        [
            lambda raw: raw.update(extra={"coder_eval": {"junk": 1}}),
            lambda raw: raw["steps"][1]["tool_calls"][0].update(extra={"coder_eval": {"sequence": "x"}}),
            lambda raw: raw["steps"][1]["observation"]["results"][0].update(extra={"coder_eval": {"status": 5}}),
            lambda raw: raw["steps"][0].update(extra={"coder_eval": {"turn": 0}}),
            lambda raw: raw["steps"][1].update(extra={"coder_eval": {"turn": 0}}),
        ],
        ids=["root", "tool-call", "result", "user-step", "agent-step"],
    )
    def test_a_malformed_extension_is_refused_on_read(
        self, tmp_path: Path, plant: Callable[[dict[str, Any]], None]
    ) -> None:
        raw = _foreign().model_dump(mode="json")
        plant(raw)
        path = tmp_path / "trajectory.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(ValidationError):
            read_trajectory(path)

    def test_a_file_that_is_not_utf8_is_a_validation_error(self, tmp_path: Path) -> None:
        path = tmp_path / "trajectory.json"
        path.write_bytes(b"\xff\xfe{")
        with pytest.raises(ValidationError):
            read_trajectory(path)

    def test_the_input_is_not_mutated(self) -> None:
        foreign = _foreign()
        before = foreign.model_dump(mode="json")
        with_extension(foreign)
        assert foreign.model_dump(mode="json") == before

    def test_the_known_good_fixture_normalizes_to_the_committed_json(self) -> None:
        """``fixtures/known_good_normalized.json`` is regenerated only by hand, after reading the diff."""
        normalized = read_trajectory(KNOWN_GOOD)
        assert normalized.model_dump(mode="json") == json.loads(NORMALIZED.read_text(encoding="utf-8"))

    def test_a_v2_file_is_refused(self, tmp_path: Path) -> None:
        raw = json.loads(KNOWN_GOOD.read_text(encoding="utf-8"))
        raw["schema_version"] = "ATIF-v2.0"
        path = tmp_path / "trajectory.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(ValidationError, match="schema_version"):
            read_trajectory(path)
