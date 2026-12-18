"""`evaluate` as a pipeline entry: the shape detection, the request's refusals and the admission.

The shape cases are keyed on ``execution.json``, plus the run-root shape (``plan.json``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.pipeline.evaluate import Adopt, Copy
from coder_eval.pipeline.evaluation import (
    DirectoryEvaluation,
    EvaluateMode,
    EvaluateRequest,
    EvaluateTarget,
    EvaluateTargetError,
    StoredEvaluation,
    admit_evaluate,
    is_run_dir,
    resolve_evaluate_target,
)
from coder_eval.pipeline.options import EXECUTE_ONLY
from coder_eval.pipeline.recorded_gate import DetachedGradeError
from coder_eval.pipeline.run_layout import EXECUTION_JSON, PLAN_JSON
from coder_eval.schema.records.plan import Plan
from tests.unit.pipeline.conftest import compile_fake, fake_task
from tests.unit.pipeline.test_evaluate import _run, _session


def _run_dir(tmp_path: Path, name: str = "run") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    (directory / EXECUTION_JSON).write_text("{}", encoding="utf-8")
    return directory


def _run_root(tmp_path: Path, name: str = "root") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    (directory / PLAN_JSON).write_text("{}", encoding="utf-8")
    return directory


def _plain_dir(tmp_path: Path, name: str = "work") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    return directory


def _file(tmp_path: Path, name: str = "task.yaml") -> Path:
    path = tmp_path / name
    path.write_text("task_id: t", encoding="utf-8")
    return path


def test_is_run_dir_keys_on_execution_json(tmp_path: Path) -> None:
    assert is_run_dir(_run_dir(tmp_path))
    assert not is_run_dir(_plain_dir(tmp_path))


def test_lone_run_dir_is_run_dir_mode(tmp_path: Path) -> None:
    run = _run_dir(tmp_path)
    resolved = resolve_evaluate_target(run, None)
    assert (resolved.mode, resolved.target, resolved.task_file) == (EvaluateMode.RUN_DIR, run, None)


def test_lone_task_file_is_rejected_with_the_fix(tmp_path: Path) -> None:
    with pytest.raises(EvaluateTargetError, match="not a directory"):
        resolve_evaluate_target(_file(tmp_path), None)


def test_lone_plain_dir_is_rejected_with_the_fix(tmp_path: Path) -> None:
    with pytest.raises(EvaluateTargetError) as refused:
        resolve_evaluate_target(_plain_dir(tmp_path), None)
    assert EXECUTION_JSON in str(refused.value)
    assert "<task.yaml>" in str(refused.value)


def test_task_file_plus_plain_dir_is_the_original_form(tmp_path: Path) -> None:
    task, work = _file(tmp_path), _plain_dir(tmp_path)
    resolved = resolve_evaluate_target(task, work)
    assert (resolved.mode, resolved.target, resolved.task_file) == (EvaluateMode.WORK_DIR, work, task)


def test_task_file_plus_run_dir_re_grades_with_the_given_task(tmp_path: Path) -> None:
    task, run = _file(tmp_path), _run_dir(tmp_path)
    resolved = resolve_evaluate_target(task, run)
    assert (resolved.mode, resolved.target, resolved.task_file) == (EvaluateMode.RUN_DIR, run, task)


def test_a_nonexistent_second_arg_stays_work_dir_mode(tmp_path: Path) -> None:
    assert resolve_evaluate_target(_file(tmp_path), tmp_path / "nope").mode is EvaluateMode.WORK_DIR


def test_a_run_root_grades_the_whole_run(tmp_path: Path) -> None:
    root = _run_root(tmp_path)
    assert resolve_evaluate_target(root, None).mode is EvaluateMode.RUN_ROOT
    task = _file(tmp_path)
    resolved = resolve_evaluate_target(task, root)
    assert (resolved.mode, resolved.task_file) == (EvaluateMode.RUN_ROOT, task)


def _target(mode: EvaluateMode, tmp_path: Path) -> EvaluateTarget:
    return EvaluateTarget(mode=mode, target=tmp_path, task_file=tmp_path / "t.yaml")


class TestTheRequest:
    """The option combinations that do not apply to the target's shape, in the CLI's words."""

    @staticmethod
    def _refusal(target: EvaluateTarget, **options: Any) -> str:
        with pytest.raises(ValidationError) as refused:
            EvaluateRequest(target=target, **options)
        return str(refused.value.errors()[0]["msg"]).removeprefix("Value error, ")

    def test_workspace_on_a_plain_directory_is_refused(self, tmp_path: Path) -> None:
        assert self._refusal(_target(EvaluateMode.WORK_DIR, tmp_path), workspace=tmp_path) == (
            "--workspace applies to a run directory only; in the two-argument form the directory to grade is "
            "already the second argument."
        )

    def test_workspace_on_a_run_root_is_refused(self, tmp_path: Path) -> None:
        assert self._refusal(_target(EvaluateMode.RUN_ROOT, tmp_path), workspace=tmp_path) == (
            "--workspace names one replicate's directory; pass that replicate's run directory, not the run root."
        )

    @pytest.mark.parametrize("in_place", [True, False], ids=["in_place", "copy"])
    def test_in_place_or_copy_on_a_run_directory_is_refused(self, tmp_path: Path, in_place: bool) -> None:
        assert self._refusal(_target(EvaluateMode.RUN_DIR, tmp_path), in_place=in_place) == (
            "--in-place/--copy applies to a plain directory; a run directory's artifacts/ are graded on an "
            + "unfiltered copy."
        )

    def test_the_target_is_kept_as_given(self, tmp_path: Path) -> None:
        target = _target(EvaluateMode.RUN_DIR, tmp_path)
        assert EvaluateRequest(target=target, workspace=tmp_path).target is target


@pytest.mark.usefixtures("fake_kind", "in_checkout")
class TestTheAdmission:
    @staticmethod
    def _compile(task_file: Path, _resumed: Plan | None) -> Plan:
        return compile_fake([task_file])

    def test_a_missing_directory_is_refused_before_any_write(self, tmp_path: Path) -> None:
        task = fake_task(tmp_path / "tasks")
        target = EvaluateTarget(mode=EvaluateMode.WORK_DIR, target=tmp_path / "absent", task_file=task)
        request = EvaluateRequest(target=target, run_dir=tmp_path / "run")
        with pytest.raises(DetachedGradeError, match="is not a directory to grade"):
            admit_evaluate(request, _session(tmp_path), compile_task=self._compile, trajectory=None)
        assert not (tmp_path / "run").exists()

    def test_a_plan_of_two_entries_is_refused_before_any_write(self, tmp_path: Path) -> None:
        task = fake_task(tmp_path / "tasks")
        target = EvaluateTarget(mode=EvaluateMode.WORK_DIR, target=tmp_path, task_file=task)
        request = EvaluateRequest(target=target, run_dir=tmp_path / "run")

        def two(task_file: Path, _resumed: Plan | None) -> Plan:
            return compile_fake([task_file], repeats=2)

        with pytest.raises(DetachedGradeError, match="plans 2 entries"):
            admit_evaluate(request, _session(tmp_path), compile_task=two, trajectory=None)
        assert not (tmp_path / "run").exists()

    def test_a_directory_is_admitted_with_its_plan_written(self, tmp_path: Path) -> None:
        task = fake_task(tmp_path / "tasks")
        target = EvaluateTarget(mode=EvaluateMode.WORK_DIR, target=tmp_path, task_file=task)
        request = EvaluateRequest(target=target, run_dir=tmp_path / "run", preserve=False)
        admission = admit_evaluate(request, _session(tmp_path), compile_task=self._compile, trajectory=None)
        assert isinstance(admission, DirectoryEvaluation)
        assert admission.mode == Copy(keep=False)
        assert admission.store.read_plan() == admission.plan
        in_place = admit_evaluate(
            EvaluateRequest(target=target, run_dir=tmp_path / "run", in_place=True),
            _session(tmp_path),
            compile_task=self._compile,
            trajectory=None,
        )
        assert isinstance(in_place, DirectoryEvaluation)
        assert in_place.mode == Adopt()

    async def test_a_stored_admission_carries_what_it_leaves_out(self, tmp_path: Path) -> None:
        tasks = [fake_task(tmp_path / "tasks", name) for name in ("a", "b", "c")]
        store, _ = await _run(tmp_path, compile_fake(tasks), phases=EXECUTE_ONLY)
        unexecuted = next(entry.key for entry in store.read_plan().tasks if entry.key.task_id == "c")
        (store.replicate_dir(unexecuted) / EXECUTION_JSON).unlink()
        target = EvaluateTarget(mode=EvaluateMode.RUN_ROOT, target=store.run_dir, task_file=tasks[0])
        request = EvaluateRequest(target=target, run_dir=tmp_path / "ignored")
        admission = admit_evaluate(request, _session(tmp_path), compile_task=self._compile, trajectory=None)
        assert isinstance(admission, StoredEvaluation)
        assert admission.unexecuted == 1
        assert [key.task_id for key in admission.unplanned] == ["b"]
        assert admission.run_dir_ignored
        assert [key.task_id for key in admission.admission.requests] == ["a"]
