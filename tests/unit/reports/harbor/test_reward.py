"""``reports.harbor.reward``: write Harbor's reward file for a measured verdict, and nothing else.

Each case builds a one-replicate store through ``RunStore``. A torn ``grades.jsonl`` line
is skipped, so the row reads as ungraded. An execution fact outranks a measured grade, the last
grade is the verdict, and a multi-entry run and an unmeasured score are refused.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from coder_eval.grading.checkers import NO_TRAJECTORY, result, unrunnable
from coder_eval.grading.grade import build_grade
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import GRADES_JSONL, PLAN_JSON, RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.harbor.reward import RewardRefusedError, compute_reward, write_reward
from coder_eval.schema.inputs.criteria import CommandExecutedCriterion, FileExistsCriterion
from coder_eval.schema.records.common import FailureBoundary, Measured, Outcome, Unmeasured
from coder_eval.schema.records.execution import ExecutionError
from coder_eval.schema.records.grade import Grader
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, KEY_B, execution_for, plan_for


def _run(
    tmp_path: Path,
    *grades: tuple[float | None, str],
    outcome: Outcome = Outcome.COMPLETED,
    error: ExecutionError | None = None,
) -> Path:
    """A one-replicate run: its execution, then one grade per ``(score, verdict)``."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(KEY_A))
    store.write_execution(KEY_A, execution_for(KEY_A, outcome=outcome, error=error))
    for score, verdict in grades:
        weighted = Unmeasured() if score is None else Measured(value=score)
        store.append_grade(KEY_A, factories.grade(weighted_score=weighted, verdict=verdict))
    return store.run_dir


def _two_entries(tmp_path: Path) -> Path:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(KEY_A, KEY_B))
    return store.run_dir


def _no_execution(tmp_path: Path) -> Path:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(KEY_A))
    return store.run_dir


def _opened(run_dir: Path) -> RunStore:
    return RunStore(run_dir, redactor=Redactor())


class TestComputeReward:
    def test_measured_row_returns_weighted_score(self, tmp_path: Path) -> None:
        assert compute_reward(_opened(_run(tmp_path, (0.75, "PASS")))) == {"reward": 0.75}

    def test_measured_zero_is_not_confused_with_unmeasured(self, tmp_path: Path) -> None:
        """A suite that scored 0.0 is a measurement: ``score or 0.0`` would pass this and the next case alike."""
        assert compute_reward(_opened(_run(tmp_path, (0.0, "FAIL")))) == {"reward": 0.0}

    def test_ungraded_row_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RewardRefusedError, match="NOT_GRADED"):
            compute_reward(_opened(_run(tmp_path)))

    def test_missing_plan_is_refused(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        with pytest.raises(RunStoreError):
            compute_reward(_opened(run_dir))

    def test_malformed_grades_are_refused(self, tmp_path: Path) -> None:
        run_dir = _run(tmp_path)
        grades = _opened(run_dir).replicate_dir(KEY_A) / GRADES_JSONL
        grades.write_text("{not json\n", encoding="utf-8")
        with pytest.raises(RewardRefusedError):
            compute_reward(_opened(run_dir))

    def test_a_whole_grade_that_does_not_read_is_refused(self, tmp_path: Path) -> None:
        """The earlier grade is no reward: the later one replaced it."""
        run_dir = _run(tmp_path, (1.0, "PASS"))
        with (_opened(run_dir).replicate_dir(KEY_A) / GRADES_JSONL).open("a", encoding="utf-8") as handle:
            handle.write('{"schema_version": "1"}\n')
        with pytest.raises(RunStoreError, match="holds a grade that does not read"):
            compute_reward(_opened(run_dir))

    def test_an_execution_fact_status_is_refused_even_with_a_measured_grade(self, tmp_path: Path) -> None:
        with pytest.raises(RewardRefusedError, match="ERROR"):
            compute_reward(_opened(_run(tmp_path, (1.0, "PASS"), outcome=Outcome.CRASHED)))

    @pytest.mark.parametrize("outcome", [Outcome.TIMEOUT, Outcome.TOKEN_BUDGET, Outcome.COST_BUDGET])
    @pytest.mark.parametrize("graded", [True, False])
    def test_a_failed_execution_fact_is_refused_graded_or_not(
        self, tmp_path: Path, outcome: Outcome, graded: bool
    ) -> None:
        """These statuses are in the ``failed`` bucket, so only the missing or unmeasured score refuses them."""
        grades = [(None, "FAIL")] if graded else []
        with pytest.raises(RewardRefusedError, match="score unmeasured"):
            compute_reward(_opened(_run(tmp_path, *grades, outcome=outcome)))

    def test_an_infrastructure_error_is_refused_even_with_a_measured_grade(self, tmp_path: Path) -> None:
        error = ExecutionError(message="the container is gone", boundary=FailureBoundary.SANDBOX)
        with pytest.raises(RewardRefusedError, match="ERROR"):
            compute_reward(_opened(_run(tmp_path, (1.0, "PASS"), outcome=Outcome.CRASHED, error=error)))

    def test_a_cap_with_a_measured_score_is_a_reward(self, tmp_path: Path) -> None:
        assert compute_reward(_opened(_run(tmp_path, (0.5, "FAIL"), outcome=Outcome.TOOL_CALL_CAP))) == {"reward": 0.5}

    def test_a_plan_that_is_not_json_is_a_validation_error(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        (run_dir / PLAN_JSON).write_text("{not json", encoding="utf-8")
        with pytest.raises(ValidationError):
            compute_reward(_opened(run_dir))

    def test_the_last_grade_is_the_verdict(self, tmp_path: Path) -> None:
        assert compute_reward(_opened(_run(tmp_path, (1.0, "PASS"), (0.25, "FAIL")))) == {"reward": 0.25}

    def test_a_multi_entry_run_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RewardRefusedError, match="2 plan entries"):
            compute_reward(_opened(_two_entries(tmp_path)))

    def test_an_unmeasured_weighted_score_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RewardRefusedError, match="status FAILURE, score unmeasured"):
            compute_reward(_opened(_run(tmp_path, (None, "FAIL"))))

    def test_a_replicate_without_an_execution_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RewardRefusedError, match="no execution"):
            compute_reward(_opened(_no_execution(tmp_path)))

    def test_an_unrunnable_gating_guard_beside_a_passing_check_rewards_half(self, tmp_path: Path) -> None:
        """The unrunnable guard counts 0.0 in the weighted score the reward reads."""
        check = FileExistsCriterion(description="made it", path="a.txt")
        guard = CommandExecutedCriterion(description="ran ls", command_pattern="ls", min_count=1)
        execution = execution_for(KEY_A)
        grade = build_grade(
            criteria=[check, guard],
            results=[result(check, score=1.0), unrunnable(guard, NO_TRAJECTORY)],
            execution=execution,
            grader=Grader(where="host", trigger="run", workspace="path"),
            graded_at=factories.T0,
        )
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(plan_for(KEY_A))
        store.write_execution(KEY_A, execution)
        store.append_grade(KEY_A, grade)
        assert grade.verdict == "FAIL"
        assert compute_reward(store) == {"reward": 0.5}


class TestWriteReward:
    def test_writes_reward_json_for_a_measured_row(self, tmp_path: Path) -> None:
        out = tmp_path / "verifier" / "reward.json"
        assert write_reward(_opened(_run(tmp_path, (0.5, "FAIL"))), out) == {"reward": 0.5}
        assert json.loads(out.read_text(encoding="utf-8")) == {"reward": 0.5}
        assert out.read_text(encoding="utf-8") == '{\n  "reward": 0.5\n}\n'

    def test_writes_no_file_for_an_ungraded_row(self, tmp_path: Path) -> None:
        out = tmp_path / "verifier" / "reward.json"
        with pytest.raises(RewardRefusedError):
            write_reward(_opened(_run(tmp_path)), out)
        assert not out.exists()
        assert not out.parent.exists(), "a refused write must not even create the destination directory"

    def test_writes_no_file_when_the_plan_is_missing(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        out = tmp_path / "verifier" / "reward.json"
        with pytest.raises(RunStoreError):
            write_reward(_opened(run_dir), out)
        assert not out.exists()

    @pytest.mark.parametrize(
        "refused",
        [
            lambda tmp_path: _run(tmp_path),
            lambda tmp_path: _run(tmp_path, (1.0, "PASS"), outcome=Outcome.CRASHED),
            lambda tmp_path: _run(tmp_path, (None, "FAIL")),
            lambda tmp_path: _run(tmp_path, (1.0, "PASS"), (None, "FAIL")),
            lambda tmp_path: _two_entries(tmp_path),
            lambda tmp_path: _no_execution(tmp_path),
        ],
        ids=["ungraded", "crashed", "unmeasured", "last-unmeasured", "two-entries", "no-execution"],
    )
    def test_every_refusal_writes_no_file(self, tmp_path: Path, refused: Callable[[Path], Path]) -> None:
        out = tmp_path / "verifier" / "reward.json"
        with pytest.raises(RewardRefusedError):
            write_reward(_opened(refused(tmp_path)), out)
        assert not out.parent.exists()

    def test_reward_json_is_a_flat_dict_per_harbor_contract(self, tmp_path: Path) -> None:
        """Harbor's ``VerifierResult.rewards`` is ``dict[str, float | int] | None``, never a bare scalar."""
        out = tmp_path / "verifier" / "reward.json"
        write_reward(_opened(_run(tmp_path, (1.0, "PASS"))), out)
        assert json.loads(out.read_text(encoding="utf-8")) == {"reward": 1.0}
