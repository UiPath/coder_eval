"""`make test-windows` runs the `make test` suite, then the agentless smoke, and names no argument file
(ADR 0020#windows-job-runs-passing).
"""

from __future__ import annotations

import itertools
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
TARGET = "test-windows:"


def _lines() -> list[str]:
    return (REPO / "Makefile").read_text(encoding="utf-8").splitlines()


def _rule() -> str:
    return next(line for line in _lines() if line.startswith(TARGET))


def _recipe() -> list[str]:
    lines = _lines()
    start = lines.index(_rule()) + 1
    return list(itertools.takewhile(lambda line: line.startswith("\t") or not line.strip(), lines[start:]))


def test_make_test_windows_lists_test_as_a_prerequisite() -> None:
    prerequisites = _rule().removeprefix(TARGET).split("##", 1)[0].split()
    assert "test" in prerequisites


def test_make_test_windows_runs_the_agentless_smoke() -> None:
    assert [
        line for line in _recipe() if "tasks/agentless_smoke_test.yaml" in line and not line.strip().startswith("#")
    ]


def test_make_test_windows_names_no_argument_file() -> None:
    assert [word for line in _recipe() for word in line.split()[1:] if word.startswith("@")] == []
