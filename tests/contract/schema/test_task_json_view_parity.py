"""The decision gate: ``task_json_view(records_from_legacy(old))`` reproduces ``old``.

Over all 22 captured replicates, for every field the old record carries. The only normalisation
is :func:`normalise_legacy` (retired keys); there is no exclusion list. A key the old record
does not carry is a field that the current records add, and ``legacy_compare.NEW_KEYS`` names
every one, so a new one is a failing test rather than a silent pass. Two floats are equal within
``rel_tol=1e-12``, because two of the fixture durations do not survive the seconds conversion bit
for bit.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.reader import normalise_legacy, records_from_legacy
from coder_eval.schema.records.common import ReplicateKey
from tests.contract.schema.legacy_compare import Difference, compare, new_keys


FIXTURE_RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
MANIFEST = FIXTURE_RUNS / "MANIFEST.json"

PRE_BASELINE_VALUES: dict[tuple[str, str], str] = {
    ("skill-flow-datafabric-smoke-activation-positive", "command_stats.avg_command_time_ms"): (
        "the capture wrote 0.0 for a run that timed no command; 0.12.7's own "
        "calculate_command_statistics returns None there, and CLAUDE.md forbids the zero"
    )
}
"""The one stored value the projection deliberately does not reproduce, with the reason."""


def _replicates() -> list[tuple[str, Path]]:
    """Every captured replicate, named ``<run>/<task>`` so the ids are unique and readable."""
    entries = json.loads(MANIFEST.read_text(encoding="utf-8"))
    out: list[tuple[str, Path]] = []
    for entry in entries:
        _, run, _, task, _ = entry["replicate"].split("/")
        out.append((f"{run}/{task}", FIXTURE_RUNS.parent / entry["replicate"]))
    return out


def _row_for(directory: Path) -> dict[str, Any] | None:
    run_json = directory.parents[2] / "run.json"
    if not run_json.is_file():
        return None
    variant, task, replicate = directory.parts[-3], directory.parts[-2], int(directory.parts[-1])
    for row in json.loads(run_json.read_text(encoding="utf-8")).get("task_results", []):
        matches = (row.get("variant_id") or "default", row.get("task_id"), row.get("replicate_index") or 0)
        if matches == (variant, task, replicate):
            return row
    return None


def _view_and_expected(directory: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    old = json.loads((directory / "task.json").read_text(encoding="utf-8"))
    records = records_from_legacy(
        old, row=_row_for(directory), run_id=directory.parents[2].name, key=_key_of(directory)
    )
    view = task_json_view(records)
    return _json(view), _json(normalise_legacy(old))


def _key_of(directory: Path) -> ReplicateKey:
    """The replicate a directory addresses. The path is the key's one home."""
    return ReplicateKey(variant_id=directory.parts[-3], task_id=directory.parts[-2], replicate=int(directory.parts[-1]))


def _json(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


@pytest.mark.parametrize(("name", "directory"), _replicates(), ids=[name for name, _ in _replicates()])
def test_the_projection_reproduces_every_field_the_old_record_carries(name: str, directory: Path) -> None:
    view, old = _view_and_expected(directory)
    excused = {key for (replicate, key) in PRE_BASELINE_VALUES if name.endswith(f"/{replicate}")}
    problems = [
        problem for problem in compare(view, old, rounded_durations=True) if problem.path.lstrip(".") not in excused
    ]
    assert problems == [], f"{name}:\n" + "\n".join(f"  {problem}" for problem in problems)


@pytest.mark.parametrize(("name", "directory"), _replicates(), ids=[name for name, _ in _replicates()])
def test_the_projection_emits_no_key_the_records_did_not_earn(name: str, directory: Path) -> None:
    view, old = _view_and_expected(directory)
    unexpected = new_keys(view, old)
    assert unexpected == [], f"{name}: the projection invented {unexpected}"


def test_the_manifest_lists_every_captured_replicate() -> None:
    assert len(_replicates()) == 22


def test_the_excused_value_is_the_only_one() -> None:
    """A second entry here means the projection lost a fact; it has to be argued, not added."""
    assert len(PRE_BASELINE_VALUES) == 1


def test_new_keys_names_an_unknown_key() -> None:
    assert new_keys({"a": 1, "x": 2}, {"a": 1}) == [".x"]


def test_compare_reports_a_changed_value() -> None:
    view, old = {"a": {"b": 1}, "c": "x", "d": 2}, {"a": {"b": 3}, "c": "y", "d": 2}
    assert compare(view, old) == [Difference(".a.b", "value", 1, 3), Difference(".c", "value", "x", "y")]


def test_compare_tells_a_boolean_from_a_number() -> None:
    assert compare({"a": True}, {"a": 1}) == [Difference(".a", "value", True, 1)]
