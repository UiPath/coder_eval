"""Each cap migrates and projects under its own 0.12.7 name, on both captured cap records (ADR 0030)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.reader import normalise_legacy, records_from_legacy
from coder_eval.schema.records.common import Measured, Outcome, ReplicateKey, Score, Unmeasured


RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
MODEL_TURN_CAP_0_11_5 = RUNS / "2026-02-19_04-17-25/default/skill-platform-is-testmanager-attachments/00/task.json"
TOOL_CALL_CAP_0_12_1 = RUNS / "2026-02-27_14-19-00/default/smoke_task_timeout/00/task.json"
MODEL_TURN_HEADROOM = RUNS / "2026-02-22_04-18-06/default/skill-flow-datafabric-smoke-activation-positive/00/task.json"


def _old(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _migrated(old: dict[str, Any]) -> tuple[Outcome, dict[str, Any]]:
    key = ReplicateKey(variant_id="default", task_id=old["task_id"], replicate=0)
    records = records_from_legacy(old, row=None, run_id="run", key=key)
    view = task_json_view(records)
    return records.execution.outcome, view


def test_a_0_11_5_model_turn_cap_migrates_as_the_model_turn_cap() -> None:
    outcome, view = _migrated(_old(MODEL_TURN_CAP_0_11_5))
    assert outcome is Outcome.MODEL_TURN_CAP
    assert view["final_status"] == "MAX_TURNS_EXHAUSTED"
    assert (view["max_turns_exhausted"], view["tool_calls_exhausted"]) == (True, False)
    assert view["iterations"][-1]["max_turns_exhausted"] is True


def test_a_0_12_1_tool_call_cap_migrates_as_the_tool_call_cap() -> None:
    outcome, view = _migrated(_old(TOOL_CALL_CAP_0_12_1))
    assert outcome is Outcome.TOOL_CALL_CAP
    assert view["final_status"] == "TOOL_CALLS_EXHAUSTED"
    assert (view["max_turns_exhausted"], view["tool_calls_exhausted"]) == (False, True)


def test_a_capped_success_keeps_its_cap_flag() -> None:
    """0.12.7 writes a capped run whose criteria passed as ``SUCCESS`` with the flag set."""
    outcome, view = _migrated({**_old(MODEL_TURN_CAP_0_11_5), "final_status": "SUCCESS"})
    assert outcome is Outcome.MODEL_TURN_CAP
    assert view["max_turns_exhausted"] is True


def test_normalise_legacy_keeps_both_cap_names_and_drops_the_model_turn_headroom() -> None:
    old = {"final_status": "MAX_TURNS_EXHAUSTED", "max_turns_exhausted": True, "turns_remaining_at_stop": 1}
    assert normalise_legacy(old) == {"final_status": "MAX_TURNS_EXHAUSTED", "max_turns_exhausted": True}


def test_a_migrated_model_turn_headroom_is_not_tool_call_headroom() -> None:
    """0.12.7's ``turns_remaining_at_stop`` counts model turns; the current field counts tool calls."""
    old = _old(MODEL_TURN_HEADROOM)
    assert old["early_stop"]["turns_remaining_at_stop"] is not None
    key = ReplicateKey(variant_id="default", task_id=old["task_id"], replicate=0)
    early_stop = records_from_legacy(old, row=None, run_id="run", key=key).execution.early_stop
    assert early_stop is not None
    assert early_stop.tool_calls_remaining_at_stop is None


def test_normalise_legacy_keeps_both_keys_apart() -> None:
    old = {"turns_remaining_at_stop": 3, "tool_calls_remaining_at_stop": 5}
    assert normalise_legacy(old) == {"tool_calls_remaining_at_stop": 5}


def test_normalise_legacy_drops_the_key_never_a_value() -> None:
    assert normalise_legacy({"note": "turns_remaining_at_stop"}) == {"note": "turns_remaining_at_stop"}


def _with_reference_comparison(score: float | None) -> dict[str, Any]:
    old = _old(TOOL_CALL_CAP_0_12_1)
    old["success_criteria_results"].append(
        {
            "result_kind": "basic",
            "criterion_type": "reference_comparison",
            "description": "close to the reference",
            "score": score,
            "details": None,
            "error": None,
            "evaluation_status": "evaluated",
            "pass_threshold": 0.5,
            "gating": False,
        }
    )
    return old


def _similarity_of(old: dict[str, Any]) -> Score:
    key = ReplicateKey(variant_id="default", task_id=old["task_id"], replicate=0)
    return records_from_legacy(old, row=None, run_id="run", key=key).grades[0].reference_similarity


def test_a_migrated_grade_carries_the_reference_comparison_score() -> None:
    assert _similarity_of(_with_reference_comparison(0.5)) == Measured(value=0.5)


def test_an_unscored_reference_comparison_is_unmeasured() -> None:
    assert _similarity_of(_with_reference_comparison(None)) == Unmeasured()


def test_no_reference_comparison_is_unmeasured() -> None:
    assert _similarity_of(_old(TOOL_CALL_CAP_0_12_1)) == Unmeasured()


@pytest.mark.parametrize(
    ("row", "tags"),
    [({"tags": []}, []), ({}, None), (None, None), ({"tags": ["kept"]}, ["kept"])],
    ids=["an-empty-row-list", "a-row-without-tags", "no-row", "a-row-list"],
)
def test_the_plan_entry_keeps_the_old_rows_tags_only_when_the_row_has_the_key(
    row: dict[str, Any] | None, tags: list[str] | None
) -> None:
    """An empty list the old row wrote still wins over the task's tags."""
    key = ReplicateKey(variant_id="default", task_id="smoke_task_timeout", replicate=0)
    records = records_from_legacy(_old(TOOL_CALL_CAP_0_12_1), row=row, run_id="run", key=key)
    assert records.task_plan.tags == tags
