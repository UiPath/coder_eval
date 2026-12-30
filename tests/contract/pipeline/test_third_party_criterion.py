"""A criterion from another package, through the real pipeline: declared, graded, priced and stored."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Literal

import pytest
import yaml
from pydantic import ValidationError, model_validator
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.grading.checkers import Evidence, JudgeServices, check_one
from coder_eval.grading.registry import CRITERIA_GROUP, load_criteria
from coder_eval.harness.registry import registry
from coder_eval.pipeline.host_versions import judge_packages
from coder_eval.resolve.checks import validate_between_turn_checks, validate_judge_kinds, validate_reference_files
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.resolve.plan import Plan
from coder_eval.resolve.routes import route_for_task
from coder_eval.schema.inputs.criteria import BaseSuccessCriterion
from coder_eval.schema.inputs.criteria.plugins import install_criterion_models
from coder_eval.schema.inputs.routing import DirectRoute
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.grade import Grade, PluginDetail
from coder_eval.schema.settings import Settings
from tests.third_party.host_folder_grader import HostFolderChecker, HostFolderCriterion


POINT = importlib.metadata.EntryPoint(
    name="host_folder_grade", value="tests.third_party.host_folder_grader:ENTRY", group=CRITERIA_GROUP
)

JUDGE_POINT = importlib.metadata.EntryPoint(
    name="retried_judge", value="tests.third_party.retried_judge:ENTRY", group=CRITERIA_GROUP
)


@pytest.fixture(autouse=True)
def installed() -> Iterator[None]:
    load_criteria(entry_points=lambda *, group: [POINT, JUDGE_POINT] if group == CRITERIA_GROUP else [])
    yield
    load_criteria()


def _run(
    tmp_path: Path, driver: str, *, answer: str | None = "42", pre_run: str | None = None, **criterion: object
) -> tuple[int, Path]:
    files = [{"path": "grades/forged.json", "content": "agent"}]
    files += [] if answer is None else [{"path": "answer.txt", "content": answer}]
    task = {
        "task_id": "third-party",
        "description": "d",
        "agent": {"type": "none"},
        "pre_run": [] if pre_run is None else [{"command": pre_run}],
        "sandbox": {"driver": driver, "template_sources": [{"type": "starter_files", "files": files}]},
        "success_criteria": [
            {"type": "host_folder_grade", "description": "g", "answer": "42", **criterion},
            {"type": "file_exists", "description": "the grader's file", "path": "grades/report.json"},
        ],
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    run_dir = tmp_path / "run"
    outcome = CliRunner().invoke(app, ["run", str(path), "--run-dir", str(run_dir)])
    return outcome.exit_code, run_dir


def _row(run_dir: Path) -> dict[str, Any]:
    (row,) = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["rows"]
    return row


def _graded(run_dir: Path) -> dict[str, Any]:
    (grades,) = run_dir.rglob("grades.jsonl")
    return json.loads(grades.read_text(encoding="utf-8").splitlines()[-1])["criteria"][0]


DRIVERS = pytest.mark.parametrize("driver", ["tempdir", pytest.param("docker", marks=pytest.mark.docker)])


@DRIVERS
def test_it_grades_a_host_copy_and_its_files_stay_with_the_run(tmp_path: Path, driver: str) -> None:
    code, run_dir = _run(tmp_path, driver)
    assert code == 0
    assert _graded(run_dir)["detail"] == {"kind": "plugin", "data": {"answer": "42", "files": ["grades/report.json"]}}
    row = _row(run_dir)
    assert (row["judge_cost_usd"], row["total_cost_usd"], row["cost_complete"]) == (0.25, 0.25, True)
    (kept,) = run_dir.rglob("artifacts/grades")
    assert [path.name for path in kept.iterdir()] == ["report.json"]


def test_a_missing_answer_is_a_measured_zero_that_keeps_its_cost(tmp_path: Path) -> None:
    code, run_dir = _run(tmp_path, "tempdir", answer=None, pass_threshold=0.0)
    assert code == 1
    assert _graded(run_dir)["passed"] is False
    assert _row(run_dir)["judge_cost_usd"] == 0.25


def test_an_infrastructure_fault_leaves_the_row_ungraded(tmp_path: Path) -> None:
    code, run_dir = _run(tmp_path, "tempdir", login="expired")
    assert code == 1
    assert _row(run_dir)["status"] == "NOT_GRADED"
    assert not list(run_dir.rglob("grades.jsonl"))


def test_a_checker_that_cannot_run_is_an_error_and_not_a_score(tmp_path: Path) -> None:
    _, run_dir = _run(tmp_path, "tempdir", login="absent")
    graded = _graded(run_dir)
    assert (graded["status"], graded["score"]) == ("error", {"kind": "unmeasured"})
    assert _row(run_dir)["judge_cost_usd"] is None


NO_SYMLINKS = pytest.mark.skipif(os.name == "nt", reason="a symlink needs a privilege on Windows")


@NO_SYMLINKS
@DRIVERS
def test_a_link_the_agent_planted_does_not_read_the_host(tmp_path: Path, driver: str) -> None:
    secret = tmp_path / "host-secret.txt"
    secret.write_text("42", encoding="utf-8")
    _, run_dir = _run(tmp_path, driver, answer=None, pre_run=f"ln -s {secret} answer.txt")
    assert _graded(run_dir)["detail"]["data"]["answer"] is None


@NO_SYMLINKS
@DRIVERS
def test_a_grades_link_the_agent_planted_does_not_write_the_host(tmp_path: Path, driver: str) -> None:
    host = tmp_path / "host-dir"
    host.mkdir()
    (host / "keep.txt").write_text("host", encoding="utf-8")
    _, run_dir = _run(tmp_path, driver, pre_run=f"rm -r grades && ln -s {host} grades")
    assert [path.name for path in host.iterdir()] == ["keep.txt"]
    (kept,) = run_dir.rglob("artifacts/grades")
    assert not kept.is_symlink()
    assert [path.name for path in kept.iterdir()] == ["report.json"]


class HeldDownload:
    """An environment whose download copies in a thread that waits for ``release``."""

    def __init__(self) -> None:
        self.copying, self.release, self.copied = asyncio.Event(), threading.Event(), threading.Event()

    async def remove(self, path: str) -> None:
        """Nothing to remove."""

    async def upload(self, local: Path, remote: str) -> None:
        """Nothing to keep."""

    async def download(self, remote: str, local: Path) -> None:
        loop = asyncio.get_running_loop()

        def copy() -> None:
            local.mkdir(parents=True)
            loop.call_soon_threadsafe(self.copying.set)
            self.release.wait(30)
            local.mkdir(parents=True, exist_ok=True)
            (local / "answer.txt").write_text("42", encoding="utf-8")
            self.copied.set()

        await asyncio.to_thread(copy)


async def test_a_cancel_during_the_download_leaves_no_host_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    env: Any = HeldDownload()
    workspace: Any = SimpleNamespace(root=PurePosixPath("/workspace"))
    ev = Evidence(workspace=workspace, judge=JudgeServices(settings=Settings(), env=env))
    criterion = HostFolderCriterion(description="g", answer="42")
    task = asyncio.create_task(check_one(criterion, ev, checkers={criterion.type: HostFolderChecker()}))
    await env.copying.wait()
    task.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    env.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(env.copied.wait, 30)
    assert await asyncio.to_thread(lambda: list(tmp_path.iterdir())) == []


def test_the_stored_run_names_the_missing_type_when_the_package_is_gone(tmp_path: Path) -> None:
    """The plan needs the package; a grade line that holds its detail does not."""
    _, run_dir = _run(tmp_path, "tempdir")
    load_criteria(entry_points=lambda *, group: [])
    with pytest.raises(ValidationError, match="unknown criterion type 'host_folder_grade'"):
        Plan.model_validate_json((run_dir / "plan.json").read_text(encoding="utf-8"))
    (grades,) = run_dir.rglob("grades.jsonl")
    grade = Grade.model_validate_json(grades.read_text(encoding="utf-8").splitlines()[-1])
    assert isinstance(grade.criteria[0].detail, PluginDetail)


@pytest.mark.parametrize("check_criteria", ["every_turn", "both"])
def test_it_is_refused_between_turns_where_the_agent_would_read_its_report(tmp_path: Path, check_criteria: str) -> None:
    task = TaskDefinition.model_validate(
        {
            "task_id": "dialog",
            "description": "d",
            "initial_prompt": "do it",
            "simulation": {"enabled": True, "persona": "u", "goal": "g", "check_criteria": check_criteria},
            "success_criteria": [{"type": "host_folder_grade", "description": "g", "answer": "42"}],
        }
    )
    with pytest.raises(TaskResolutionError, match="host_folder_grade: the agent would read"):
        validate_between_turn_checks(task, task_dir=tmp_path)


def _judged_by_the_plugin(kind: str = "claude-code", **criterion: object) -> TaskDefinition:
    judge = {"type": "retried_judge", "description": "j", "prompt": "grade", "agent": {"type": kind}, **criterion}
    return TaskDefinition.model_validate(
        {
            "task_id": "judged",
            "description": "d",
            "agent": {"type": "none"},
            "reference": {"directory": "reference"},
            "success_criteria": [judge],
        }
    )


class TestAPluginsJudgeAtPlan:
    """A model that derives from `AgentJudgeCriterion` gets what `plan` does for an ``agent_judge``."""

    def test_it_gets_a_judge_route_and_its_versions_are_recorded(self) -> None:
        task = _judged_by_the_plugin()
        routes = route_for_task(task, Settings(anthropic_api_key="sk"), honours_route=False)
        assert isinstance(routes.judge, DirectRoute)
        assert "coder-eval-claude" in judge_packages(task)

    def test_a_kind_that_cannot_host_the_verdict_tool_is_refused(self) -> None:
        kind = next(kind for kind, harness in registry().items() if not harness.hosts_in_process_tools)
        with pytest.raises(TaskResolutionError, match="cannot host the submit_verdict tool"):
            validate_judge_kinds(_judged_by_the_plugin(kind))

    def test_a_reference_over_its_limits_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "reference").mkdir()
        for name in ("a.txt", "b.txt"):
            (tmp_path / "reference" / name).write_text("text", encoding="utf-8")
        validate_reference_files(_judged_by_the_plugin(max_reference_files=2), task_dir=tmp_path)
        with pytest.raises(TaskResolutionError, match=r"success_criteria\[0\]"):
            validate_reference_files(_judged_by_the_plugin(max_reference_files=1), task_dir=tmp_path)


def _re_graded_by_the_plugin(tmp_path: Path, *, repeats: int) -> Path:
    """A run of a built-in criterion whose last replicate has a later, failed grade of the plugin's type."""
    task = {
        "task_id": "built-in",
        "description": "d",
        "agent": {"type": "none"},
        "sandbox": {
            "driver": "tempdir",
            "template_sources": [{"type": "starter_files", "files": [{"path": "answer.txt", "content": "42"}]}],
        },
        "success_criteria": [{"type": "file_exists", "description": "d", "path": "answer.txt"}],
    }
    path, run_dir = tmp_path / "task.yaml", tmp_path / "run"
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    ran = CliRunner().invoke(app, ["run", str(path), "--run-dir", str(run_dir), "--repeats", str(repeats)])
    assert ran.exit_code == 0
    task["success_criteria"] = [{"type": "host_folder_grade", "description": "g", "answer": "43"}]
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    CliRunner().invoke(app, ["evaluate", str(path), str(run_dir / "default" / "built-in" / f"{repeats - 1:02d}")])
    return run_dir


def test_a_re_grade_with_a_missing_type_refuses_the_run_and_keeps_its_verdict(tmp_path: Path) -> None:
    """The plan holds built-in criteria only, so only the grade line names the plugin's type."""
    run_dir = _re_graded_by_the_plugin(tmp_path, repeats=1)
    assert _row(run_dir)["status"] == "FAILURE"
    load_criteria(entry_points=lambda *, group: [])
    for command in ("aggregate", "report"):
        refused = CliRunner().invoke(app, [command, str(run_dir)])
        assert refused.exit_code == 1
        assert "unknown criterion type 'host_folder_grade'" in refused.output
    assert _row(run_dir)["status"] == "FAILURE"


def _refused_resume(tmp_path: Path, run_dir: Path) -> str:
    """The output of a `run --resume` of the built-in task, which must exit 1 and change no record."""
    path = tmp_path / "task.yaml"
    task = yaml.safe_load(path.read_text(encoding="utf-8"))
    task["success_criteria"] = [{"type": "file_exists", "description": "d", "path": "answer.txt"}]
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    (grades,) = run_dir.rglob("grades.jsonl")
    records = [grades, run_dir / "run.json", run_dir / "rows.jsonl"]
    before = [record.read_bytes() for record in records]
    refused = CliRunner().invoke(app, ["run", str(path), "--resume", "--run-dir", str(run_dir), "--repeats", "1"])
    assert refused.exit_code == 1
    assert [record.read_bytes() for record in records] == before
    return refused.output


def test_a_resume_with_a_missing_type_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    run_dir = _re_graded_by_the_plugin(tmp_path, repeats=1)
    load_criteria(entry_points=lambda *, group: [])
    assert "unknown criterion type 'host_folder_grade'" in _refused_resume(tmp_path, run_dir)


def test_a_resume_with_a_changed_model_is_refused_and_changes_nothing(
    tmp_path: Path,
) -> None:
    """The package dropped a field that its stored criterion holds."""
    run_dir = _re_graded_by_the_plugin(tmp_path, repeats=1)

    class Changed(BaseSuccessCriterion):
        type: Literal["host_folder_grade"] = "host_folder_grade"  # pyright: ignore[reportIncompatibleVariableOverride] — the type narrows the open base type

    install_criterion_models({"host_folder_grade": Changed})
    assert "answer: Extra inputs are not permitted" in _refused_resume(tmp_path, run_dir)


def _break_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    gone = importlib.metadata.EntryPoint(name=POINT.name, value="tests.third_party.nonesuch:ENTRY", group=POINT.group)
    monkeypatch.setattr(
        "coder_eval.cli.criteria",
        lambda: load_criteria(entry_points=lambda *, group: [gone] if group == CRITERIA_GROUP else []),
    )


def test_a_broken_package_does_not_stop_a_run_that_does_not_use_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, run_dir = tmp_path / "task.yaml", tmp_path / "run"
    files = [{"path": "answer.txt", "content": "42"}]
    task = {
        "task_id": "built-in",
        "description": "d",
        "agent": {"type": "none"},
        "sandbox": {"driver": "tempdir", "template_sources": [{"type": "starter_files", "files": files}]},
        "success_criteria": [{"type": "file_exists", "description": "d", "path": "answer.txt"}],
    }
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    _break_the_package(monkeypatch)
    for command in (["run", str(path), "--run-dir", str(run_dir)], ["report", str(run_dir)]):
        outcome = CliRunner().invoke(app, command)
        assert outcome.exit_code == 0
        assert "'host_folder_grade' is not available" in " ".join(outcome.output.split())


def test_a_broken_package_refuses_a_run_that_uses_it_with_the_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, run_dir = _run(tmp_path, "tempdir")
    _break_the_package(monkeypatch)
    refused = CliRunner().invoke(app, ["report", str(run_dir)])
    assert refused.exit_code == 1
    assert "its package did not load" in refused.output
    assert "ModuleNotFoundError" in refused.output


def test_a_renamed_field_is_read_from_a_stored_run_by_a_before_validator(tmp_path: Path) -> None:
    """The way that docs/EXTENDING.md gives to change a model."""
    _, run_dir = _run(tmp_path, "tempdir")

    class Renamed(BaseSuccessCriterion):
        type: Literal["host_folder_grade"] = "host_folder_grade"  # pyright: ignore[reportIncompatibleVariableOverride] — the type narrows the open base type
        expected: str
        login: str = "valid"

        @model_validator(mode="before")
        @classmethod
        def _read_old_fields(cls, data: Any) -> Any:
            if isinstance(data, dict) and "answer" in data:
                data = {**data, "expected": data["answer"]}
                del data["answer"]
            return data

    install_criterion_models({"host_folder_grade": Renamed})
    plan = Plan.model_validate_json((run_dir / "plan.json").read_text(encoding="utf-8"))
    assert plan.tasks[0].task is not None
    criterion = plan.tasks[0].task.success_criteria[0]
    assert isinstance(criterion, Renamed)
    assert criterion.expected == "42"
    assert CliRunner().invoke(app, ["report", str(run_dir)]).exit_code == 0


def test_a_missing_type_in_another_replicate_refuses_the_re_grade_before_it_grades(tmp_path: Path) -> None:
    run_dir = _re_graded_by_the_plugin(tmp_path, repeats=2)
    first = run_dir / "default" / "built-in" / "00"
    before = (first / "grades.jsonl").read_text(encoding="utf-8")
    load_criteria(entry_points=lambda *, group: [])
    refused = CliRunner().invoke(app, ["evaluate", str(first)])
    assert refused.exit_code == 1
    assert "unknown criterion type 'host_folder_grade'" in refused.output
    assert (first / "grades.jsonl").read_text(encoding="utf-8") == before
