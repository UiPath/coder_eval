"""The checks `make check-action-run` runs over the composite action's outputs.

Each check is called on a run directory written here: one that the action dogfood job would
leave, and one with the single defect the check exists to find.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.testing.conformance import write_program
from tools.check_action_run import (
    OVERRIDE_PATH,
    OVERRIDE_TOOLS,
    byoa_problems,
    junit_problems,
    main,
    output_problems,
    override_problems,
    run_problems,
)


RUN_DIR = "runs/ci"
JUNIT = '<testsuites tests="{tests}" failures="{failures}" errors="0"><testsuite name="default" /></testsuites>'


def _ignored(value: Any = OVERRIDE_TOOLS, layer: str = "cli") -> dict[str, Any]:
    return {"path": OVERRIDE_PATH, "value": value, "layer": layer, "reason": "the 'none' harness does not support it"}


def _run(workdir: Path, *, succeeded: int = 1, ignored: list[dict[str, Any]] | None = None) -> Path:
    """A run directory as the action leaves it under ``workdir``."""
    run_dir = workdir / RUN_DIR
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"tasks_run": 1, "tasks_succeeded": succeeded}), encoding="utf-8")
    plan = {"tasks": [{"ignored": [_ignored()] if ignored is None else ignored}]}
    (run_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    (run_dir / "junit.xml").write_text(JUNIT.format(tests=1, failures=0), encoding="utf-8")
    (run_dir / "run.md").write_text("# run\n", encoding="utf-8")
    return run_dir


def _binary(tmp_path: Path, exit_code: int) -> str:
    """A stand-in for the action's ``coder-eval`` that answers ``plan`` with ``exit_code``."""
    source = f"import sys\nprint('planned', sys.argv[1])\nsys.exit({exit_code})\n"
    return str(write_program(tmp_path, f"coder-eval-{exit_code}", source))


class TestTheOutputs:
    def test_relative_outputs_pass(self) -> None:
        assert output_problems({"run-dir": RUN_DIR, "junit-path": f"{RUN_DIR}/junit.xml"}) == []

    @pytest.mark.parametrize("value", ["", "/home/runner/work/runs/ci"], ids=["empty", "absolute"])
    def test_an_empty_or_absolute_output_is_named(self, value: str) -> None:
        """An absolute path would mean the action rewrote what ``working-directory`` made relative."""
        assert output_problems({"run-dir": value}) == [f"output run-dir is {value!r}, not a relative path"]


class TestTheReports:
    def test_a_passing_run_passes(self, tmp_path: Path) -> None:
        run_dir = _run(tmp_path)
        assert junit_problems(run_dir / "junit.xml") == []
        assert run_problems(run_dir) == []

    def test_a_missing_junit_is_named(self, tmp_path: Path) -> None:
        assert junit_problems(tmp_path / "junit.xml") == [f"{tmp_path / 'junit.xml'} is missing"]

    @pytest.mark.parametrize(("tests", "failures"), [(0, 0), (1, 1)], ids=["no-test", "a-failure"])
    def test_a_junit_with_no_test_or_a_failure_is_named(self, tmp_path: Path, tests: int, failures: int) -> None:
        junit = tmp_path / "junit.xml"
        junit.write_text(JUNIT.format(tests=tests, failures=failures), encoding="utf-8")
        assert junit_problems(junit) == [f"{junit} reports {{'tests': {tests}, 'failures': {failures}, 'errors': 0}}"]

    def test_a_task_that_did_not_succeed_is_named(self, tmp_path: Path) -> None:
        run_dir = _run(tmp_path, succeeded=0)
        assert run_problems(run_dir) == [f"{run_dir}/run.json: 0 of 1 tasks succeeded"]


class TestTheOverride:
    def test_the_list_as_passed_passes(self, tmp_path: Path) -> None:
        assert override_problems(_run(tmp_path)) == []

    @pytest.mark.parametrize(
        "ignored",
        [[], [_ignored(["Read,Write", "Bash,Glob"])], [_ignored(layer="experiment")]],
        ids=["absent", "split", "another-layer"],
    )
    def test_a_list_that_did_not_arrive_whole_from_the_cli_is_named(
        self, tmp_path: Path, ignored: list[dict[str, Any]]
    ) -> None:
        assert len(override_problems(_run(tmp_path, ignored=ignored))) == 1


class TestTheByoaProbe:
    def test_a_binary_that_plans_the_probe_passes(self, tmp_path: Path) -> None:
        assert byoa_problems(_binary(tmp_path, 0)) == []

    def test_a_binary_that_refuses_the_probe_is_named(self, tmp_path: Path) -> None:
        (problem,) = byoa_problems(_binary(tmp_path, 1))
        assert "refused the byoa-demo probe" in problem


class TestMain:
    def _argv(self, workdir: Path, binary: str, run_dir: str = RUN_DIR) -> list[str]:
        return [
            "--workdir", str(workdir), "--run-dir", run_dir, "--junit", f"{RUN_DIR}/junit.xml",
            "--run-md", f"{RUN_DIR}/run.md", "--coder-eval", binary,
        ]  # fmt: skip

    def test_a_good_run_exits_0(self, tmp_path: Path) -> None:
        _run(tmp_path / "work")
        assert main(self._argv(tmp_path / "work", _binary(tmp_path, 0))) == 0

    def test_each_problem_is_printed_and_exits_1(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(tmp_path / "work", succeeded=0)
        assert main(self._argv(tmp_path / "work", _binary(tmp_path, 1))) == 1
        printed = capsys.readouterr().err
        assert "0 of 1 tasks succeeded" in printed
        assert "refused the byoa-demo probe" in printed

    def test_an_absolute_output_stops_before_the_reports_are_read(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(self._argv(tmp_path / "nowhere", _binary(tmp_path, 0), run_dir="/abs/runs")) == 1
        assert capsys.readouterr().err.startswith("output run-dir is '/abs/runs'")
