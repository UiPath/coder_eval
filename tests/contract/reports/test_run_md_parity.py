"""A migrated fixture run renders its captured `run.md`, byte for byte.

On the complete runs the whole text is compared, section by section and then whole, with two
masks: the `**Duration**` line and the `## Environment` section, which arch#run-md-junit-publish drops. On the
partial runs every rendered row and note must be a line of the captured section: their totals
describe rows that were never captured. The captures predate the agent and grading time, so
those columns and averages are taken out of the rendering first.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.extract import extracts
from coder_eval.reports.markdown import render_run_md
from coder_eval.reports.run_view import run_view
from tests.contract.schema.test_reindex_matches_old_run_json import FIXTURE_RUNS, _complete_runs, _runs


MASKED: dict[str, str] = {
    "**Duration**": "a line: RunIndex has no run window (arch#run-md-junit-publish)",
    "## Environment": "a section: no run-level record keeps the host environment (arch#run-md-junit-publish)",
}
"""Strict: `test_every_mask_removes_something` fails when a mask matches no captured run."""

KNOWN_DIFFERENCES: dict[tuple[str, str], str] = {
    (run, "Generation Metrics"): "captured before 0.12.7 added the Startup, Generation, Tool exec and Teardown columns"
    for run in ("2026-02-24_20-07-27", "2026-02-24_21-23-06", "live-opencode2")
}
"""Strict: an entry whose difference is gone fails `test_the_known_differences_are_still_different`."""

KNOWN_ROW_DIFFERENCES: dict[tuple[str, str], tuple[str, str]] = {
    ("2026-02-27_20-16-41", "Generation Metrics"): (
        "| byod_smoke_test | 0.0s | 0 | 0 | N/A | — | — | — | — |",
        "| byod_smoke_test | 0.0s | 0 | — | N/A | — | — | — | — |",
    ),
}
"""Strict: (captured line, rendered line). An unmeasured assistant-turn count is a dash (arch#run-md-junit-publish)."""

PARTIAL_RUNS = ("2026-02-27_14-19-00", "2026-02-27_20-16-41", "2026-02-27_20-19-03")
ROW_SECTIONS = ("Task Details", "Generation Metrics", "Token Usage", "Run-time Notes")

EXCLUDED: dict[str, str] = {
    "2026-02-19_04-17-25": "captured under older notes wording (`cumulative SDK turns`)",
    "2026-02-22_04-18-06": "its column sets were decided over rows that were never captured",
}


AFTER_THE_BASELINE_COLUMNS = frozenset({"Driver", "Agent Wall", "Grading"})
"""The `run.md` table columns that the captures predate."""

AFTER_THE_BASELINE_LINES = ("- **Avg Agent Wall**", "- **Avg Grading**", "- **Thinking Level**")
"""The `run.md` summary and Agent Settings lines that the captures predate."""

RENAMED_LINES = {"- **Avg score of graded rows**": "- **Avg Reliability Score**"}
"""A renamed summary line, mapped back to its captured label so its value still
compares byte for byte. Strict: a rename that matches nothing fails
`test_every_rename_matches_something`."""


def _render(run: Path, tmp_path: Path) -> str:
    out = tmp_path / run.name
    index = migrate_run(run, out, redactor=Redactor()).index
    store = RunStore(out, redactor=Redactor())
    return render_run_md(run_view(index, extracts(store, index), plan=store.read_plan()))


def _rendered(run: Path, tmp_path: Path) -> str:
    return _as_the_baseline(_render(run, tmp_path))


def _as_the_baseline(text: str) -> str:
    """The rendering without the lines and table columns the captures predate, and with each
    renamed line under its captured label."""
    kept: list[str] = []
    dropped: list[int] = []
    for line in text.split("\n"):
        if line.startswith(AFTER_THE_BASELINE_LINES):
            continue
        for new, old in RENAMED_LINES.items():
            if line.startswith(new):
                line = old + line.removeprefix(new)
        if not line.startswith("|"):
            dropped = []
            kept.append(line)
            continue
        cells = line.split("|")
        if line.startswith("| Task ID |"):
            dropped = [index for index, cell in enumerate(cells) if cell.strip() in AFTER_THE_BASELINE_COLUMNS]
        kept.append("|".join(cell for index, cell in enumerate(cells) if index not in dropped))
    return "\n".join(kept)


def _captured(run: Path) -> str:
    text = (run / "run.md").read_text(encoding="utf-8")
    line, section = MASKED
    kept = "\n".join(row for row in text.split("\n") if not row.startswith(line))
    return kept.split(f"\n\n{section}\n")[0].rstrip("\n")


def sections(text: str) -> dict[str, str]:
    """``header`` and each ``## `` section's body, trailing newlines stripped."""
    head, *parts = text.split("\n## ")
    out = {"header": head}
    for part in parts:
        name, _, body = part.partition("\n")
        out[name] = body.rstrip("\n")
    return out


def _complete_names() -> list[str]:
    return [run.name for run in _complete_runs()]


@pytest.mark.parametrize("name", _complete_names())
def test_a_complete_run_renders_its_captured_sections(name: str, tmp_path: Path) -> None:
    run = FIXTURE_RUNS / name
    rendered, captured = _rendered(run, tmp_path), _captured(run)
    new, old = sections(rendered), sections(captured)
    assert list(new) == list(old)
    differing = {section for section in old if new[section] != old[section]}
    assert differing == {section for run_name, section in KNOWN_DIFFERENCES if run_name == name}
    if not differing:
        assert rendered == captured


@pytest.mark.parametrize("name", PARTIAL_RUNS)
def test_a_partial_run_renders_its_captured_rows(name: str, tmp_path: Path) -> None:
    run = FIXTURE_RUNS / name
    new, old = sections(_rendered(run, tmp_path)), sections(_captured(run))
    compared = 0
    for section in ROW_SECTIONS:
        lines = [
            line
            for line in new.get(section, "").splitlines()
            if line.startswith(("| ", "> ")) and not line.startswith(("| Task ID |", "| Tool |"))
        ]
        captured = old.get(section, "").splitlines()
        if (name, section) in KNOWN_ROW_DIFFERENCES:
            was, now = KNOWN_ROW_DIFFERENCES[name, section]
            assert was in captured, section
            captured = [now if line == was else line for line in captured]
        assert [line for line in lines if line not in captured] == [], section
        compared += len(lines)
    assert compared > 0


def test_the_known_differences_are_still_different(tmp_path: Path) -> None:
    for run_name, section in KNOWN_DIFFERENCES:
        run = FIXTURE_RUNS / run_name
        assert sections(_rendered(run, tmp_path))[section] != sections(_captured(run))[section]
    for (run_name, section), (was, now) in KNOWN_ROW_DIFFERENCES.items():
        rendered = sections(_rendered(FIXTURE_RUNS / run_name, tmp_path))[section].splitlines()
        assert now in rendered
        assert was not in rendered


def test_every_fixture_run_is_compared_or_excluded_by_name() -> None:
    complete = set(_complete_names())
    partial = {run.name for run in _runs()} - complete
    assert partial == set(PARTIAL_RUNS) | set(EXCLUDED)


def test_every_mask_removes_something() -> None:
    line, section = MASKED
    for name in _complete_names():
        text = (FIXTURE_RUNS / name / "run.md").read_text(encoding="utf-8")
        assert any(row.startswith(line) for row in text.split("\n")), name
        assert f"\n{section}\n" in text, name


def test_every_rename_matches_something(tmp_path: Path) -> None:
    rendered = "\n".join(_render(run, tmp_path) for run in _complete_runs())
    assert [new for new in RENAMED_LINES if f"\n{new}" not in rendered] == []
