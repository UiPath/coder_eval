"""``coder-eval run --junit-xml``: the JUnit document of a real agentless run.

These cases run the agentless smoke task for real (no model is called), so the document is
rendered from the run's own records. ``--junit-xml`` belongs to ``run`` only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from defusedxml.ElementTree import fromstring
from typer.testing import CliRunner

from coder_eval.cli import app


runner = CliRunner()
WRITTEN = "JUnit report written to"


def _invoke(*args: str) -> Any:
    return runner.invoke(app, list(args))


def _failing_task(tmp_path: Path, smoke_task: str) -> Path:
    task = tmp_path / "failing.yaml"
    task.write_text(
        Path(smoke_task)
        .read_text(encoding="utf-8")
        .replace('      - "coder-eval-ran-without-a-coder"', '      - "never-written"'),
        encoding="utf-8",
    )
    return task


def test_junit_written_on_success(smoke_task: str, tmp_path: Path) -> None:
    junit = tmp_path / "j.xml"
    result = _invoke("run", smoke_task, "--run-dir", str(tmp_path / "run"), "--junit-xml", str(junit))
    assert result.exit_code == 0, result.output
    root = fromstring(junit.read_text(encoding="utf-8"))
    assert (root.get("tests"), root.get("failures"), root.get("errors")) == ("1", "0", "0")
    assert f"{WRITTEN} {junit}" in result.output


def test_junit_written_even_when_run_fails(smoke_task: str, tmp_path: Path) -> None:
    """The document is written before the exit-code gate, so a failing run still leaves it."""
    junit = tmp_path / "j.xml"
    result = _invoke(
        "run", str(_failing_task(tmp_path, smoke_task)), "--run-dir", str(tmp_path / "run"), "--junit-xml", str(junit)
    )
    assert result.exit_code == 1, result.output
    root = fromstring(junit.read_text(encoding="utf-8"))
    assert root.get("failures") == "1"
    assert f"{WRITTEN} {junit}" in result.output


def test_no_junit_when_flag_absent(smoke_task: str, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    result = _invoke("run", smoke_task, "--run-dir", str(run_dir))
    assert result.exit_code == 0, result.output
    assert not list(tmp_path.rglob("*.xml"))
    assert WRITTEN not in result.output


def test_execute_has_no_junit_xml(smoke_task: str, tmp_path: Path) -> None:
    junit = tmp_path / "j.xml"
    result = _invoke("execute", smoke_task, "--run-dir", str(tmp_path / "run"), "--junit-xml", str(junit))
    assert result.exit_code == 2
    assert "No such option" in result.output
    assert "--junit-xml" in result.output
    assert not junit.exists()
    assert not (tmp_path / "run").exists()
