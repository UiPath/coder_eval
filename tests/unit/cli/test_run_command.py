"""``coder-eval run`` and ``coder-eval execute`` end to end over the agentless smoke task.

The smoke task is ``type: none``: its build and `pre_run` run for real, its one turn starts no
process, and no model is called. ``--backend`` reaches ``PlanOptions.backend`` and nothing
writes ``os.environ``.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import logging
import os
from pathlib import Path
from typing import Any, Self, get_args

import pytest
import typer.main
from click import unstyle
from typer.testing import CliRunner

import coder_eval.cli.run_command as run_command_module
import coder_eval.pipeline.compile as compile_module
from coder_eval.cli import app
from coder_eval.env import host
from coder_eval.pipeline.options import RunOptions
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import (
    ARTIFACTS_DIR,
    EXECUTION_JSON,
    GRADE_LOG,
    GRADES_JSONL,
    LATEST_LINK,
    PLAN_JSON,
    ROWS_JSONL,
    RUN_JSON,
    RUN_MD,
    STREAM_JSONL,
    TASK_LOG,
    TRAJECTORY_JSON,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.resolve.checks import JSON_SCHEMA_IN_WORKSPACE_WARNING
from coder_eval.resolve.options import PlanOptions
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.sandbox import SandboxDriverName
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.index import Tally
from coder_eval.schema.records.suite import SuiteVerdict
from coder_eval.schema.settings import Settings, load_settings
from coder_eval.schema.status import FinalStatus
from tests.hermetic import shell_python
from tests.unit.resolve.conftest import REPO


runner = CliRunner()


def _invoke(*args: str) -> Any:
    return runner.invoke(app, list(args))


def _replicate(run_dir: Path) -> Path:
    store = RunStore(run_dir, redactor=Redactor())
    return store.replicate_dir(store.read_plan().tasks[0].key)


class TestRun:
    def test_it_writes_every_record_the_index_and_the_latest_link(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        result = _invoke("run", smoke_task)
        assert result.exit_code == 0, result.output
        runs = tmp_path / "runs"
        run_dir = (runs / LATEST_LINK).resolve()
        assert run_dir.parent == runs.resolve()
        assert {EXECUTION_JSON, TRAJECTORY_JSON, STREAM_JSONL, GRADES_JSONL} <= {
            path.name for path in _replicate(run_dir).iterdir()
        }
        assert (run_dir / ROWS_JSONL).exists()
        assert (run_dir / RUN_JSON).exists()
        assert "rows 1  succeeded 1" in result.output

    def test_a_run_dir_elsewhere_gets_no_latest_link(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert _invoke("run", smoke_task, "--run-dir", str(tmp_path / "mine")).exit_code == 0
        assert not (tmp_path / "runs" / LATEST_LINK).exists()

    def test_a_run_dir_named_as_a_run_id_names_the_run(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = tmp_path / "2026-01-02_03-04-05"
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir)).exit_code == 0
        assert json.loads((run_dir / RUN_JSON).read_text(encoding="utf-8"))["run_id"] == run_dir.name

    def test_a_failing_criterion_exits_one(self, smoke_task: str, tmp_path: Path) -> None:
        task = tmp_path / "failing.yaml"
        task.write_text(
            Path(smoke_task)
            .read_text(encoding="utf-8")
            .replace('      - "coder-eval-ran-without-a-coder"', '      - "never-written"'),
            encoding="utf-8",
        )
        result = _invoke("run", str(task), "--run-dir", str(tmp_path / "run"))
        assert result.exit_code == 1, result.output

    def test_a_grader_that_could_not_grade_leaves_the_row_for_resume(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The marker file stands for a login that the operator renews between the two commands."""
        monkeypatch.chdir(tmp_path)
        login = tmp_path / "login"
        (tmp_path / "ref").mkdir()
        (tmp_path / "ref" / "check.py").write_text(
            "import os, sys\n"
            f"if not os.path.isfile({str(login)!r}):\n"
            "    sys.exit(print('the login expired', file=sys.stderr) or 75)\n",
            encoding="utf-8",
        )
        check = "import os,runpy; runpy.run_path(os.path.join(os.environ['REFERENCE_DIR'],'check.py'))"
        criterion = {"type": "run_command", "command": shell_python(check), "description": "a remote check"}
        body = {
            "task_id": "remote_check",
            "description": "d",
            "agent": {"type": "none"},
            "sandbox": {"driver": "tempdir", "python": None},
            "reference": {"directory": "ref"},
            "success_criteria": [criterion | {"ungraded_exit_code": 75}],
        }
        task = tmp_path / "remote_check.yaml"
        task.write_text(json.dumps(body), encoding="utf-8")
        run_dir = tmp_path / "run"

        first = _invoke("run", str(task), "--run-dir", str(run_dir))
        assert first.exit_code == 1, first.output
        store = RunStore(run_dir, redactor=Redactor())
        assert [row.status for row in store.reindex().rows] == [FinalStatus.NOT_GRADED]
        assert not (_replicate(run_dir) / GRADES_JSONL).exists()
        assert "the login expired" in (_replicate(run_dir) / GRADE_LOG).read_text(encoding="utf-8")

        login.touch()
        second = _invoke("run", str(task), "--run-dir", str(run_dir), "--resume")
        assert second.exit_code == 0, second.output
        assert [row.status for row in store.reindex().rows] == [FinalStatus.SUCCESS]

    def test_resume_twice_executes_once(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir)).exit_code == 0
        execution = _replicate(run_dir) / EXECUTION_JSON
        before = execution.stat().st_mtime_ns
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir), "--resume").exit_code == 0
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir), "--resume").exit_code == 0
        assert execution.stat().st_mtime_ns == before

    def test_a_resume_with_nothing_to_run_says_so_and_draws_no_bar(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bars: list[bool] = []
        real = run_command_module.RunProgress

        def recording(total: int, *, enabled: bool) -> Any:
            bars.append(enabled)
            return real(total, enabled=False)

        monkeypatch.setattr(run_command_module, "stderr_is_terminal", lambda: True)
        monkeypatch.setattr(run_command_module, "RunProgress", recording)
        run_dir = tmp_path / "run"
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir)).exit_code == 0
        resumed = _invoke("run", smoke_task, "--run-dir", str(run_dir), "--resume")
        assert resumed.exit_code == 0, resumed.output
        assert "Nothing to run: all 1 replicate(s) are done" in resumed.stderr.splitlines()
        assert "Running " not in resumed.stderr
        assert bars == [True, False]

    def test_resume_with_another_max_parallel_keeps_the_runs_own(self, smoke_task: str, tmp_path: Path) -> None:
        """A different ``-j`` warns; refusing it would leave the run unresumable."""
        run_dir = tmp_path / "run"
        assert _invoke("execute", smoke_task, "--run-dir", str(run_dir), "-j", "3").exit_code == 0
        result = _invoke("run", smoke_task, "--run-dir", str(run_dir), "--resume")
        assert result.exit_code == 0, result.output
        assert "keeps the run's --max-parallel 3" in result.output
        assert (_replicate(run_dir) / GRADES_JSONL).exists()

    def test_preservation_mode_none_keeps_no_workspace(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir), "--preservation-mode", "NONE").exit_code == 0
        assert not (_replicate(run_dir) / ARTIFACTS_DIR).exists()

    def test_format_harbor_is_accepted_and_anything_else_refused(self, smoke_task: str, tmp_path: Path) -> None:
        assert _invoke("run", smoke_task, "--run-dir", str(tmp_path / "a"), "--format", "harbor").exit_code == 0
        assert (tmp_path / "a" / TRAJECTORY_JSON).is_file()
        assert _invoke("report", str(tmp_path / "a")).exit_code == 0, "a root trajectory.json must not confuse report"
        refused = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "b"), "--format", "junit")
        assert refused.exit_code == 2
        assert "Invalid value for '--format': 'junit' is not one of 'harbor'" in unstyle(refused.output)

    def test_max_parallel_runs_two_tasks(self, smoke_task: str, tmp_path: Path) -> None:
        second = tmp_path / "second.yaml"
        second.write_text(
            Path(smoke_task)
            .read_text(encoding="utf-8")
            .replace("task_id: agentless_smoke_test", "task_id: agentless_smoke_test_two"),
            encoding="utf-8",
        )
        result = _invoke("run", smoke_task, str(second), "-j", "2", "--run-dir", str(tmp_path / "run"))
        assert result.exit_code == 0, result.output
        assert "rows 2  succeeded 2" in result.output

    def test_v_sets_the_own_packages_to_debug_and_leaves_the_root(self, smoke_task: str, tmp_path: Path) -> None:
        log_file = tmp_path / "debug.log"
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "-v", "--log-file", str(log_file))
        assert result.exit_code == 0
        assert logging.getLogger().level == logging.getLevelName(load_settings().log_level.upper())
        assert logging.getLogger("coder_eval").level == logging.DEBUG
        assert "agentless_smoke_test" in log_file.read_text(encoding="utf-8")

    def test_vv_sets_the_root_to_debug(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "-vv")
        assert result.exit_code == 0
        assert logging.getLogger().level == logging.DEBUG
        assert logging.getLogger("coder_eval").level == logging.NOTSET

    def test_a_run_prints_its_banner_before_the_first_replicate(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        result = _invoke("run", smoke_task, "--run-dir", str(run_dir))
        assert result.exit_code == 0, result.output
        stderr = result.stderr.splitlines()
        assert stderr[:2] == [f"Run directory: {run_dir}", "Running 1 replicate(s), 1 at a time"]
        assert result.output.index("Running 1 replicate(s)") < result.output.index("rows 1  succeeded 1")
        assert any(line.startswith("pass rate 100.0% (1/1 graded)  cost ") for line in stderr)
        assert not any(line.startswith("exit ") for line in stderr), "a pass prints no exit line"
        assert result.stdout.splitlines()[-1] == str(run_dir)

    def test_a_run_ends_with_its_suite_lines_task_logs_and_exit_line(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = run_command_module.run

        async def failing(*args: Any, **kwargs: Any) -> Any:
            outcome = await real(*args, **kwargs)
            errored = [row.model_copy(update={"category": "error"}) for row in outcome.index.rows]
            failed = Tally(suite=SuiteVerdict(passed=False))
            tallies = outcome.index.tallies.model_copy(update={"by_variant_suite": {"default/s": failed}})
            index = outcome.index.model_copy(update={"rows": errored, "tallies": tallies})
            return dataclasses.replace(outcome, index=index, reported=index)

        monkeypatch.setattr(run_command_module, "run", failing)
        run_dir = tmp_path / "run"
        result = _invoke("run", smoke_task, "--run-dir", str(run_dir))
        assert result.exit_code == 1, result.output
        stderr = result.stderr.splitlines()
        assert "suite default/s: gate not evaluated (0 measured rows)" in stderr
        assert f"task.log: {_replicate(run_dir) / TASK_LOG}" in stderr
        assert stderr[-1] == "exit 1: 1 suite gate(s) not evaluated"
        assert result.stdout.splitlines()[-1] == str(run_dir)

    def test_execute_prints_an_unevaluated_gate_and_exits_0(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = run_command_module.run

        async def unevaluated(*args: Any, **kwargs: Any) -> Any:
            outcome = await real(*args, **kwargs)
            gate = Tally(suite=SuiteVerdict(passed=False))
            tallies = outcome.index.tallies.model_copy(update={"by_variant_suite": {"default/s": gate}})
            index = outcome.index.model_copy(update={"tallies": tallies})
            return dataclasses.replace(outcome, index=index, reported=index)

        monkeypatch.setattr(run_command_module, "run", unevaluated)
        result = _invoke("execute", smoke_task, "--run-dir", str(tmp_path / "run"))
        assert result.exit_code == 0, result.output
        stderr = result.stderr.splitlines()
        assert "suite default/s: gate not evaluated (0 measured rows)" in stderr
        assert not any(line.startswith("exit ") for line in stderr), "execute grades nothing, so no gate is a reason"

    def test_a_run_whose_stderr_is_not_a_terminal_draws_no_bar(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"))
        assert result.exit_code == 0, result.output
        assert "Replicates" not in result.output

    @pytest.mark.parametrize(("stream", "enabled"), [((), True), (("-s", "minimal"), False)])
    def test_on_a_terminal_the_bar_hears_each_replicate_unless_streaming(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: tuple[str, ...], enabled: bool
    ) -> None:
        seen: list[tuple[bool, str]] = []

        class Recording:
            def __init__(self, total: int, *, enabled: bool) -> None:
                seen.append((enabled, f"total {total}"))

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *exc: object) -> None:
                seen.append((enabled, "stopped"))

            def finished(self, key: ReplicateKey, row: object) -> None:
                seen.append((enabled, key.label))

        monkeypatch.setattr(run_command_module, "stderr_is_terminal", lambda: True)
        monkeypatch.setattr(run_command_module, "RunProgress", Recording)
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), *stream)
        assert result.exit_code == 0, result.output
        label = ReplicateKey(variant_id="default", task_id="agentless_smoke_test", replicate=0).label
        assert seen == [(enabled, "total 1"), (enabled, label), (enabled, "stopped")]

    def test_a_run_prints_the_report_path(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        result = _invoke("run", smoke_task, "--run-dir", str(run_dir))
        assert result.exit_code == 0, result.output
        assert f"report: {run_dir / RUN_MD}" in result.stdout.splitlines()
        assert result.stdout.splitlines()[-1] == str(run_dir)

    def test_ctrl_c_prints_the_baselines_line_and_exits_two(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = run_command_module.run

        async def interrupted(*args: Any, **kwargs: Any) -> Any:
            outcome = await real(*args, **kwargs)
            return dataclasses.replace(outcome, interrupted=True)

        monkeypatch.setattr(run_command_module, "run", interrupted)
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"))
        assert result.exit_code == 2
        assert "Execution interrupted." in result.output

    def test_retry_errors_without_resume_exits_two(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "--retry-errors")
        assert result.exit_code == 2
        assert "--retry-errors requires --resume." in result.output

    def test_resume_against_a_run_dir_with_no_plan_exits_one(self, smoke_task: str, tmp_path: Path) -> None:
        (tmp_path / "empty").mkdir()
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "empty"), "--resume")
        assert result.exit_code == 1
        assert "--resume found no plan to continue" in result.output

    def test_resume_without_run_dir_is_refused(self, smoke_task: str) -> None:
        result = _invoke("run", smoke_task, "--resume")
        assert result.exit_code == 2
        assert "--resume requires --run-dir" in result.output

    def test_allow_host_grading_without_resume_is_refused(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "--allow-host-grading")
        assert result.exit_code == 2
        assert "--allow-host-grading applies to --resume only" in result.output

    def test_workspace_dir_takes_exactly_one_task(self, smoke_task: str, tmp_path: Path) -> None:
        second = tmp_path / "second.yaml"
        second.write_text(
            Path(smoke_task).read_text(encoding="utf-8").replace("task_id: agentless_smoke_test", "task_id: second"),
            encoding="utf-8",
        )
        result = _invoke("run", smoke_task, str(second), "--workspace-dir", str(tmp_path / "ws"))
        assert result.exit_code == 2
        assert "exactly one resolved task; got 2" in result.output
        assert not (tmp_path / "ws").exists(), "refused before anything was written"

    @pytest.mark.skipif(
        os.name == "nt", reason="a docker run or grade needs a POSIX host (ADR 0010#docker-needs-a-posix)"
    )
    def test_workspace_dir_is_refused_for_a_docker_task(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("run", smoke_task, "--driver", "docker", "--workspace-dir", str(tmp_path / "ws"))
        assert result.exit_code == 2
        assert "not for sandbox.driver: docker" in result.output

    def test_workspace_dir_runs_the_one_task_in_place(self, smoke_task: str, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "--workspace-dir", str(workspace))
        assert result.exit_code == 0, result.output
        assert (workspace / "proof.txt").read_text(encoding="utf-8").rstrip() == "coder-eval-ran-without-a-coder"
        assert not (_replicate(tmp_path / "run") / ARTIFACTS_DIR).exists()

    def test_a_pattern_that_matches_nothing_exits_one_naming_it(self, tmp_path: Path) -> None:
        result = _invoke("run", str(tmp_path / "nowhere-*.yaml"))
        assert result.exit_code == 1
        assert "no match" in result.output

    def test_an_edited_task_over_the_same_run_dir_is_refused_naming_both_digests(
        self, smoke_task: str, tmp_path: Path
    ) -> None:
        run_dir = tmp_path / "run"
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir)).exit_code == 0
        result = _invoke("run", smoke_task, "--run-dir", str(run_dir), "--repeats", "2")
        assert result.exit_code == 1
        output = " ".join(result.output.split())
        assert "already holds a different plan" in output
        assert "differs at tasks)" in output
        assert "run_id" not in output
        assert "Run directory:" not in result.stderr, "a refused run prints no banner"
        assert "Running " not in result.stderr

    def test_a_resume_over_an_edited_template_is_refused(self, smoke_task: str, tmp_path: Path) -> None:
        """Only `template_digest` sees an edit under the template dir: the stored task is unchanged."""
        task = tmp_path / "templated.yaml"
        sources = "  template_sources:\n    - type: template_dir\n      path: tpl\n"
        task.write_text(
            Path(smoke_task).read_text(encoding="utf-8").replace("  python: null\n", "  python: null\n" + sources),
            encoding="utf-8",
        )
        (tmp_path / "tpl").mkdir()
        (tmp_path / "tpl" / "f.txt").write_text("before", encoding="utf-8")
        run_dir = tmp_path / "run"
        first = _invoke("run", str(task), "--run-dir", str(run_dir))
        assert first.exit_code == 0, first.output
        (tmp_path / "tpl" / "f.txt").write_text("after", encoding="utf-8")
        result = _invoke("run", str(task), "--run-dir", str(run_dir), "--resume")
        assert result.exit_code == 1, result.output
        output = " ".join(result.output.split())
        assert "already holds a different plan" in output
        assert "differs at tasks[0].template_digest" in output

    def test_a_run_dir_holding_a_plan_of_an_older_format_exits_one_without_a_traceback(
        self, smoke_task: str, tmp_path: Path
    ) -> None:
        """A plan.json that holds ``driver`` on each entry does not validate."""
        run_dir = tmp_path / "run"
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir)).exit_code == 0
        plan = json.loads((run_dir / PLAN_JSON).read_text(encoding="utf-8"))
        plan["tasks"][0]["driver"] = "tempdir"
        (run_dir / PLAN_JSON).write_text(json.dumps(plan), encoding="utf-8")
        result = _invoke("run", smoke_task, "--run-dir", str(run_dir))
        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit), result.exception
        assert "driver" in result.output

    def test_resume_of_an_unseeded_stratified_draw_keeps_the_plan(self, smoke_task: str, tmp_path: Path) -> None:
        """The run id seeds the draw, so the resumed plan is the stored plan."""
        task = tmp_path / "strat.yaml"
        rows = "".join(f"    - {{id: r{i}, expected_skill: {'a' if i < 10 else 'b'}}}\n" for i in range(20))
        task.write_text(
            Path(smoke_task).read_text(encoding="utf-8").replace("task_id: agentless_smoke_test", "task_id: strat")
            + f"\ndataset:\n  rows:\n{rows}  sample_per_stratum: 1\n",
            encoding="utf-8",
        )
        run_dir = tmp_path / "run"
        first = _invoke("run", str(task), "--run-dir", str(run_dir))
        assert first.exit_code == 0, first.output
        resumed = _invoke("run", str(task), "--run-dir", str(run_dir), "--resume")
        assert resumed.exit_code == 0, resumed.output
        assert "already holds a different plan" not in " ".join(resumed.output.split())

    def test_resume_by_another_spelling_of_the_task_is_accepted(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run_dir = tmp_path / "run"
        assert _invoke("run", smoke_task, "--run-dir", str(run_dir)).exit_code == 0
        execution = _replicate(run_dir) / EXECUTION_JSON
        before = execution.stat().st_mtime_ns
        smoke = Path(smoke_task)
        monkeypatch.chdir(smoke.parent)
        result = _invoke("run", f"../{smoke.parent.name}/./{smoke.name}", "--run-dir", str(run_dir), "--resume")
        assert result.exit_code == 0, result.output
        assert execution.stat().st_mtime_ns == before


class TestExecute:
    def test_execute_runs_the_task_but_grades_nothing(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("execute", smoke_task, "--run-dir", str(tmp_path / "run"))
        assert result.exit_code == 0, result.output
        replicate = _replicate(tmp_path / "run")
        assert (replicate / EXECUTION_JSON).exists()
        assert not (replicate / GRADES_JSONL).exists()

    def test_execute_run_json_reports_ungraded_not_failed(self, smoke_task: str, tmp_path: Path) -> None:
        _invoke("execute", smoke_task, "--run-dir", str(tmp_path / "run"))
        index = RunStore(tmp_path / "run", redactor=Redactor()).reindex()
        assert (index.tallies.run.ungraded, index.tallies.run.failed) == (1, 0)

    def test_run_still_grades_the_same_task(self, smoke_task: str, tmp_path: Path) -> None:
        _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"))
        assert (_replicate(tmp_path / "run") / GRADES_JSONL).exists()

    def test_execute_still_exits_zero_with_every_row_ungraded(self, smoke_task: str, tmp_path: Path) -> None:
        assert _invoke("execute", smoke_task, "--run-dir", str(tmp_path / "run")).exit_code == 0

    def test_both_commands_call_the_shared_pipeline(self, smoke_task: str, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[frozenset[str]] = []

        def recording(phases: frozenset[str], **_: Any) -> None:
            calls.append(phases)

        monkeypatch.setattr(run_command_module, "run_pipeline", recording)
        _invoke("run", smoke_task)
        _invoke("execute", smoke_task)
        assert calls == [frozenset({"execute", "grade"}), frozenset({"execute"})]

    def test_execute_exposes_run_flags_minus_the_refused_one(self) -> None:
        commands = typer.main.get_command(app).commands  # type: ignore[attr-defined]

        def flags(name: str) -> set[str]:
            return {flag for param in commands[name].params for flag in param.opts}

        assert flags("run") - flags("execute") == {"--allow-host-grading", "--junit-xml"}
        assert flags("execute") <= flags("run")
        run_params = list(inspect.signature(run_command_module.run_tasks).parameters)
        execute_params = list(inspect.signature(run_command_module.execute_tasks).parameters)
        assert [name for name in run_params if name not in {"allow_host_grading", "junit_xml"}] == execute_params

    def test_execute_help_explains_the_refused_flags(self) -> None:
        result = runner.invoke(app, ["execute", "--help"], env={"COLUMNS": "200"})
        assert "--allow-host-grading" in result.output
        assert "simulation tasks" in result.output

    def test_execute_refuses_a_dialog_task(self) -> None:
        simulated = str(REPO / "tasks" / "python_cli_simulated_judged" / "echo_simulated_judged.yaml")
        result = _invoke("execute", simulated, "--run-dir", "unused")
        assert result.exit_code == 2
        assert "simulated dialog" in result.output


class TestTheTypeFlag:
    def test_cli_rejects_invalid_type(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "--type", "nonesuch")
        assert result.exit_code == 1
        assert "nonesuch" in result.output

    def test_cli_rejects_unsupported_agent_kind(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "-T", "definitely-not-a-kind")
        assert result.exit_code == 1
        assert "claude-code" in result.output, "the refusal lists the kinds that are installed"

    def test_cli_accepts_known_type(self, smoke_task: str, tmp_path: Path) -> None:
        assert _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "--type", "none").exit_code == 0

    def test_cli_allows_codex_with_any_backend(self, tmp_path: Path) -> None:
        result = _invoke("plan", str(REPO / "tasks" / "agents" / "codex_hello_world.yaml"))
        assert result.exit_code in (0, 1)
        assert "Traceback" not in result.output


class TestTheBackendFlag:
    def test_backend_flag_reaches_the_plan_options(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Was ``test_backend_flag_syncs_api_backend_env``: the plan options carry it; no env write."""
        seen: list[Any] = []
        real = compile_module.compile_plan

        def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["options"].backend)
            return real(*args, **kwargs)

        monkeypatch.setattr(compile_module, "compile_plan", recording)
        monkeypatch.delenv("API_BACKEND", raising=False)
        _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "--backend", "bedrock")
        assert seen == [ApiBackend.BEDROCK]
        assert "API_BACKEND" not in os.environ

    def test_no_backend_flag_leaves_the_backend_unset(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Any] = []
        real = compile_module.compile_plan

        def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["options"].backend)
            return real(*args, **kwargs)

        monkeypatch.setattr(compile_module, "compile_plan", recording)
        _invoke("run", smoke_task, "--run-dir", str(tmp_path / "a"))
        _invoke("run", smoke_task, "--run-dir", str(tmp_path / "b"), "-b", "DIRECT")
        assert seen == [None, ApiBackend.DIRECT]

    def test_a_litellm_run_refuses_a_proxy_that_does_not_answer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_: object, **__: object) -> None:
            pytest.fail("the run started")

        monkeypatch.setattr(run_command_module, "run", fail)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("LITELLM_BASE_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("LITELLM_AUTH_TOKEN", "x")
        monkeypatch.setenv("LITELLM_MODEL", "claude-haiku-4-5-20251001")
        task_file = tmp_path / "t.yaml"
        task_file.write_text(
            "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: claude-code}\n"
            + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
            encoding="utf-8",
        )
        result = _invoke("run", str(task_file), "--backend", "litellm", "--run-dir", str(tmp_path / "run"))
        assert result.exit_code == 2, result.output
        assert "http://127.0.0.1:1/health/liveliness" in result.output
        assert not (tmp_path / "run").exists(), "refused before anything was written"

    def test_the_proxy_refusal_comes_before_the_other_refusals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`refuse_dead_proxy` runs before `admit`: with two tasks and --workspace-dir, the proxy is named."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("LITELLM_BASE_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("LITELLM_AUTH_TOKEN", "x")
        monkeypatch.setenv("LITELLM_MODEL", "claude-haiku-4-5-20251001")
        files = []
        for name in ("a", "b"):
            task_file = tmp_path / f"{name}.yaml"
            task_file.write_text(
                f"task_id: {name}\ndescription: d\ninitial_prompt: go\nagent: {{type: claude-code}}\n"
                + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
                encoding="utf-8",
            )
            files.append(str(task_file))
        result = _invoke(
            "run",
            *files,
            "--backend",
            "litellm",
            "--workspace-dir",
            str(tmp_path / "ws"),
            "--run-dir",
            str(tmp_path / "run"),
        )
        assert result.exit_code == 2, result.output
        assert "health/liveliness" in result.output
        assert "exactly one resolved task" not in result.output
        assert not (tmp_path / "run").exists()


class TestThePlanFilters:
    @pytest.mark.parametrize("command", ["run", "execute"])
    @pytest.mark.parametrize(
        ("flags", "field", "expected"),
        [
            (("--tags", "a,b"), "include_tags", frozenset({"a", "b"})),
            (("--exclude-tags", "a"), "exclude_tags", frozenset({"a"})),
            (("--include-skipped",), "include_skipped", True),
            (("--sample", "1"), "max_rows", 1),
            (("--sample-per-stratum", "1"), "sample_per_stratum", 1),
            ((), "include_tags", None),
            ((), "exclude_tags", None),
            ((), "include_skipped", False),
            ((), "max_rows", None),
            ((), "sample_per_stratum", None),
        ],
    )
    def test_each_filter_flag_reaches_the_plan_options(
        self,
        smoke_task: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        command: str,
        flags: tuple[str, ...],
        field: str,
        expected: object,
    ) -> None:
        """A filter that plans nothing still records the options: the compile runs before its result is read."""
        seen: list[PlanOptions] = []
        real = compile_module.compile_plan

        def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["options"])
            return real(*args, **kwargs)

        monkeypatch.setattr(compile_module, "compile_plan", recording)
        _invoke(command, smoke_task, "--run-dir", str(tmp_path / "run"), *flags)
        assert [getattr(options, field) for options in seen] == [expected]

    def test_tag_set_splits_strips_and_drops_blanks(self) -> None:
        assert run_command_module._tag_set(" a, ,b,") == frozenset({"a", "b"})
        assert run_command_module._tag_set(None) is None
        assert run_command_module._tag_set("") is None


class TestTheStrictFlag:
    @pytest.mark.parametrize("command", ["run", "execute"])
    def test_strict_reaches_the_plan_options(
        self, smoke_task: str, command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[bool] = []
        real = compile_module.compile_plan

        def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["options"].strict)
            return real(*args, **kwargs)

        monkeypatch.setattr(compile_module, "compile_plan", recording)
        _invoke(command, smoke_task, "--run-dir", str(tmp_path / "a"))
        _invoke(command, smoke_task, "--run-dir", str(tmp_path / "b"), "--strict")
        assert seen == [False, True]

    def test_an_ignored_input_is_printed_once_with_its_replicate_count(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        body = (
            "description: d\ninitial_prompt: go\nagent: {type: codex, permission_mode: acceptEdits}\n"
            + "success_criteria: [{type: file_exists, path: x, description: x}]\n"
        )
        files = []
        for task_id in ("one", "two"):
            files.append(tmp_path / f"{task_id}.yaml")
            files[-1].write_text(f"task_id: {task_id}\n" + body, encoding="utf-8")
        options = RunOptions(plan=PlanOptions(environ={}, cwd=tmp_path))
        run_command_module._compile(options, _keyed_session(tmp_path), files=files, experiment=None, resumed=None)
        lines = [line for line in capsys.readouterr().err.splitlines() if "ignored" in line]
        assert lines == [
            "warning: agent.permission_mode ignored (set by task): agent.permission_mode is set but the 'codex' "
            + "harness does not support it (see docs/agents/HARNESS_PARITY.md). Remove the field, or move it under "
            + "by_type.<kind> in the experiment for a harness that honors it (antigravity, claude-code, grok-build, "
            + "opencode, pi). Pass --strict to refuse it. (2 replicate(s))"
        ]


def _copy(smoke_task: str, path: Path, task_id: str, *, extra: str = "", criteria: str | None = None) -> Path:
    """The smoke task as ``path`` with its own ``task_id``, ``extra`` appended, its criteria replaced."""
    text = Path(smoke_task).read_text(encoding="utf-8").replace("task_id: agentless_smoke_test", f"task_id: {task_id}")
    if criteria is not None:
        text = text[: text.index("success_criteria:")] + f"success_criteria: {criteria}\n"
    path.write_text(text + extra, encoding="utf-8")
    return path


def _schema_bad(smoke_task: str, tmp_path: Path) -> Path:
    return _copy(smoke_task, tmp_path / "schema_bad.yaml", "schema_bad", extra="agnet: {}\n")


def _semantic_bad(smoke_task: str, tmp_path: Path) -> Path:
    criteria = '[{"type": "run_command", "description": "d", "command": "python $TASK_DIR/check.py"}]'
    return _copy(smoke_task, tmp_path / "semantic_bad.yaml", "semantic_bad", criteria=criteria)


def _refused_rows(run_dir: Path) -> list[dict[str, Any]]:
    return [
        row
        for row in json.loads((run_dir / RUN_JSON).read_text(encoding="utf-8"))["rows"]
        if row["outcome"] == "REFUSED"
    ]


class TestARefusedTaskFile:
    """`run` and `execute` record a task file the plan refuses as an error row and run the rest."""

    def test_run_records_each_refused_file_and_runs_the_rest(self, smoke_task: str, tmp_path: Path) -> None:
        schema_bad, semantic_bad = _schema_bad(smoke_task, tmp_path), _semantic_bad(smoke_task, tmp_path)
        run_dir = tmp_path / "run"
        result = _invoke("run", smoke_task, str(schema_bad), str(semantic_bad), "--run-dir", str(run_dir))
        assert result.exit_code == 1, result.output
        assert "rows 3  succeeded 1  failed 0  error 2" in result.stdout
        stderr = result.stderr.splitlines()
        assert "2 task file(s) refused at plan; their 2 row(s) are errors" in stderr
        assert str(schema_bad) in result.stderr
        assert str(semantic_bad) in result.stderr
        assert "TaskResolutionError" in result.stderr
        assert any(line.startswith("tip (task_invalid): ") for line in stderr)
        assert stderr[-1] == "exit 1: 2 row(s) error"
        refused = _refused_rows(run_dir)
        assert sorted(row["task_path"] for row in refused) == [str(schema_bad), str(semantic_bad)]
        run_json = json.loads((run_dir / RUN_JSON).read_text(encoding="utf-8"))
        statuses = {result["task_id"]: result["status"] for result in run_json["task_results"]}
        assert [statuses[row["task_id"]] for row in refused] == ["ERROR", "ERROR"]

    def test_execute_records_a_refused_file_too(self, smoke_task: str, tmp_path: Path) -> None:
        schema_bad, run_dir = _schema_bad(smoke_task, tmp_path), tmp_path / "run"
        result = _invoke("execute", smoke_task, str(schema_bad), "--run-dir", str(run_dir))
        assert result.exit_code == 1, result.output
        stderr = result.stderr.splitlines()
        assert "1 task file(s) refused at plan; their 1 row(s) are errors" in stderr
        assert stderr[-1] == "exit 1: 1 row(s) error"
        assert [row["task_path"] for row in _refused_rows(run_dir)] == [str(schema_bad)]

    def test_plan_still_refuses_the_same_files(self, smoke_task: str, tmp_path: Path) -> None:
        result = _invoke("plan", smoke_task, str(_schema_bad(smoke_task, tmp_path)))
        assert result.exit_code == 1, result.output
        assert "nothing was planned" in result.output

    def test_strict_refuses_more_files_the_same_way(self, smoke_task: str, tmp_path: Path) -> None:
        legacy = str(_copy(smoke_task, tmp_path / "legacy.yaml", "legacy", extra="max_iterations: 3\n"))
        lenient = _invoke("run", smoke_task, legacy, "--run-dir", str(tmp_path / "lenient"))
        assert lenient.exit_code == 0, lenient.output
        assert "warning: max_iterations ignored (set by task)" in lenient.stderr
        strict = _invoke("run", smoke_task, legacy, "--run-dir", str(tmp_path / "strict"), "--strict")
        assert strict.exit_code == 1, strict.output
        assert "rows 2  succeeded 1  failed 0  error 1" in strict.stdout
        assert [row["task_path"] for row in _refused_rows(tmp_path / "strict")] == [legacy]

    def test_a_resume_over_the_same_files_continues(self, smoke_task: str, tmp_path: Path) -> None:
        schema_bad, run_dir = str(_schema_bad(smoke_task, tmp_path)), str(tmp_path / "run")
        assert _invoke("run", smoke_task, schema_bad, "--run-dir", run_dir).exit_code == 1
        resumed = _invoke("run", smoke_task, schema_bad, "--run-dir", run_dir, "--resume")
        assert resumed.exit_code == 1, resumed.output
        assert "different plan" not in resumed.output
        assert "already done" in resumed.output

    @pytest.mark.parametrize(
        ("case", "refusal"),
        [
            ("every-file-refused", "nothing was planned"),
            ("one-id-twice-beside-a-refused-file", "Duplicate task IDs found"),
            ("an-experiment-that-is-not-yaml", "Failed to load experiment"),
        ],
    )
    def test_what_still_stops_the_run(self, smoke_task: str, tmp_path: Path, case: str, refusal: str) -> None:
        schema_bad, run_dir = str(_schema_bad(smoke_task, tmp_path)), tmp_path / "run"
        args = {
            "every-file-refused": [schema_bad, str(_semantic_bad(smoke_task, tmp_path))],
            "one-id-twice-beside-a-refused-file": [
                smoke_task,
                str(_copy(smoke_task, tmp_path / "twin.yaml", "agentless_smoke_test")),
                schema_bad,
            ],
            "an-experiment-that-is-not-yaml": [smoke_task, schema_bad, "-e", str(_not_yaml(tmp_path))],
        }[case]
        result = _invoke("run", *args, "--run-dir", str(run_dir))
        assert result.exit_code == 1, result.output
        assert isinstance(result.exception, SystemExit), result.exception
        assert refusal in result.output
        assert not run_dir.exists()


def _not_yaml(tmp_path: Path) -> Path:
    path = tmp_path / "experiment.yaml"
    path.write_text("variants: [\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("command", ["run", "execute"])
def test_the_command_publishes_run_md(smoke_task: str, command: str, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    result = _invoke(command, smoke_task, "--run-dir", str(run_dir))
    assert result.exit_code == 0, result.output
    assert "| agentless_smoke_test |" in (run_dir / RUN_MD).read_text(encoding="utf-8")


def _keyed_session(tmp_path: Path) -> Session:
    """A pure session with a direct-route key, so no task is refused for a credential."""
    return Session.from_environ({}, settings=Settings(anthropic_api_key="test-key"), host_home=tmp_path)


def test_run_prints_a_mount_warning_before_it_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`run` renders the plan only on a refusal, so a sensitive mount is warned about here."""
    monkeypatch.setattr(host, "POSIX", True)
    monkeypatch.setenv("HOME", str(tmp_path))
    task_file = tmp_path / "t.yaml"
    task_file.write_text(
        "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: claude-code}\n"
        + "sandbox: {driver: docker, docker: {extra_mounts: ['/etc:/data']}}\n"
        + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
        encoding="utf-8",
    )
    options = RunOptions(plan=PlanOptions(environ={}, cwd=tmp_path))
    run_command_module._compile(options, _keyed_session(tmp_path), files=[task_file], experiment=None, resumed=None)
    assert "warning: sandbox.docker.extra_mounts[0] mounts '/etc'" in capsys.readouterr().err


def test_run_prints_no_warning_for_an_agent_judge_under_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under docker the agent judge runs in its own container, so `run` warns about nothing."""
    monkeypatch.setattr(host, "POSIX", True)
    task_file = tmp_path / "t.yaml"
    task_file.write_text(
        "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: claude-code}\n"
        + "sandbox: {driver: docker}\n"
        + "success_criteria: [{type: agent_judge, description: j, prompt: p}]\n",
        encoding="utf-8",
    )
    options = RunOptions(plan=PlanOptions(environ={}, cwd=tmp_path))
    run_command_module._compile(options, _keyed_session(tmp_path), files=[task_file], experiment=None, resumed=None)
    assert "warning:" not in capsys.readouterr().err


def test_run_prints_the_workspace_json_schema_warning_before_it_executes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`run` warns, as `plan` does, that the agent can rewrite a workspace ``json_schema``."""
    task_file = tmp_path / "t.yaml"
    task_file.write_text(
        "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: claude-code}\n"
        + "success_criteria: [{type: json_check, description: j, path: x.json, json_schema: s.json}]\n",
        encoding="utf-8",
    )
    options = RunOptions(plan=PlanOptions(environ={}, cwd=tmp_path))
    run_command_module._compile(options, _keyed_session(tmp_path), files=[task_file], experiment=None, resumed=None)
    assert f"warning: {JSON_SCHEMA_IN_WORKSPACE_WARNING.format(index=0, path='s.json')}" in capsys.readouterr().err


def test_the_driver_choices_are_the_schema_s() -> None:
    assert {driver.value for driver in run_command_module.SandboxDriver} == set(get_args(SandboxDriverName))


def test_a_refusal_is_on_stderr(tmp_path: Path) -> None:
    task_file = tmp_path / "t.yaml"
    task_file.write_text(
        "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: none}\nmax_iterations: 2\n"
        + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
        encoding="utf-8",
    )
    result = _invoke("run", str(task_file), "--strict", "--run-dir", str(tmp_path / "run"))
    assert result.exit_code == 1
    assert "TaskDefinitionError" in result.stderr
    assert "TaskDefinitionError" not in result.stdout


REMOVED_RUN_OPTIONS = {
    "--logging-dir": "use --run-dir (records) or --log-file (the log)",
    "--artifacts-dir": "use --workspace-dir",
}


@pytest.mark.parametrize("option", sorted(REMOVED_RUN_OPTIONS))
@pytest.mark.parametrize("command", ["run", "execute"])
def test_a_removed_option_is_refused_with_its_replacement(command: str, option: str, smoke_task: str) -> None:
    result = runner.invoke(app, [command, smoke_task, option, "d", "--run-dir", "unused"], env={"COLUMNS": "200"})
    assert result.exit_code == 2, result.output
    assert f"Invalid value for '{option}': was removed in 0.20; {REMOVED_RUN_OPTIONS[option]}" in unstyle(result.output)
