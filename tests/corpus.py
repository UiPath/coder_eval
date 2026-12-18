"""The repository's own files that tests read: every task file under ``tasks/``, and the CHANGELOG."""

from __future__ import annotations

from pathlib import Path

from coder_eval.cli.task_files import expand_task_files


REPO = Path(__file__).resolve().parents[1]
TASKS = REPO / "tasks"
CHANGELOG = REPO / "CHANGELOG.md"


def own_task_files() -> list[Path]:
    """The task files ``plan tasks/`` expands to."""
    return expand_task_files([TASKS])


def changelog_0200() -> str:
    """The 0.20.0 section of ``CHANGELOG.md``."""
    return CHANGELOG.read_text(encoding="utf-8").split("\n## 0.20.0", 1)[1].split("\n## ", 1)[0]
