"""``coder-eval report``: render a run's ``md`` or ``junit`` report again, from its records.

The command composes the index and renders from the records, so each case runs the agentless
smoke task for real (no model is called). The two ``--output`` cases are one refusal,
arch#html-reports; a malformed ``task.json`` is a quarantined replicate; a run without
``plan.json`` is refused. Also: the stale index, and three read-only runs (``report`` writes no
``run.json``, arch#run-md-junit-publish).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from click import unstyle
from defusedxml.ElementTree import fromstring
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.cli.report_command import HINT
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_layout import (
    EXECUTION_JSON,
    JUNIT_XML,
    ROWS_JSONL,
    RUN_HTML,
    RUN_JSON,
    RUN_MD,
    VARIANT_HTML,
    VARIANT_MD,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.records.plan import variant_ids
from tests.unit.resolve.conftest import REPO


runner = CliRunner()
SMOKE_PROOF = "coder-eval-ran-without-a-coder"
"""What the smoke task writes and checks, so its records hold it; long enough to be a secret."""
SMOKE_TASK_ID = "agentless_smoke_test"
"""Every report names the task, so a shell that holds it as a credential shows the redaction."""


def _invoke(*args: str) -> Any:
    return runner.invoke(app, list(args))


def _run(tmp_path: Path, task: str) -> Path:
    run_dir = tmp_path / "run"
    result = _invoke("run", task, "--run-dir", str(run_dir))
    assert result.exit_code == 0, result.output
    return run_dir


def _planless(tmp_path: Path) -> Path:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    return run_dir


def test_report_markdown_prints_to_stdout(smoke_task: str, tmp_path: Path) -> None:
    """``-f md`` without ``-o`` prints the report and writes no ``run.md``."""
    run_dir = _run(tmp_path, smoke_task)
    (run_dir / RUN_MD).unlink()
    result = _invoke("report", str(run_dir))
    assert result.exit_code == 0, result.output
    assert "Evaluation Run Report" in result.stdout
    assert "# Evaluation Run Report" not in result.stdout, "Rich renders the heading, not the raw markdown"
    assert not (run_dir / RUN_MD).exists()


def test_report_markdown_output_file_written(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    out = tmp_path / "summary.md"
    result = _invoke("report", str(run_dir), "--output", str(out))
    assert result.exit_code == 0, result.output
    assert out.read_text(encoding="utf-8") == (run_dir / RUN_MD).read_text(encoding="utf-8")
    assert f"[OK] Report saved to {out}" in result.output


def test_report_markdown_missing_report_exits_1(tmp_path: Path) -> None:
    result = _invoke("report", str(_planless(tmp_path)))
    assert result.exit_code == 1
    assert "plan.json does not exist" in result.output
    assert "Hint" in result.output


def test_report_unknown_format_exits_2(tmp_path: Path) -> None:
    result = _invoke("report", str(_planless(tmp_path)), "--format", "xml")
    assert result.exit_code == 2
    output = unstyle(result.output)
    assert "Invalid value for '--format' / '-f': 'xml'" in output
    assert all(choice in output for choice in ("md", "html", "junit"))


def test_report_unknown_format_message_lists_junit(tmp_path: Path) -> None:
    result = _invoke("report", str(_planless(tmp_path)), "-f", "bogus")
    assert result.exit_code == 2
    output = unstyle(result.output)
    assert "Invalid value for '--format' / '-f': 'bogus'" in output
    assert "junit" in output


def test_report_format_is_case_insensitive(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    (run_dir / RUN_HTML).unlink()
    result = _invoke("report", str(run_dir), "--format", "HTML")
    assert result.exit_code == 0, result.output
    assert (run_dir / RUN_HTML).is_file()


def test_report_junit_default_output(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    result = _invoke("report", str(run_dir), "-f", "junit")
    assert result.exit_code == 0, result.output
    out = run_dir / JUNIT_XML
    root = fromstring(out.read_text(encoding="utf-8"))
    assert root.tag == "testsuites"
    assert root.get("tests") == "1"
    assert f"[OK] JUnit report written to {out}" in result.output


def test_report_junit_custom_output(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    out = tmp_path / "out" / "custom.xml"
    result = _invoke("report", str(run_dir), "-f", "junit", "-o", str(out))
    assert result.exit_code == 0, result.output
    assert fromstring(out.read_text(encoding="utf-8")).tag == "testsuites"
    assert not (run_dir / JUNIT_XML).exists()


def test_report_junit_missing_run_json_exits_1(tmp_path: Path) -> None:
    """Was a missing ``run.json``: the index is rebuilt on every report, so the plan is what is required."""
    run_dir = _planless(tmp_path)
    result = _invoke("report", str(run_dir), "-f", "junit")
    assert result.exit_code == 1
    assert "plan.json does not exist" in result.output
    assert "Hint" in result.output
    assert not (run_dir / JUNIT_XML).exists()


def test_report_renders_a_stale_index_fresh_without_writing_it(smoke_task: str, tmp_path: Path) -> None:
    """A newer ``rows.jsonl`` line reaches the report with no ``aggregate`` in between, and
    ``run.json`` stays as the last writer left it (arch#run-md-junit-publish)."""
    run_dir = _run(tmp_path, smoke_task)
    rows = run_dir / ROWS_JSONL
    last = RowSummary.model_validate_json(rows.read_text(encoding="utf-8").splitlines()[-1])
    assert last.model_used != "stale-index-model"
    with rows.open("a", encoding="utf-8") as handle:
        handle.write(last.model_copy(update={"model_used": "stale-index-model"}).model_dump_json() + "\n")
    assert "stale-index-model" not in (run_dir / RUN_JSON).read_text(encoding="utf-8")
    out = tmp_path / "summary.md"
    result = _invoke("report", str(run_dir), "-o", str(out))
    assert result.exit_code == 0, result.output
    assert "stale-index-model" in out.read_text(encoding="utf-8")
    assert "stale-index-model" not in (run_dir / RUN_JSON).read_text(encoding="utf-8")


@contextmanager
def _read_only(run_dir: Path) -> Iterator[None]:
    directories = [run_dir, *(path for path in run_dir.rglob("*") if path.is_dir() and not path.is_symlink())]
    try:
        for directory in directories:
            directory.chmod(0o555)
        yield
    finally:
        for directory in directories:
            directory.chmod(0o755)


windows_modes = pytest.mark.skipif(os.name == "nt", reason="a Windows directory has no mode bits that refuse a write")
root_modes = pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root ignores the mode bits")


@windows_modes
@root_modes
def test_report_markdown_works_on_a_read_only_run(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    with _read_only(run_dir):
        result = _invoke("report", str(run_dir))
    assert result.exit_code == 0, result.output
    assert "Evaluation Run Report" in result.stdout


@windows_modes
@root_modes
def test_report_junit_to_an_output_file_works_on_a_read_only_run(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    out = tmp_path / "j.xml"
    with _read_only(run_dir):
        result = _invoke("report", str(run_dir), "--format", "junit", "-o", str(out))
    assert result.exit_code == 0, result.output
    assert fromstring(out.read_text(encoding="utf-8")).tag == "testsuites"


@windows_modes
@root_modes
def test_report_junit_into_a_read_only_run_exits_1_cleanly(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    with _read_only(run_dir):
        result = _invoke("report", str(run_dir), "--format", "junit")
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "Hint" not in result.output
    assert isinstance(result.exception, SystemExit)
    assert not (run_dir / JUNIT_XML).exists()


def test_a_refused_write_prints_no_create_a_run_hint(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    (tmp_path / "taken").mkdir()
    result = _invoke("report", str(run_dir), "-o", str(tmp_path / "taken"))
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "Hint" not in result.output


def test_report_html_without_a_plan_exits_1(tmp_path: Path) -> None:
    result = _invoke("report", str(_planless(tmp_path)), "--format", "html")
    assert result.exit_code == 1
    assert "plan.json does not exist" in result.output


def test_report_html_all_valid_writes_reports(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    for name in (RUN_HTML, RUN_MD):
        (run_dir / name).unlink()
    store = RunStore(run_dir, redactor=Redactor())
    page = run_dir / store.task_report_href(store.read_plan().tasks[0].key)
    page.unlink()
    result = _invoke("report", str(run_dir), "--format", "html")
    assert result.exit_code == 0, result.output
    assert "Generated 3 HTML report(s)" in result.output
    assert f"[OK] Wrote {page}" in result.output
    assert page.is_file()
    assert (run_dir / RUN_HTML).is_file()
    assert not (run_dir / RUN_MD).exists(), "-f html writes only the HTML pages"


def test_report_html_refuses_output(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    out = tmp_path / "single.html"
    result = _invoke("report", str(run_dir), "--format", "html", "--output", str(out))
    assert result.exit_code == 2
    assert "Invalid value for --output: cannot hold HTML reports" in " ".join(unstyle(result.output).split())
    assert not out.exists()


def test_report_html_skips_a_quarantined_replicate(smoke_task: str, tmp_path: Path) -> None:
    run_dir = _run(tmp_path, smoke_task)
    store = RunStore(run_dir, redactor=Redactor())
    key = store.read_plan().tasks[0].key
    page = run_dir / store.task_report_href(key)
    page.unlink()
    (store.replicate_dir(key) / EXECUTION_JSON).write_text("{ torn", encoding="utf-8")
    store.append_row(key)
    result = _invoke("report", str(run_dir), "--format", "html")
    assert result.exit_code == 0, result.output
    assert not page.exists()
    run_html = (run_dir / RUN_HTML).read_text(encoding="utf-8")
    assert "quarantined: execution.json" in run_html
    assert "task.html" not in run_html


def test_report_redacts_the_shells_credential_values(
    smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The smoke task's records hold its proof text; a shell that holds it as a credential value
    gets pages without it."""
    run_dir = _run(tmp_path, smoke_task)
    store = RunStore(run_dir, redactor=Redactor())
    page = run_dir / store.task_report_href(store.read_plan().tasks[0].key)
    monkeypatch.setenv("CUSTOM_TOKEN", SMOKE_PROOF)
    result = _invoke("report", str(run_dir), "--format", "html")
    assert result.exit_code == 0, result.output
    assert REDACTED in page.read_text(encoding="utf-8")
    assert SMOKE_PROOF not in page.read_text(encoding="utf-8")
    assert SMOKE_PROOF not in (run_dir / RUN_HTML).read_text(encoding="utf-8")


@pytest.mark.parametrize("args", [(), ("-f", "junit")], ids=["md", "junit"])
def test_report_output_file_redacts_the_shells_credential_values(
    smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    """``-o FILE`` is outside the run, and it still drops a value the shell holds as a credential."""
    run_dir = _run(tmp_path, smoke_task)
    out = tmp_path / "out" / "report.txt"
    monkeypatch.setenv("CUSTOM_TOKEN", SMOKE_TASK_ID)
    result = _invoke("report", str(run_dir), *args, "-o", str(out))
    assert result.exit_code == 0, result.output
    assert REDACTED in out.read_text(encoding="utf-8")
    assert SMOKE_TASK_ID not in out.read_text(encoding="utf-8")


def _two_variant_run(tmp_path: Path, task: str) -> tuple[Path, str, str]:
    """An agentless run of two variants, and their ids in plan order."""
    run_dir = tmp_path / "run"
    experiment = str(REPO / "experiments" / "smoke_variants.yaml")
    result = _invoke("run", task, "-e", experiment, "--run-dir", str(run_dir))
    assert result.exit_code == 0, result.output
    first, second = variant_ids(RunStore(run_dir, redactor=Redactor()).read_plan())
    return run_dir, first, second


def _tree(run_dir: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in run_dir.rglob("*") if path.is_file()}


def test_report_variant_prints_that_variants_page(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, second = _two_variant_run(tmp_path, smoke_task)
    result = _invoke("report", str(run_dir), "--variant", first)
    assert result.exit_code == 0, result.output
    assert f"Variant Report: {first}" in result.stdout
    assert second not in result.stdout


def test_report_variant_repeated_prints_each_page_in_order(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, second = _two_variant_run(tmp_path, smoke_task)
    result = _invoke("report", str(run_dir), "--variant", second, "--variant", first)
    assert result.exit_code == 0, result.output
    assert 0 <= result.stdout.index(f"Variant Report: {second}") < result.stdout.index(f"Variant Report: {first}")


def test_report_variant_duplicate_is_one_page(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, _ = _two_variant_run(tmp_path, smoke_task)
    result = _invoke("report", str(run_dir), "--variant", first, "--variant", first)
    assert result.exit_code == 0, result.output
    assert result.stdout.count(f"Variant Report: {first}") == 1


def test_report_variant_output_file_written(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, second = _two_variant_run(tmp_path, smoke_task)
    before = _tree(run_dir)
    out = tmp_path / "page.md"
    result = _invoke("report", str(run_dir), "--variant", first, "--variant", second, "-o", str(out))
    assert result.exit_code == 0, result.output
    pages = [(run_dir / v / VARIANT_MD).read_text(encoding="utf-8") for v in (first, second)]
    assert out.read_text(encoding="utf-8") == "\n\n".join(pages)
    assert _tree(run_dir) == before, "-f md --variant writes nothing into the run"


def test_report_unknown_variant_exits_2_and_lists_the_variants(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, second = _two_variant_run(tmp_path, smoke_task)
    result = _invoke("report", str(run_dir), "--variant", first.upper())
    assert result.exit_code == 2
    output = unstyle(result.output)
    assert f"no variant '{first.upper()}' in this run" in output
    assert f"{first}, {second}" in output


def test_report_variant_with_junit_exits_2(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, _ = _two_variant_run(tmp_path, smoke_task)
    result = _invoke("report", str(run_dir), "-f", "junit", "--variant", first)
    assert result.exit_code == 2
    assert "one testsuite per variant" in unstyle(result.output)
    assert not (run_dir / JUNIT_XML).exists()


def test_report_variant_html_writes_only_that_variants_page(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, second = _two_variant_run(tmp_path, smoke_task)
    for path in (run_dir / RUN_HTML, run_dir / first / VARIANT_HTML, run_dir / second / VARIANT_HTML):
        path.unlink()
    result = _invoke("report", str(run_dir), "-f", "html", "--variant", first)
    assert result.exit_code == 0, result.output
    assert f"[OK] Wrote {run_dir / first / VARIANT_HTML}" in result.output
    assert "Generated 1 HTML report(s)" in result.output
    assert (run_dir / first / VARIANT_HTML).is_file()
    assert not (run_dir / second / VARIANT_HTML).exists()
    assert not (run_dir / RUN_HTML).exists()


def test_report_variant_html_refuses_output(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, _ = _two_variant_run(tmp_path, smoke_task)
    out = tmp_path / "v.html"
    result = _invoke("report", str(run_dir), "-f", "html", "--variant", first, "-o", str(out))
    assert result.exit_code == 2
    assert "Invalid value for --output: cannot hold HTML reports" in " ".join(unstyle(result.output).split())
    assert not out.exists()


@windows_modes
@root_modes
def test_report_variant_markdown_works_on_a_read_only_run(smoke_task: str, tmp_path: Path) -> None:
    run_dir, first, _ = _two_variant_run(tmp_path, smoke_task)
    with _read_only(run_dir):
        result = _invoke("report", str(run_dir), "--variant", first)
    assert result.exit_code == 0, result.output
    assert f"Variant Report: {first}" in result.stdout


def test_report_variant_on_a_run_without_a_plan_exits_1_with_the_hint(tmp_path: Path) -> None:
    result = _invoke("report", str(_planless(tmp_path)), "--variant", "any")
    assert result.exit_code == 1
    assert "plan.json does not exist" in result.output
    assert HINT in result.output


@pytest.mark.parametrize("where", ["a run directory", "a missing path"])
def test_report_rebuild_is_refused_with_its_replacement(where: str, tmp_path: Path) -> None:
    run_dir = tmp_path if where == "a run directory" else tmp_path / "absent"
    result = runner.invoke(app, ["report", str(run_dir), "--rebuild"], env={"COLUMNS": "200"})
    assert result.exit_code == 2, result.output
    assert (
        "Invalid value for '--rebuild': was removed in 0.20; run `coder-eval aggregate <run_dir>` to rebuild "
        "run.json and the reports" in unstyle(result.output)
    )
