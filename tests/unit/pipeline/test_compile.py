"""``compile_tasks``: the one load-then-compile every command shares."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.pipeline.compile import ExperimentLoadError, PlanRefusedError, compile_tasks
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, PlanErrors
from coder_eval.resolve.render import render_plan
from coder_eval.schema.records.common import naive_utc
from coder_eval.schema.settings import Settings
from tests.unit.resolve.conftest import write_task_yaml


def _compile(
    tmp_path: Path,
    *,
    experiment: Path | None,
    resumed: Plan | None = None,
    max_parallel: int = 1,
    run_id: str | None = None,
) -> Plan:
    task_file = write_task_yaml(tmp_path, "t", agent={"type": "claude-code"})
    options = PlanOptions(environ={}, cwd=tmp_path, max_parallel=max_parallel)
    return compile_tasks(
        [task_file],
        experiment=experiment,
        options=options,
        settings=Settings(anthropic_api_key="test-key"),
        resumed=resumed,
        run_id=run_id,
    )


class TestAnExperimentThatDoesNotLoad:
    def test_a_missing_experiment_is_an_experiment_load_error(self, tmp_path: Path) -> None:
        absent = tmp_path / "absent.yaml"
        with pytest.raises(ExperimentLoadError) as caught:
            _compile(tmp_path, experiment=absent)
        assert str(caught.value).startswith(f"Failed to load experiment ({absent}): ")
        assert isinstance(caught.value.__cause__, FileNotFoundError)

    def test_invalid_yaml_is_an_experiment_load_error(self, tmp_path: Path) -> None:
        broken = tmp_path / "broken.yaml"
        broken.write_text("experiment_id: [unclosed\n", encoding="utf-8")
        with pytest.raises(ExperimentLoadError, match=r"^Failed to load experiment"):
            _compile(tmp_path, experiment=broken)

    def test_an_invalid_definition_is_an_experiment_load_error(self, tmp_path: Path) -> None:
        malformed = tmp_path / "malformed.yaml"
        malformed.write_text("experiment_id: 123\nvariants: not-a-list\n", encoding="utf-8")
        with pytest.raises(ExperimentLoadError, match=r"^Failed to load experiment"):
            _compile(tmp_path, experiment=malformed)

    def test_an_unexpected_error_is_not_mapped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr("coder_eval.pipeline.compile.load_experiments", broken)
        with pytest.raises(RuntimeError, match="boom"):
            _compile(tmp_path, experiment=None)


class TestATaskThatDoesNotCompile:
    def test_the_refusal_carries_the_rendered_errors(self, tmp_path: Path) -> None:
        task_file = write_task_yaml(tmp_path, "t", agent={"type": "no-such-kind"})
        options = PlanOptions(environ={}, cwd=tmp_path)
        with pytest.raises(PlanRefusedError) as caught:
            compile_tasks(
                [task_file], experiment=None, options=options, settings=Settings(anthropic_api_key="test-key")
            )
        assert caught.value.errors
        assert not isinstance(caught.value, ExperimentLoadError)
        assert str(caught.value) == render_plan(PlanErrors(errors=caught.value.errors))


class TestTheRunId:
    def test_a_resumed_plan_keeps_the_stored_run_id_clock_and_parallelism(self, tmp_path: Path) -> None:
        stored = _compile(tmp_path, experiment=None, max_parallel=3).model_copy(
            update={"run_id": "2026-01-01_00-00-00", "created_at": naive_utc(datetime(2026, 1, 1, tzinfo=UTC))}
        )
        plan = _compile(tmp_path, experiment=None, max_parallel=1, resumed=stored)
        assert (plan.run_id, plan.created_at, plan.max_parallel) == (stored.run_id, stored.created_at, 3)

    def test_a_given_run_id_names_the_run(self, tmp_path: Path) -> None:
        assert _compile(tmp_path, experiment=None, run_id="2026-01-02_03-04-05").run_id == "2026-01-02_03-04-05"

    def test_a_resumed_plan_wins_over_a_given_run_id(self, tmp_path: Path) -> None:
        stored = _compile(tmp_path, experiment=None).model_copy(update={"run_id": "2026-01-01_00-00-00"})
        plan = _compile(tmp_path, experiment=None, resumed=stored, run_id="2026-01-02_03-04-05")
        assert plan.run_id == "2026-01-01_00-00-00"

    def test_without_a_resumed_plan_the_run_id_is_the_compile_time(self, tmp_path: Path) -> None:
        plan = _compile(tmp_path, experiment=None)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}", plan.run_id)
        local = plan.created_at.replace(tzinfo=UTC).astimezone()
        assert plan.run_id == local.strftime("%Y-%m-%d_%H-%M-%S")

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset is POSIX only")
    def test_the_run_id_is_local_time_not_utc(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        time.tzset()
        try:
            plan = _compile(tmp_path, experiment=None)
            local = plan.created_at.replace(tzinfo=UTC).astimezone()
        finally:
            monkeypatch.undo()
            time.tzset()
        assert plan.run_id != plan.created_at.strftime("%Y-%m-%d_%H-%M-%S")
        assert plan.run_id == local.strftime("%Y-%m-%d_%H-%M-%S")
