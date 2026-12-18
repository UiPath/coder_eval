"""``coder-eval evaluate`` end to end: a directory, a stored replicate, a whole run.

Also the CLI half of grading a stored run: a second
grade line on a stored run, an edited task file over a paid run, a run root, the
recorded-commands refusal, and ``--allow-host-grading`` reaching the pipeline.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.cli.evaluate_command import _report
from coder_eval.grading.checkers import result
from coder_eval.pipeline import run as run_module
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import EXECUTION_JSON, GRADES_JSONL, RUN_MD
from coder_eval.pipeline.run_store import RunStore
from coder_eval.resolve.checks import LIMITS_TIMEOUT_WARNING
from coder_eval.schema.inputs.criteria import FileExistsCriterion
from coder_eval.schema.records.common import Outcome
from tests import factories
from tests.hermetic import shell_python


runner = CliRunner()

TASK = """task_id: evaluate_me
description: grade a directory
{agent}pre_run: []
success_criteria:
{criteria}"""

EXISTS = """  - type: file_exists
    path: {path}
    description: {path} exists
    weight: {weight}
"""


def _task(tmp_path: Path, *criteria: str, agent: str = "agent:\n  type: none\n", name: str = "task.yaml") -> Path:
    path = tmp_path / name
    path.write_text(TASK.format(agent=agent, criteria="".join(criteria)), encoding="utf-8")
    return path


def _exists(path: str, weight: float = 1.0) -> str:
    return EXISTS.format(path=path, weight=weight)


def _work(tmp_path: Path, *files: str) -> Path:
    directory = tmp_path / "work"
    directory.mkdir(exist_ok=True)
    for name in files:
        (directory / name).write_text("x", encoding="utf-8")
    return directory


def _evaluate(*args: str) -> Any:
    return runner.invoke(app, ["evaluate", *args])


class TestADirectory:
    def test_evaluate_command_success(self, tmp_path: Path) -> None:
        result = _evaluate(
            str(_task(tmp_path, _exists("out.txt"))), str(_work(tmp_path, "out.txt")), "--run-dir", str(tmp_path / "r")
        )
        assert result.exit_code == 0, result.output
        assert "PASS  file_exists" in result.output

    def test_evaluate_command_defaults_agent_type_when_missing(self, tmp_path: Path) -> None:
        """No `agent:` block: the default experiment's kind resolves, and no agent runs anyway."""
        task = _task(tmp_path, _exists("out.txt"), agent="initial_prompt: write out.txt\n")
        result = _evaluate(str(task), str(_work(tmp_path, "out.txt")), "--run-dir", str(tmp_path / "r"))
        assert result.exit_code == 0, result.output

    @pytest.mark.parametrize(("flag", "kept"), [("--preserve", True), ("--no-preserve", False), ("-P", False)])
    def test_evaluate_command_maps_preserve_to_mode(self, tmp_path: Path, flag: str, kept: bool) -> None:
        task = _task(tmp_path, _exists("out.txt"))
        result = _evaluate(str(task), str(_work(tmp_path, "out.txt")), "--copy", flag, "--run-dir", str(tmp_path / "r"))
        assert result.exit_code == 0, result.output
        store = RunStore(tmp_path / "r", redactor=Redactor())
        assert store.artifacts_dir(store.read_plan().tasks[0].key).exists() is kept

    def test_evaluate_command_failure(self, tmp_path: Path) -> None:
        result = _evaluate(
            str(_task(tmp_path, _exists("out.txt"))), str(_work(tmp_path)), "--run-dir", str(tmp_path / "r")
        )
        assert result.exit_code == 1
        assert "FAIL  file_exists" in result.output

    def test_evaluate_command_informational_criterion_does_not_fail_exit(self, tmp_path: Path) -> None:
        task = _task(tmp_path, _exists("out.txt"), _exists("missing.txt", weight=0.0))
        result = _evaluate(str(task), str(_work(tmp_path, "out.txt")), "--run-dir", str(tmp_path / "r"))
        assert result.exit_code == 0, result.output
        assert "INFO  file_exists" in result.output

    def test_evaluate_command_invalid_task_file(self, tmp_path: Path) -> None:
        broken = tmp_path / "broken.yaml"
        broken.write_text("task_id: [not, valid\n", encoding="utf-8")
        result = _evaluate(str(broken), str(_work(tmp_path)), "--run-dir", str(tmp_path / "r"))
        assert result.exit_code == 1

    def test_evaluate_command_invalid_work_dir(self, tmp_path: Path) -> None:
        result = _evaluate(str(_task(tmp_path, _exists("out.txt"))), str(tmp_path / "nowhere"))
        assert result.exit_code == 1
        assert "not a directory" in result.output

    def test_evaluate_command_multiple_criteria(self, tmp_path: Path) -> None:
        task = _task(tmp_path, _exists("a.txt"), _exists("b.txt"))
        result = _evaluate(str(task), str(_work(tmp_path, "a.txt")), "--run-dir", str(tmp_path / "r"))
        assert result.exit_code == 1
        assert "PASS  file_exists  a.txt exists" in result.output
        assert "FAIL  file_exists  b.txt exists" in result.output


class TestTheCriteriaTable:
    """`_report` shows the one mark every surface shows (`reports/row_facts.criterion_mark`)."""

    def test_a_gating_not_evaluated_result_is_not_a_failure(self, capsys: pytest.CaptureFixture[str]) -> None:
        criterion = FileExistsCriterion(description="judged", path="a.txt")
        skipped = result(criterion, score=None, status="not_evaluated", details="(skipped: enabled=false)")
        _report(factories.grade(criteria=[skipped]), Path("work"))
        out = capsys.readouterr().out
        assert "  NOT EVALUATED  file_exists  judged" in out
        assert "FAIL" not in out
        assert ">" not in out

    def test_a_diagnostic_failure_shows_its_reason(self, capsys: pytest.CaptureFixture[str]) -> None:
        criterion = FileExistsCriterion(description="kept", path="a.txt")
        failed = result(criterion, score=0.0, details="no a.txt")
        _report(factories.grade(criteria=[], diagnostics=[failed]), Path("work"))
        assert "  DIAGNOSTIC FAIL  file_exists  kept\n        > no a.txt" in capsys.readouterr().out


class TestTheShapes:
    def test_a_lone_task_file_is_refused_with_the_fix(self, tmp_path: Path) -> None:
        result = _evaluate(str(_task(tmp_path, _exists("out.txt"))))
        assert result.exit_code == 2
        assert "pass both" in _flat(result.output)

    def test_workspace_outside_a_run_directory_is_refused(self, tmp_path: Path) -> None:
        args = [str(_task(tmp_path, _exists("out.txt"))), str(_work(tmp_path)), "--workspace", str(tmp_path)]
        result = _evaluate(*args)
        assert result.exit_code == 2
        assert "--workspace applies to a run directory only" in _flat(result.output)

    def test_workspace_over_a_run_root_is_refused(self, smoke_task: str, tmp_path: Path) -> None:
        """One directory graded as every replicate would append the same verdict to each."""
        result = _evaluate(str(_ran(tmp_path, smoke_task)), "--workspace", str(tmp_path))
        assert result.exit_code == 2
        assert "not the run root" in _flat(result.output)


def _flat(output: str) -> str:
    """The output with Rich's panel wrapping undone, so a phrase is found whatever the width."""
    return " ".join(output.replace("│", " ").split())


def _ran(tmp_path: Path, task: str, command: str = "execute") -> Path:
    run_dir = tmp_path / "run"
    assert runner.invoke(app, [command, task, "--run-dir", str(run_dir)]).exit_code == 0
    return run_dir


def _replicate(run_dir: Path) -> Path:
    store = RunStore(run_dir, redactor=Redactor())
    return store.replicate_dir(store.read_plan().tasks[0].key)


class TestAStoredRun:
    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_a_replicate_gets_a_second_grade_line(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task, command="run")
        result = _evaluate(str(_replicate(run_dir)))
        assert result.exit_code == 0, result.output
        assert len((_replicate(run_dir) / GRADES_JSONL).read_text(encoding="utf-8").splitlines()) == 2

    def test_an_edited_task_file_over_a_paid_run_flips_the_verdict(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        edited = tmp_path / "edited.yaml"
        edited.write_text(
            Path(smoke_task).read_text(encoding="utf-8").replace("path: proof.txt", "path: never.txt"), encoding="utf-8"
        )
        result = _evaluate(str(edited), str(_replicate(run_dir)))
        assert result.exit_code == 1, result.output
        assert "FAIL  file_exists" in result.output

    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_a_run_root_grades_every_executed_row(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        result = _evaluate(str(run_dir))
        assert result.exit_code == 0, result.output
        assert (_replicate(run_dir) / GRADES_JSONL).exists()

    def test_a_recorded_run_command_is_refused_without_consent(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        task = tmp_path / "commands.yaml"
        command = json.dumps(shell_python("import os,sys; sys.exit(not os.path.isfile('proof.txt'))"))
        task.write_text(
            Path(smoke_task)
            .read_text(encoding="utf-8")
            .replace(
                "success_criteria:\n",
                f"success_criteria:\n  - type: run_command\n    command: {command}\n    description: proof\n",
            ),
            encoding="utf-8",
        )
        run_dir = _ran(tmp_path, str(task))
        refused = _evaluate(str(_replicate(run_dir)))
        assert refused.exit_code == 1
        assert "--allow-recorded-commands" in refused.output
        allowed = _evaluate(str(_replicate(run_dir)), "--allow-recorded-commands")
        assert allowed.exit_code == 0, allowed.output

    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_allow_host_grading_reaches_the_pipeline(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[bool] = []
        real = run_module.grade_stored

        async def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["allow_host_grading"])
            return await real(*args, **kwargs)

        monkeypatch.setattr(run_module, "grade_stored", recording)
        run_dir = _ran(tmp_path, smoke_task)
        result = _evaluate(str(_replicate(run_dir)), "--allow-host-grading")
        assert result.exit_code == 0, result.output
        assert seen == [True]

    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_a_stored_grade_reads_the_credential_free_environ(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A run directory is untrusted input: its grade never sees the shell's credentials."""
        seen: list[dict[str, str]] = []
        real = run_module.grade_stored

        async def recording(*args: Any, **kwargs: Any) -> Any:
            seen.append(dict(kwargs["environ"]))
            return await real(*args, **kwargs)

        monkeypatch.setattr(run_module, "grade_stored", recording)
        run_dir = _ran(tmp_path, smoke_task)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-" + "e" * 30)
        result = _evaluate(str(_replicate(run_dir)))
        assert result.exit_code == 0, result.output
        assert len(seen) == 1
        assert "ANTHROPIC_API_KEY" not in seen[0]

    @pytest.mark.parametrize("flag", ["--in-place", "--copy"])
    def test_in_place_or_copy_on_a_run_directory_is_refused(self, smoke_task: str, tmp_path: Path, flag: str) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        result = _evaluate(str(_replicate(run_dir)), flag)
        assert result.exit_code == 2
        assert "graded on an unfiltered copy" in _flat(result.output)

    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_run_dir_is_ignored_for_a_stored_run_with_a_warning(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        result = _evaluate(str(_replicate(run_dir)), "--run-dir", str(tmp_path / "elsewhere"))
        assert result.exit_code == 0, result.output
        assert "--run-dir is ignored" in result.output
        assert not (tmp_path / "elsewhere").exists()

    @pytest.mark.parametrize(
        ("outcome", "shown"), [(Outcome.CRASHED, "ERROR"), (Outcome.ENDED_BEFORE_FIRST_TURN, "NOT_GRADED")]
    )
    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_a_row_that_ended_on_an_execution_fact_exits_one(
        self, smoke_task: str, tmp_path: Path, outcome: Outcome, shown: str
    ) -> None:
        """Its grade is the diagnostics, which never pass: grading cannot overturn the execution fact,
        and the line names the row's status, not the diagnostics' FAIL (arch#dialog)."""
        run_dir = _ran(tmp_path, smoke_task)
        store = RunStore(run_dir, redactor=Redactor())
        key = store.read_plan().tasks[0].key
        execution = store.load(key).execution
        assert execution is not None
        store.write_execution(key, execution.model_copy(update={"outcome": outcome}))
        result = _evaluate(str(_replicate(run_dir)))
        assert result.exit_code == 1, result.output
        assert f"\n{shown}  " in result.output, result.output

    def test_a_path_that_is_not_a_replicate_exits_one(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        stray = run_dir / "default" / "not-a-replicate"
        stray.mkdir(parents=True)
        (stray / "execution.json").write_text("{}", encoding="utf-8")
        result = _evaluate(str(stray))
        assert result.exit_code == 1
        assert "not a replicate directory" in _flat(result.output)

    def test_a_torn_execution_record_exits_one_naming_it(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        (_replicate(run_dir) / "execution.json").write_text("{", encoding="utf-8")
        result = _evaluate(str(_replicate(run_dir)))
        assert result.exit_code == 1
        assert "torn or unreadable execution.json" in result.output


class TestAWholeRun:
    """``evaluate <run_root>`` over mixed rows, and with a task file that plans only some of them."""

    @staticmethod
    def _two_tasks(tmp_path: Path, task: str) -> tuple[Path, Path, Path]:
        first = tmp_path / "first.yaml"
        second = tmp_path / "second.yaml"
        smoke = Path(task).read_text(encoding="utf-8")
        first.write_text(smoke.replace("task_id: agentless_smoke_test", "task_id: first"), encoding="utf-8")
        second.write_text(smoke.replace("task_id: agentless_smoke_test", "task_id: second"), encoding="utf-8")
        run_dir = tmp_path / "run"
        assert runner.invoke(app, ["execute", str(first), str(second), "--run-dir", str(run_dir)]).exit_code == 0
        return first, second, run_dir

    def test_a_pending_row_is_skipped_and_a_failed_build_fails_the_exit(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        _, _, run_dir = self._two_tasks(tmp_path, smoke_task)
        store = RunStore(run_dir, redactor=Redactor())
        first, second = (entry.key for entry in store.read_plan().tasks)
        (store.replicate_dir(first) / "execution.json").unlink()
        execution = store.load(second).execution
        assert execution is not None
        store.write_execution(second, execution.model_copy(update={"outcome": Outcome.BUILD_FAILED}))
        result = _evaluate(str(run_dir))
        assert result.exit_code == 1
        assert "1 planned replicate(s) hold no execution to grade; skipped" in _flat(result.output)
        assert "failed its build" in _flat(result.output)

    def test_a_task_file_over_a_whole_run_grades_only_its_own_task(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        first_file, _, run_dir = self._two_tasks(tmp_path, smoke_task)
        store = RunStore(run_dir, redactor=Redactor())
        first, second = (entry.key for entry in store.read_plan().tasks)
        result = _evaluate(str(first_file), str(run_dir))
        assert result.exit_code == 0, result.output
        assert "plans no such task; not graded" in _flat(result.output)
        assert store.load(first).grades
        assert store.load(second).grades == (), "another task's criteria are never appended to it"

    def test_a_task_file_over_an_unseeded_stratified_run_grades_the_stored_rows(
        self, smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The run id seeds the draw, so the task file compiles under the stored run's stamp."""
        monkeypatch.chdir(tmp_path)
        task = tmp_path / "strat.yaml"
        rows = "".join(f"    - {{id: r{i}, expected_skill: {'a' if i < 10 else 'b'}}}\n" for i in range(20))
        task.write_text(
            Path(smoke_task).read_text(encoding="utf-8").replace("task_id: agentless_smoke_test", "task_id: strat")
            + f"\ndataset:\n  rows:\n{rows}  sample_per_stratum: 1\n",
            encoding="utf-8",
        )
        run_dir = tmp_path / "run"
        assert runner.invoke(app, ["execute", str(task), "--run-dir", str(run_dir)]).exit_code == 0
        result = _evaluate(str(task), str(run_dir))
        assert result.exit_code == 0, result.output
        assert "plans no such task" not in _flat(result.output)
        store = RunStore(run_dir, redactor=Redactor())
        assert all(store.load(entry.key).grades for entry in store.read_plan().tasks)


@pytest.mark.usefixtures("in_smoke_checkout")
def test_evaluating_a_run_directory_publishes_run_md(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _ran(tmp_path, smoke_task)
    (run_dir / RUN_MD).unlink()
    result = _evaluate(str(run_dir))
    assert result.exit_code == 0, result.output
    assert "| agentless_smoke_test | SUCCESS |" in (run_dir / RUN_MD).read_text(encoding="utf-8")


def test_evaluating_a_directory_publishes_into_the_store_it_created(tmp_path: Path) -> None:
    run_dir = tmp_path / "r"
    result = _evaluate(
        str(_task(tmp_path, _exists("out.txt"))), str(_work(tmp_path, "out.txt")), "--run-dir", str(run_dir)
    )
    assert result.exit_code == 0, result.output
    assert (run_dir / RUN_MD).is_file()


def test_a_directory_grade_prints_the_plans_warnings_as_run_does(tmp_path: Path) -> None:
    task = _task(tmp_path, _exists("out.txt"))
    task.write_text(
        task.read_text(encoding="utf-8") + "sandbox:\n  limits:\n    timeout: 30\nmax_iterations: 2\n", encoding="utf-8"
    )
    result = _evaluate(str(task), str(_work(tmp_path, "out.txt")), "--run-dir", str(tmp_path / "r"))
    assert result.exit_code == 0, result.output
    stderr = result.stderr.splitlines()
    assert f"warning: {LIMITS_TIMEOUT_WARNING}" in stderr
    (ignored,) = [line for line in stderr if "ignored" in line]
    assert ignored.startswith("warning: max_iterations ignored (set by task): ")
    assert ignored.endswith(" (1 replicate(s))")


def test_a_missing_directory_is_refused_before_the_task_compiles(tmp_path: Path) -> None:
    task = tmp_path / "broken.yaml"
    task.write_text("task_id: [not, a, string]\n", encoding="utf-8")
    missing = tmp_path / "absent"
    result = _evaluate(str(task), str(missing))
    assert result.exit_code == 1
    assert result.stderr.strip() == f"{missing} is not a directory to grade"


class TestAStoredTargetThatIsNoReplicate:
    def test_a_run_directory_outside_any_run_is_refused(self, tmp_path: Path) -> None:
        replicate = tmp_path / "loose" / "00"
        replicate.mkdir(parents=True)
        (replicate / "execution.json").write_text("{}", encoding="utf-8")
        result = _evaluate(str(replicate))
        assert result.exit_code == 1
        assert result.stderr.strip() == f"{replicate} is not inside a run directory (no plan.json above it)"

    def test_a_directory_too_shallow_for_a_replicate_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "run").mkdir()
        (tmp_path / "run" / "plan.json").write_text("{}", encoding="utf-8")
        shallow = tmp_path / "run" / "v" / "00"
        shallow.mkdir(parents=True)
        (shallow / "execution.json").write_text("{}", encoding="utf-8")
        result = _evaluate(str(shallow))
        assert result.exit_code == 1
        assert result.stderr.strip() == (
            f"{shallow} is not a replicate directory of {tmp_path / 'run'} (<variant>/<task>/<NN>)"
        )


class TestTheRefusalTexts:
    """Only a stored run that cannot be read is "not a readable run"; a store refusal is its own message."""

    def test_a_run_root_whose_plan_does_not_parse_is_not_a_readable_run(self, tmp_path: Path) -> None:
        root = tmp_path / "run"
        root.mkdir()
        (root / "plan.json").write_text("{}", encoding="utf-8")
        result = _evaluate(str(root))
        assert result.exit_code == 1
        assert result.stderr.startswith(f"{root} is not a readable run: ")

    def test_a_run_dir_that_holds_another_plan_is_the_stores_own_message(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "r"
        first = _evaluate(
            str(_task(tmp_path, _exists("out.txt"))), str(_work(tmp_path, "out.txt")), "--run-dir", str(run_dir)
        )
        assert first.exit_code == 0, first.output
        other = _task(tmp_path, _exists("other.txt"), name="other.yaml")
        result = _evaluate(str(other), str(_work(tmp_path)), "--run-dir", str(run_dir))
        assert result.exit_code == 1
        assert "is not a readable run" not in result.stderr
        assert str(run_dir) in result.stderr


class TestTheEpilogue:
    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_the_tables_come_before_the_tally_and_the_run_directory_is_last(
        self, smoke_task: str, tmp_path: Path
    ) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        result = _evaluate(str(_replicate(run_dir)))
        assert result.exit_code == 0, result.output
        lines = result.stdout.splitlines()
        tally = next(index for index, line in enumerate(lines) if line.startswith("rows 1 "))
        assert any(line.startswith("PASS  ") for line in lines[:tally]), "each key's table comes first"
        assert lines[tally + 1] == f"report: {run_dir / RUN_MD}"
        assert lines[-1] == str(run_dir)
        assert "pass rate 100.0% (1/1 graded)" in result.stderr

    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_one_replicate_of_a_run_reports_only_itself(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = tmp_path / "run"
        ran = runner.invoke(app, ["execute", smoke_task, "--repeats", "2", "--run-dir", str(run_dir)])
        assert ran.exit_code == 0, ran.output
        store = RunStore(run_dir, redactor=Redactor())
        first, second = (entry.key for entry in store.read_plan().tasks)
        (store.replicate_dir(second) / EXECUTION_JSON).unlink()
        result = _evaluate(str(store.replicate_dir(first)))
        assert result.exit_code == 0, result.output
        assert any(line.startswith("rows 1  succeeded 1 ") for line in result.stdout.splitlines())

    def test_a_directory_ends_with_the_same_epilogue(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "r"
        result = _evaluate(str(_task(tmp_path, _exists("out.txt"))), str(_work(tmp_path)), "--run-dir", str(run_dir))
        assert result.exit_code == 1, result.output
        lines = result.stdout.splitlines()
        assert lines[-1] == str(run_dir)
        assert f"report: {run_dir / RUN_MD}" in lines
        assert result.stderr.splitlines()[-1] == "exit 1: 1 row(s) failed"

    @pytest.mark.usefixtures("in_smoke_checkout")
    def test_a_refusal_over_a_graded_row_exits_1(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task, command="run")
        result = _evaluate(str(_replicate(run_dir)), "--workspace", str(tmp_path / "typo"))
        assert result.exit_code == 1, result.output
        assert "does not exist" in result.stderr
        assert result.stderr.splitlines()[-1] == "exit 1: 1 grade(s) did not finish"

    def test_a_task_file_that_plans_no_key_grades_nothing_and_exits_1(self, smoke_task: str, tmp_path: Path) -> None:
        run_dir = _ran(tmp_path, smoke_task)
        other = _task(tmp_path, _exists("proof.txt"), name="other.yaml")
        result = _evaluate(str(other), str(run_dir))
        assert result.exit_code == 1, result.output
        assert "plans no such task; not graded" in result.stderr
        assert result.stderr.splitlines()[-1] == "exit 1: no replicate was graded"
