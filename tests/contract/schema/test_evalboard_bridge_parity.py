"""The Evalboard bridge keys of a migrated fixture run equal the old ``run.json``
(ADR 0030#bridge-writes-0-12).

The tally and row gates prove the ``Tally`` and ``RowSummary`` against the old files, and
they stay after the bridge. This gate proves the bytes on disk that the old Evalboard reads, and
the bridge's removal deletes it. Three differences are masked, each by name below.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.bridge import LEGACY_RATES, LEGACY_TALLY_FIELDS
from coder_eval.pipeline.legacy.reader import normalise_legacy
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.reports.publish import publish
from tests.contract.schema.test_reindex_matches_old_run_json import (
    UNCOMPARABLE_ROW_KEYS,
    _captured,
    _complete_runs,
    _runs,
    _same,
    _same_stored,
)


EVALBOARD_ENVIRONMENT_KEYS = ("coder_eval", "git_commit", "skills_git_commit", "cli_version", "tool_plugins")
"""The ``environment_info`` keys the Evalboard reads. Mask (c): the others are not compared."""

HEADER_KEYS = (*LEGACY_TALLY_FIELDS, *LEGACY_RATES, "max_parallel", "skipped_tasks", "framework_version")


def _old_and_new(run: Path, tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    migrated = migrate_run(run, tmp_path / run.name, redactor=Redactor())
    publish(migrated.store, migrated.index)
    old = json.loads((run / "run.json").read_text(encoding="utf-8"))
    new = json.loads((tmp_path / run.name / "run.json").read_text(encoding="utf-8"))
    return old, new


@pytest.mark.parametrize("run", _complete_runs(), ids=lambda path: path.name)
def test_the_header_matches_the_old_run_json(run: Path, tmp_path: Path) -> None:
    old, new = _old_and_new(run, tmp_path)
    problems = [
        f"{name}: {new[name]!r} != {old[name]!r}"
        for name in HEADER_KEYS
        if name in old and not _same(new[name], old[name])
    ]
    problems += [
        f"environment_info.{name}: {new['environment_info'].get(name)!r} != {old['environment_info'][name]!r}"
        for name in EVALBOARD_ENVIRONMENT_KEYS
        if name in old["environment_info"]
        and not _same(new["environment_info"].get(name), old["environment_info"][name])
    ]
    assert problems == [], f"{run.name}:\n" + "\n".join(f"  {problem}" for problem in problems)


@pytest.mark.parametrize("run", _complete_runs(), ids=lambda path: path.name)
def test_the_times_match_the_old_run_json(run: Path, tmp_path: Path) -> None:
    """Mask (a): the new start has the ``Z`` of arch#values-records. Mask (b): the old end and duration
    were taken at the process end, after the last replicate, so the new ones are not later."""
    old, new = _old_and_new(run, tmp_path)
    assert new["start_time"].removesuffix("Z") == old["start_time"]
    assert datetime.fromisoformat(new["end_time"].removesuffix("Z")) <= datetime.fromisoformat(old["end_time"])
    assert 0 <= new["total_duration_seconds"] <= old["total_duration_seconds"]


@pytest.mark.parametrize("run", _runs(), ids=lambda path: path.name)
def test_every_captured_task_result_matches_the_old_row(run: Path, tmp_path: Path) -> None:
    """Every old key, ``duration`` included: a migrated grade must not add its grading twice."""
    old, new = _old_and_new(run, tmp_path)
    captured = {key[1:] for key in _captured() if key[0] == run.name}
    results = {(row["key"]["variant_id"], row["task_id"], row["replicate_index"]): row for row in new["task_results"]}
    problems: list[str] = []
    for old_row in old.get("task_results", []):
        key = (old_row.get("variant_id") or "default", old_row["task_id"], old_row.get("replicate_index") or 0)
        if key not in captured:
            continue
        result = results[key]
        problems += [
            f"{key[1]}.{name}: {result.get(name)!r} != {value!r}"
            for name, value in normalise_legacy(old_row).items()
            if name not in UNCOMPARABLE_ROW_KEYS and not _same_stored(name, result.get(name), value)
        ]
    assert problems == [], f"{run.name}:\n" + "\n".join(f"  {problem}" for problem in problems)
