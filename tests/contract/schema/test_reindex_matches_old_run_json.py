"""A migrated run re-indexes to the same tallies and the same rows as its old ``run.json``.

Tallies are compared on the 13 runs whose ``run.json`` lists exactly the replicates the fixture
set holds. The other five list rows whose replicate directories were never captured, so their
totals describe work that is not on disk and a migrated tally cannot match them. Row fields are
compared on every captured replicate of all 18, by the row's own names, with no
mapping table (ADR 0030#migrate-drops-retired-key).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.bridge import LEGACY_RATES, LEGACY_TALLY_FIELDS, SCORE_FIELDS
from coder_eval.pipeline.legacy.compat import legacy_status
from coder_eval.pipeline.legacy.reader import normalise_legacy
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.schema.records.common import Measured, score_value
from coder_eval.schema.records.index import RowSummary, RunIndex
from tests.contract.schema.legacy_compare import compare
from tests.contract.schema.test_row_summary_covers_old_row_keys import RETIRED_ROW_KEYS


FIXTURE_RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
MANIFEST = FIXTURE_RUNS / "MANIFEST.json"

UNCOMPARABLE_ROW_KEYS: frozenset[str] = frozenset({"expected_seconds", "task_definition_hash"})
"""The two retired keys that actually reach a captured row. 0.12.7 writes neither, so the current
records carry no field for them; see :data:`RETIRED_ROW_KEYS`."""


def _runs() -> list[Path]:
    return sorted(path.parent for path in FIXTURE_RUNS.glob("*/run.json"))


def _captured() -> set[tuple[str, str, str, int]]:
    entries = json.loads(MANIFEST.read_text(encoding="utf-8"))
    out: set[tuple[str, str, str, int]] = set()
    for entry in entries:
        _, run, variant, task, replicate = entry["replicate"].split("/")
        out.add((run, variant, task, int(replicate)))
    return out


def _complete_runs() -> list[Path]:
    """The runs whose ``run.json`` lists exactly the replicates the fixture set holds."""
    captured = _captured()
    complete: list[Path] = []
    for run in _runs():
        rows = json.loads((run / "run.json").read_text(encoding="utf-8")).get("task_results", [])
        listed = {
            (row.get("variant_id") or "default", row.get("task_id"), row.get("replicate_index") or 0) for row in rows
        }
        if listed == {key[1:] for key in captured if key[0] == run.name}:
            complete.append(run)
    return complete


def _migrated(run: Path, tmp_path: Path) -> RunIndex:
    return migrate_run(run, tmp_path / run.name, redactor=Redactor()).index


def _same(new: Any, old: Any) -> bool:
    """The fixture comparator, so a nested duration gets the same float tolerance."""
    return compare(new, old) == []


def _same_stored(name: str, new: Any, old: Any) -> bool:
    """`_same` for a value read back from a written row, under ``name``, so a duration the store
    rounded (arch#values-records) gets the same tolerance as in the write-then-read gate."""
    return compare({name: new}, {name: old}, rounded_durations=True) == []


def _row_value(row: RowSummary, key: str) -> Any:
    """The row's value in the old record's vocabulary: a ``Score`` reads back as its number."""
    if key in SCORE_FIELDS:
        return score_value(getattr(row, key))
    if key == "status":
        return legacy_status(row.status)
    if key == "error_category":
        return row.error_category.value if row.error_category is not None else None
    return row.model_dump(mode="json").get(key)


def test_every_excluded_key_is_a_retired_one_that_reaches_a_row() -> None:
    """A key is excluded only when a captured row carries it AND no baseline writer produces it."""
    assert UNCOMPARABLE_ROW_KEYS <= RETIRED_ROW_KEYS
    reached = {
        key
        for run in _runs()
        for row in json.loads((run / "run.json").read_text(encoding="utf-8")).get("task_results", [])
        if (row.get("variant_id") or "default", row.get("task_id"), row.get("replicate_index") or 0)
        in {entry[1:] for entry in _captured() if entry[0] == run.name}
        for key in row
    }
    assert RETIRED_ROW_KEYS & reached == UNCOMPARABLE_ROW_KEYS


def test_thirteen_of_the_eighteen_runs_are_complete() -> None:
    """The plan's research said sixteen; the fixture set says thirteen. The data decides."""
    assert len(_runs()) == 18
    assert len(_complete_runs()) == 13


@pytest.mark.parametrize("run", _complete_runs(), ids=lambda path: path.name)
def test_the_run_tally_matches_the_old_counts(run: Path, tmp_path: Path) -> None:
    old = json.loads((run / "run.json").read_text(encoding="utf-8"))
    tally = _migrated(run, tmp_path).tallies.run
    problems = [
        f"{old_name}: {getattr(tally, field)!r} != {old[old_name]!r}"
        for old_name, field in LEGACY_TALLY_FIELDS.items()
        if old_name in old and not _same(getattr(tally, field), old[old_name])
    ]
    assert problems == [], f"{run.name}:\n" + "\n".join(f"  {problem}" for problem in problems)


@pytest.mark.parametrize("run", _complete_runs(), ids=lambda path: path.name)
def test_the_run_rates_match_the_old_rates(run: Path, tmp_path: Path) -> None:
    old = json.loads((run / "run.json").read_text(encoding="utf-8"))
    tally = _migrated(run, tmp_path).tallies.run
    for name in LEGACY_RATES:
        rate = getattr(tally, name)
        value = rate.value if isinstance(rate, Measured) else None
        assert _same(value, old.get(name)), f"{run.name}.{name}: {value!r} != {old.get(name)!r}"


@pytest.mark.parametrize("run", _runs(), ids=lambda path: path.name)
def test_every_captured_row_matches_field_for_field(run: Path, tmp_path: Path) -> None:
    old_rows = json.loads((run / "run.json").read_text(encoding="utf-8")).get("task_results", [])
    captured = {key[1:] for key in _captured() if key[0] == run.name}
    rows = {(row.key.variant_id, row.key.task_id, row.key.replicate): row for row in _migrated(run, tmp_path).rows}

    problems: list[str] = []
    for old_row in old_rows:
        key = (old_row.get("variant_id") or "default", old_row["task_id"], old_row.get("replicate_index") or 0)
        if key not in captured:
            continue
        row = rows[key]
        expected = normalise_legacy(old_row)
        problems += [
            f"{key[1]}.{name}: {_row_value(row, name)!r} != {value!r}"
            for name, value in expected.items()
            if name not in UNCOMPARABLE_ROW_KEYS and not _same_stored(name, _row_value(row, name), value)
        ]
    assert problems == [], f"{run.name}:\n" + "\n".join(f"  {problem}" for problem in problems)


@pytest.mark.parametrize("run", _runs(), ids=lambda path: path.name)
def test_a_migrated_run_has_one_row_per_replicate_directory(run: Path, tmp_path: Path) -> None:
    """The plan is the source of truth for the key set, and migration plans what is on disk."""
    assert len(_migrated(run, tmp_path).rows) == len(sorted(run.glob("*/*/*/task.json")))
