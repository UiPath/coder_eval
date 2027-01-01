"""The plan check of an agent judge whose ``agent:`` block names ``$REFERENCE_DIR``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from coder_eval.resolve.checks import validate_resolved_task
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.resolve.judge_agent import validate_judge_agents
from coder_eval.schema.inputs.task import ReferenceSource, TaskDefinition
from coder_eval.schema.settings import Settings
from tests import factories


GUARD = "$REFERENCE_DIR/guards/check.py"


def _task(script: str = GUARD, *, reference: bool = True, **judge: Any) -> TaskDefinition:
    criterion = {
        "type": "agent_judge",
        "description": "j",
        "prompt": "p",
        "agent": factories.hooked_judge_agent(script),
        **judge,
    }
    return factories.task(
        reference=ReferenceSource(directory="ref") if reference else None, success_criteria=[criterion]
    )


@pytest.fixture
def task_dir(tmp_path: Path) -> Path:
    (tmp_path / "ref" / "guards").mkdir(parents=True)
    (tmp_path / "ref" / "guards" / "check.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "ref" / "empty.py").touch()
    (tmp_path / "ref" / "blob.bin").write_bytes(b"\xff\xfe\x00")
    return tmp_path


@pytest.mark.parametrize(
    ("task", "fix"),
    [
        (_task(reference=False), "add a reference: block"),
        (_task(include_reference=False), "set include_reference: true"),
    ],
    ids=["no-reference", "declined"],
)
def test_a_judge_with_no_staged_reference_is_refused(task: TaskDefinition, fix: str, task_dir: Path) -> None:
    with pytest.raises(TaskResolutionError, match=fix) as refused:
        validate_judge_agents(task, task_dir=task_dir)
    assert refused.value.path == "success_criteria[0].agent"


@pytest.mark.parametrize(
    "script",
    [
        "$REFERENCE_DIR/absent.py",
        "${REFERENCE_DIR}/absent.py",
        "$REFERENCE_DIR/empty.py",
        "$REFERENCE_DIR/blob.bin",
        "$REFERENCE_DIR/../outside.py",
        '$REFERENCE_DIR"/absent.py',
    ],
)
def test_a_file_that_the_judge_copy_does_not_hold_is_refused(script: str, task_dir: Path) -> None:
    (task_dir / "outside.py").write_text("print(1)\n", encoding="utf-8")
    with pytest.raises(TaskResolutionError, match="does not hold"):
        validate_judge_agents(_task(script), task_dir=task_dir)


@pytest.mark.parametrize(
    "script",
    [
        GUARD,
        "$REFERENCE_DIR/./guards//check.py",
        "$REFERENCE_DIR/guards",
        "$REFERENCE_DIR/guards/*.py",
        "$REFERENCE_DIR/absent.d/",
        "$REFERENCE_DIR/absent.$KIND",
        "$REFERENCE_DIR",
    ],
)
def test_a_staged_file_or_a_path_that_is_not_one_file_passes(script: str, task_dir: Path) -> None:
    validate_judge_agents(_task(script), task_dir=task_dir)


def test_a_disabled_judge_passes(task_dir: Path) -> None:
    validate_judge_agents(_task("$REFERENCE_DIR/absent.py", enabled=False), task_dir=task_dir)
    validate_judge_agents(_task(reference=False, enabled=False), task_dir=task_dir)


def test_a_missing_reference_directory_is_left_to_its_own_check(tmp_path: Path) -> None:
    validate_judge_agents(_task(), task_dir=tmp_path)


def test_the_plan_checks_run_it(task_dir: Path) -> None:
    with pytest.raises((TaskResolutionError, ValueError), match=r"absent\.py.*does not hold"):
        validate_resolved_task(
            _task("$REFERENCE_DIR/absent.py"),
            task_dir=task_dir,
            environ={},
            settings=Settings(),
            harness_cls=None,
            contract=None,
        )
