"""``evaluate`` hands the shell's credential values to the store it writes through."""

from __future__ import annotations

from pathlib import Path
from typing import Any, NoReturn

import pytest
import typer
from typer.testing import CliRunner

from coder_eval.cli import app, evaluate_command
from coder_eval.pipeline import session as session_module
from coder_eval.pipeline.evaluation import EvaluateMode, EvaluateRequest, EvaluateTarget, admit_evaluate
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.session import Session
from coder_eval.schema.settings import Settings


class _BuiltError(Exception):
    """Stops ``stored_target`` once the store is built."""


def test_the_rerun_store_redacts_the_shells_credential_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "shell-" + "s" * 12
    seen: list[Redactor] = []

    def spy(root: Path, **kwargs: Any) -> None:
        seen.append(kwargs["redactor"])
        raise _BuiltError

    monkeypatch.setattr(session_module, "RunStore", spy)
    target = EvaluateTarget(mode=EvaluateMode.RUN_ROOT, target=tmp_path, task_file=None)
    with pytest.raises(_BuiltError):
        admit_evaluate(
            EvaluateRequest(target=target),
            Session.from_environ({"CUSTOM_TOKEN": secret}, settings=Settings(), host_home=tmp_path),
            compile_task=lambda *_: pytest.fail("a run root without a task file compiles nothing"),
            trajectory=None,
        )
    assert seen[0].redact(secret) == REDACTED


def test_evaluate_grades_with_no_credential_of_the_shell(
    smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poisoned credential name in the shell never reaches the session a grade runs under."""
    seen: list[Session] = []

    def spy(request: EvaluateRequest, session: Session, **_: Any) -> NoReturn:
        seen.append(session)
        raise typer.Exit(0)

    monkeypatch.setattr(evaluate_command, "admit_evaluate", spy)
    work = tmp_path / "work"
    work.mkdir()
    result = CliRunner().invoke(app, ["evaluate", smoke_task, str(work)], env={"POISON_TOKEN": "p" * 16})
    assert result.exit_code == 0, result.output
    assert "POISON_TOKEN" not in seen[0].host_environ
    assert seen[0].redactor.redact("p" * 16) == REDACTED
