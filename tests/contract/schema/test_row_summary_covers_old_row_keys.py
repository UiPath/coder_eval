"""Every key a 0.12.7 ``run.json`` row carries is a :class:`RowSummary` field name.

There is no mapping table. A key the row writer retired before
0.12.7 is named in :data:`RETIRED_ROW_KEYS` instead, because reviving a field no
writer produces would be carrying a dead slot forward. A key in :data:`RETIRED_KEYS` has no
field either: ``turns_remaining_at_stop`` is the model-turn headroom, which the current records do not keep.
The 0.11.5 cap flag ``max_turns_exhausted`` is a field of its own (ADR 0030#migrate-drops-retired-key).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.pipeline.legacy.reader import RETIRED_KEYS, normalise_legacy
from coder_eval.schema.inputs.agent_config import kind_configs
from coder_eval.schema.records.index import RowSummary


FIXTURE_RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"

RETIRED_ROW_KEYS: frozenset[str] = frozenset({"expected_seconds", "mature_skipped", "task_definition_hash"})
"""Row keys only the two runs older than 0.12.7 carry. 0.12.7 writes none of them."""


def _run_files() -> list[Path]:
    return sorted(FIXTURE_RUNS.glob("*/run.json"))


def _row_keys(path: Path) -> set[str]:
    document = json.loads(path.read_text(encoding="utf-8"))
    return {key for row in document.get("task_results", []) for key in row}


def test_the_fixture_set_is_present() -> None:
    assert len(_run_files()) == 18


@pytest.mark.parametrize("path", _run_files(), ids=lambda path: path.parent.name)
def test_every_old_row_key_is_a_row_summary_field(path: Path) -> None:
    fields = set(RowSummary.model_fields)
    missing = sorted(key for key in _row_keys(path) - RETIRED_ROW_KEYS - RETIRED_KEYS if key not in fields)
    assert missing == [], f"{path.parent.name}: RowSummary has no field for {missing}"


def test_the_retired_keys_are_only_in_the_two_pre_baseline_runs() -> None:
    carriers = {path.parent.name for path in _run_files() if _row_keys(path) & RETIRED_ROW_KEYS}
    assert carriers == {"2026-02-19_04-17-25", "2026-02-22_04-18-06"}


def test_the_retired_model_turn_headroom_is_observed() -> None:
    seen = {key for path in _run_files() for key in _row_keys(path)}
    assert "turns_remaining_at_stop" in seen
    assert "turns_remaining_at_stop" in RETIRED_KEYS


def test_the_0_11_5_cap_flag_is_a_row_field() -> None:
    assert "max_turns_exhausted" in RowSummary.model_fields


def test_a_retired_config_key_is_really_gone_from_the_models() -> None:
    """:data:`RETIRED_KEYS` may only name a key no model can still emit.

    It is `RETIRED_ROW_KEYS`'s counterpart on the `migrate` path, and it matches a BARE name at
    any depth. A name retired while its field still exists would drop the field's every value
    out of a stored task on the way in, so the field's absence is checked here rather than
    assumed.
    """
    for name in RETIRED_KEYS:
        carriers = [kind for kind, model in kind_configs().items() if name in model.model_fields]
        assert not carriers, f"{name} is still a field of {carriers}; retiring it would drop real values"


def test_a_retired_config_key_is_dropped_at_any_depth_and_nothing_else_is() -> None:
    """The rule is the bare name, wherever it sits: that is its reach and its whole risk."""
    retired, *_ = sorted(RETIRED_KEYS)
    old = {"agent": {retired: True, "type": "claude-code"}, "iterations": [{retired: False, "kept": 1}]}
    assert normalise_legacy(old) == {"agent": {"type": "claude-code"}, "iterations": [{"kept": 1}]}
