"""`RunOptions`: the one declaration of what `run` and `execute` hand the phases."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, GRADE_ONLY, RunOptions


def test_resume_needs_a_run_dir() -> None:
    with pytest.raises(ValidationError, match="--resume requires --run-dir"):
        RunOptions(resume=True)


def test_host_grading_needs_resume() -> None:
    with pytest.raises(ValidationError, match="--allow-host-grading applies to --resume only"):
        RunOptions(allow_host_grading=True, run_dir=Path("r"))


def test_retry_errors_needs_resume() -> None:
    with pytest.raises(ValidationError, match=r"--retry-errors requires --resume\."):
        RunOptions(retry_errors=True, run_dir=Path("r"))
    assert RunOptions(retry_errors=True, resume=True, run_dir=Path("r")).retry_errors


def test_grading_alone_takes_host_grading() -> None:
    """`evaluate` of a stored run is the grade-only phase set; it may grade a docker row on the host."""
    assert RunOptions(phases=GRADE_ONLY, allow_host_grading=True).phases == GRADE_ONLY


def test_run_and_execute_differ_by_their_phases() -> None:
    assert RunOptions().phases == EXECUTE_AND_GRADE
    assert RunOptions(phases=EXECUTE_ONLY).phases == frozenset({"execute"})


def test_a_misspelled_option_is_refused() -> None:
    with pytest.raises(ValidationError, match="extra"):
        RunOptions(resum=True)  # type: ignore[call-arg]


def test_it_is_frozen() -> None:
    options = RunOptions()
    with pytest.raises(ValidationError):
        options.resume = True  # type: ignore[misc]
