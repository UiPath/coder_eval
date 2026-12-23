"""`make test-windows` runs the `make test` suite, then the agentless smoke, and names no argument file
(ADR 0027#windows-job-runs-passing).
"""

from __future__ import annotations

from tests.makefile import prerequisites, recipe


def test_make_test_windows_lists_test_as_a_prerequisite() -> None:
    assert "test" in prerequisites("test-windows")


def test_make_test_windows_runs_the_agentless_smoke() -> None:
    assert [
        line
        for line in recipe("test-windows")
        if "tasks/agentless_smoke_test.yaml" in line and not line.strip().startswith("#")
    ]


def test_make_test_windows_names_no_argument_file() -> None:
    assert [word for line in recipe("test-windows") for word in line.split()[1:] if word.startswith("@")] == []
