"""The repository's own files that tests read: every task file under ``tasks/``, the CHANGELOG,
and the skillsbench sample verifiers."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from coder_eval.cli.task_files import expand_task_files


REPO = Path(__file__).resolve().parents[1]
TASKS = REPO / "tasks"
SKILLSBENCH = TASKS / "samples" / "skillsbench"
CHANGELOG = REPO / "CHANGELOG.md"


def own_task_files() -> list[Path]:
    """The task files ``plan tasks/`` expands to."""
    return expand_task_files([TASKS])


def changelog_0200() -> str:
    """The 0.20.0 section of ``CHANGELOG.md``."""
    return CHANGELOG.read_text(encoding="utf-8").split("\n## 0.20.0", 1)[1].split("\n## ", 1)[0]


def load_verifier(task: str) -> ModuleType:
    """A fresh import of the ``test_outputs.py`` of one skillsbench sample task."""
    path = SKILLSBENCH / task / "reference" / "verifier" / "test_outputs.py"
    spec = importlib.util.spec_from_file_location(f"{task.replace('-', '_')}_verifier", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
