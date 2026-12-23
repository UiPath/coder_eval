"""The LiteLLM actual-cost join: the JSONL load and the per-attempt credit.

Each ``(turn, attempt)`` entry gets exactly its own calls. The orchestrator cases belong to the
tests of ``pipeline/execute.py``.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.grading.live_cases import trajectory_of
from coder_eval.pipeline.cost_join import apply_actual_cost, load_cost_records
from coder_eval.schema.records.atif import FinalMetrics, Trajectory
from coder_eval.schema.records.common import Cost, Outcome, ReplicateKey, Usage
from coder_eval.schema.records.extension import ModelSpend, TurnEntry, with_extension
from coder_eval.schema.records.views import trajectory_extension, turn_entries


KEY = ReplicateKey(variant_id="v", task_id="t", replicate=1)
RUN = "R"
NONCE = "n1"


def _entry(turn: int, attempt: int = 1, static_cost: float | None = None) -> TurnEntry:
    return TurnEntry(
        turn=turn,
        attempt=attempt,
        outcome=Outcome.COMPLETED,
        usage=Usage(uncached_input=100, output=10),
        cost=Cost(usd=static_cost, source="rate_card") if static_cost is not None else None,
    )


def _trajectory(*entries: TurnEntry) -> Trajectory:
    base = trajectory_of([])
    extension = trajectory_extension(base)
    assert extension is not None
    turns = extension.model_copy(update={"turns": list(entries)})
    return base.model_copy(update={"extra": with_extension(None, turns)})


def _rec(
    turn: int,
    cost: float | None,
    *,
    attempt: int = 1,
    run_id: str = RUN,
    key: str = "v/t/1",
    nonce: str = NONCE,
    cache_read: int = 0,
    call_id: str = "gen",
    **overrides: Any,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "key": key,
        "nonce": nonce,
        "turn": turn,
        "attempt": attempt,
        "call_id": call_id,
        "cost": cost,
        "input": 100,
        "cache_read": cache_read,
        "cache_write": 0,
        "output": 10,
        **overrides,
    }


def _costs(trajectory: Trajectory) -> list[float | None]:
    return [entry.cost.usd if entry.cost is not None else None for entry in turn_entries(trajectory)]


def _calls(trajectory: Trajectory, index: int) -> list[str | None]:
    return [call.call_id for call in turn_entries(trajectory)[index].provider_calls]


class TestLoadCostRecords:
    def test_a_line_that_is_not_utf8_is_skipped_and_the_rest_load(self, tmp_path):
        p = tmp_path / "c.jsonl"
        p.write_bytes(b'{"run_id":"R"}\n\xff\xfe\n{"run_id":"R2"}\n')
        assert [rec["run_id"] for rec in load_cost_records(p)] == ["R", "R2"]

    def test_missing_file_returns_empty(self, tmp_path):
        assert load_cost_records(tmp_path / "nope.jsonl") == []

    def test_skips_blank_and_garbled_and_non_dict_lines(self, tmp_path):
        p = tmp_path / "c.jsonl"
        p.write_text('{"run_id":"R","cost":0.01}\n\n   \n{bad json\n[1,2,3]\n{"run_id":"R2"}\n', encoding="utf-8")
        recs = load_cost_records(p)
        assert len(recs) == 2
        assert recs[0]["run_id"] == "R"
        assert recs[1]["run_id"] == "R2"


class TestApplyActualCost:
    def test_overrides_per_turn_cost_and_attaches_calls(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.5))
        records = [
            _rec(1, 0.01, call_id="g0a", cache_read=64),
            _rec(1, 0.02, call_id="g0b"),
            _rec(2, 0.05, call_id="g1"),
        ]
        joined, rolled, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert credited == 2
        assert _costs(joined) == [pytest.approx(0.03), 0.05]
        entries = turn_entries(joined)
        assert entries[0].cost is not None
        assert entries[0].cost.source == "proxy_actual"
        assert _calls(joined, 0) == ["g0a", "g0b"]
        assert _calls(joined, 1) == ["g1"]
        assert entries[0].provider_calls[0].usage.cache_read == 64
        assert entries[0].provider_calls[0].usage.uncached_input == 36
        assert entries[1].provider_calls[0].cost.usd == 0.05
        assert rolled.usd == pytest.approx(0.08)
        assert rolled.source == "proxy_actual"

    @pytest.mark.parametrize(
        "row",
        [{"cache_read": 64, "cache_write": 50}, {"input": None, "cache_read": 64}],
        ids=["cache-over-input", "no-input"],
    )
    def test_a_fresh_slice_that_cannot_be_measured_is_unmeasured_and_the_cache_is_kept(self, row: dict[str, Any]):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        joined, _, credited = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[{**_rec(1, 0.01), **row}]
        )
        assert credited == 1
        usage = turn_entries(joined)[0].provider_calls[0].usage
        assert usage.uncached_input is None
        assert usage.cache_read == 64

    def test_a_null_cache_write_takes_nothing_from_the_input_and_stays_unmeasured(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        joined, _, _ = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01, cache_read=64, cache_write=None)]
        )
        usage = turn_entries(joined)[0].provider_calls[0].usage
        assert usage.uncached_input == 36
        assert usage.cache_creation is None

    def test_a_credited_two_model_entry_keeps_its_usage_split_and_drops_its_costs(self):
        split = {
            "a": ModelSpend(usage=Usage(uncached_input=60, output=6), cost=Cost(usd=0.3, source="rate_card")),
            "b": ModelSpend(usage=Usage(uncached_input=40, output=4), cost=Cost(usd=0.2, source="rate_card")),
        }
        credited_entry = _entry(1, static_cost=0.5).model_copy(update={"by_model": split})
        kept_entry = _entry(2, static_cost=0.5).model_copy(update={"by_model": split})
        trajectory = _trajectory(credited_entry, kept_entry)
        joined, _, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01)])
        assert credited == 1
        credited_split, kept_split = (entry.by_model for entry in turn_entries(joined))
        assert credited_split == {model: ModelSpend(usage=spend.usage) for model, spend in split.items()}
        assert kept_split == split

    def test_the_root_cost_is_the_credited_turns_roll_up(self):
        """The root total is its turns' total; a stale static estimate would make the record disagree."""
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.5))
        joined, rolled, _ = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01)])
        extension = trajectory_extension(joined)
        assert extension is not None
        assert extension.cost == rolled

    def test_the_final_metrics_cost_is_the_rolled_proxy_cost(self):
        """ATIF readers read ``final_metrics``; a stale static estimate there disagrees with the extension."""
        metrics = FinalMetrics(total_prompt_tokens=200, total_cost_usd=1.2, total_steps=1)
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7)).model_copy(
            update={"final_metrics": metrics}
        )
        records = [_rec(1, 0.01), _rec(2, 0.02), _rec(9, 0.04)]
        joined, rolled, _ = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert rolled.complete is False
        assert joined.final_metrics == metrics.model_copy(update={"total_cost_usd": rolled.usd})
        assert rolled.usd == pytest.approx(0.03)

    def test_a_trajectory_with_no_final_metrics_gets_none(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        joined, _, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01)])
        assert credited == 1
        assert joined.final_metrics is None

    def test_the_input_is_never_touched(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        before = trajectory.model_dump()
        apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01)])
        assert trajectory.model_dump() == before

    def test_no_matching_records_is_noop_and_keeps_static(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        joined, rolled, credited = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01, run_id="OTHER")]
        )
        assert credited == 0
        assert _costs(joined) == [0.5]
        assert _calls(joined, 0) == []
        assert rolled == Cost(usd=0.5, source="rate_card")

    @pytest.mark.parametrize("mismatch", [{"run_id": "OTHER"}, {"key": "v/t/2"}, {"nonce": "n2"}])
    def test_a_run_key_or_nonce_mismatch_credits_nothing(self, mismatch: dict[str, str]):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        joined, _, credited = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01, **mismatch)]
        )
        assert credited == 0
        assert _costs(joined) == [0.5]

    def test_rows_of_another_execution_of_this_key_warn_once(self, caplog):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        records = [_rec(1, 0.01, nonce="crashed"), _rec(1, 0.02, nonce="crashed"), _rec(1, 0.03, nonce=None)]
        with caplog.at_level(logging.WARNING):
            joined, rolled, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert credited == 0
        assert _costs(joined) == [0.5]
        assert rolled == Cost(usd=0.5, source="rate_card")
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "2 other nonce(s)" in warnings[0].getMessage()

    def test_this_execution_beside_a_crashed_one_credits_silently(self, caplog):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        records = [_rec(1, 0.03, call_id="old", nonce="crashed"), _rec(1, 0.03, call_id="new")]
        with caplog.at_level(logging.WARNING):
            joined, _, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert credited == 1
        assert _costs(joined) == [0.03]
        assert _calls(joined, 0) == ["new"]
        assert not caplog.records

    def test_unmatched_turn_keeps_static_for_that_turn_only(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7))
        joined, rolled, credited = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01)]
        )
        assert credited == 1
        assert _costs(joined) == [0.01, 0.7]
        assert rolled.usd == pytest.approx(0.71)
        assert rolled.source == "rate_card"

    def test_a_crashed_attempt_and_its_retry_each_get_their_own_calls(self):
        trajectory = _trajectory(_entry(1, 1, static_cost=0.5), _entry(1, 2, static_cost=0.5))
        records = [_rec(1, 0.01, attempt=1, call_id="a"), _rec(1, 0.02, attempt=2, call_id="b")]
        joined, rolled, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert credited == 2
        assert _costs(joined) == [0.01, 0.02]
        assert _calls(joined, 0) == ["a"]
        assert _calls(joined, 1) == ["b"]
        assert rolled.usd == pytest.approx(0.03)

    def test_a_retry_with_no_rows_keeps_the_crashed_attempts_spend(self):
        trajectory = _trajectory(_entry(1, 1, static_cost=0.5), _entry(1, 2, static_cost=0.6))
        joined, _, credited = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01, attempt=1)]
        )
        assert credited == 1
        assert _costs(joined) == [0.01, 0.6]

    def test_credits_an_entry_that_had_no_cost(self):
        trajectory = _trajectory(_entry(1))
        joined, rolled, _ = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.04)])
        assert _costs(joined) == [0.04]
        assert rolled == Cost(usd=0.04, source="proxy_actual")

    def test_unpriced_call_keeps_static_and_attaches_nothing(self, caplog):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        with caplog.at_level(logging.WARNING):
            joined, _, credited = apply_actual_cost(
                trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, None)]
            )
        assert credited == 0
        assert _costs(joined) == [0.5]
        assert _calls(joined, 0) == []
        assert "not fully priced" in caplog.text

    def test_partial_coverage_keeps_static_for_that_turn(self):
        trajectory = _trajectory(_entry(1, static_cost=0.42))
        records = [_rec(1, 0.01, call_id="a"), _rec(1, None, call_id="b")]
        joined, _, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert credited == 0
        assert _costs(joined) == [0.42]
        assert _calls(joined, 0) == []

    def test_transactional_no_credit_when_a_record_is_malformed(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7))
        good = _rec(1, 0.03)
        bad = {**_rec(2, 0.0), "cost": {"not": "a number"}}
        with pytest.raises(ValueError, match="cost record cost must be a number"):
            apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[good, bad])

    @pytest.mark.parametrize("name", ["input", "cache_read", "cache_write", "output"])
    @pytest.mark.parametrize("bucket", [float("inf"), float("nan"), -1, 3.5, "10", True])
    def test_a_malformed_token_bucket_raises_before_any_credit(self, bucket: object, name: str):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7))
        records = [_rec(1, 0.03), {**_rec(2, 0.01), name: bucket}]
        with pytest.raises(ValueError, match="token bucket"):
            apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)

    def test_a_null_token_bucket_is_unmeasured(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        joined, _, credited = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[{**_rec(1, 0.03), "cache_read": None}]
        )
        assert credited == 1
        assert turn_entries(joined)[0].provider_calls[0].usage.cache_read is None

    def test_a_negative_cost_raises_before_any_credit(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7))
        records = [_rec(1, 0.03), _rec(2, -0.01)]
        with pytest.raises(ValidationError):
            apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert _costs(trajectory) == [0.5, 0.7]

    @pytest.mark.parametrize("cost", [True, "1.0"], ids=["bool", "string"])
    def test_a_cost_that_is_not_a_number_raises_before_any_credit(self, cost: object):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7))
        records = [_rec(1, 0.03), {**_rec(2, 0.01), "cost": cost}]
        with pytest.raises(ValueError, match="cost record cost must be a number"):
            apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert _costs(trajectory) == [0.5, 0.7]

    @pytest.mark.parametrize("slot", [{"turn": "1"}, {"attempt": None}, {"turn": True}])
    def test_a_non_integer_turn_or_attempt_raises_before_any_credit(self, slot: dict[str, Any]):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7))
        records = [_rec(1, 0.03), {**_rec(2, 0.01), **slot}]
        with pytest.raises(ValueError, match="turn/attempt must be integers"):
            apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)

    def test_rows_without_a_turn_credit_nothing_and_raise(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        rows = [{key: value for key, value in _rec(1, 0.03).items() if key != "turn"}]
        with pytest.raises(ValueError, match="turn/attempt must be integers"):
            apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=rows)

    def test_degenerate_no_usage_call_is_ignored(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        good = _rec(1, 0.03, call_id="real")
        degenerate = _rec(1, None, call_id="null", input=0, output=0)
        joined, _, credited = apply_actual_cost(
            trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[good, degenerate]
        )
        assert credited == 1
        assert _costs(joined) == [0.03]
        assert _calls(joined, 0) == ["real"]

    def test_orphaned_records_are_warned_and_make_the_rollup_incomplete(self, caplog):
        trajectory = _trajectory(_entry(1, static_cost=0.5))
        records = [_rec(1, 0.02, call_id="a"), _rec(5, 0.09, call_id="orphan")]
        with caplog.at_level(logging.WARNING):
            joined, rolled, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert credited == 1
        assert _costs(joined) == [0.02]
        assert rolled.usd == 0.02
        assert rolled.complete is False
        assert "matched no turn" in caplog.text
        assert "(5, 1)" in caplog.text

    def test_a_join_with_no_orphans_and_every_entry_credited_is_complete(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.5))
        records = [_rec(1, 0.02, call_id="a"), _rec(2, 0.03, call_id="b")]
        _, rolled, credited = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=records)
        assert credited == 2
        assert (rolled.source, rolled.complete) == ("proxy_actual", True)

    def test_a_foreign_atif_document_is_returned_as_is(self):
        foreign = trajectory_of([]).model_copy(update={"extra": None})
        joined, rolled, credited = apply_actual_cost(foreign, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.02)])
        assert joined is foreign
        assert credited == 0
        assert rolled == Cost()

    def test_the_rolled_cost_is_the_weakest_provenance(self):
        trajectory = _trajectory(_entry(1, static_cost=0.5), _entry(2, static_cost=0.7), _entry(3))
        joined, rolled, _ = apply_actual_cost(trajectory, run_id=RUN, key=KEY, nonce=NONCE, records=[_rec(1, 0.01)])
        assert _costs(joined) == [0.01, 0.7, None]
        assert rolled.usd == pytest.approx(0.71)
        assert rolled.source == "rate_card"
