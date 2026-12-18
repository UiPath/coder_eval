"""``rollup`` and ``tallies``: the rate rules, the cost floors, and what an empty set produces."""

from __future__ import annotations

import random

import pytest
from pydantic import ValidationError

from coder_eval.schema.records.common import FailureBoundary, Measured, Unmeasured, score_value, sum_int_measured
from coder_eval.schema.records.index import RowSummary, Tally
from coder_eval.schema.records.tally import TokenTotals, nothing_was_measured, rollup, tallies, token_totals
from coder_eval.schema.status import FinalStatus, report_bucket
from tests import factories


def _row(status: FinalStatus, **overrides: object) -> RowSummary:
    measured = status not in {FinalStatus.NOT_GRADED}
    defaults: dict[str, object] = {
        "key": factories.KEY,
        "category": report_bucket(status, boundary=overrides.get("error_boundary")),  # type: ignore[arg-type]
        "task_id": "smoke",
        "variant_id": "default",
        "status": status,
        "weighted_score": Measured(value=1.0 if status is FinalStatus.SUCCESS else 0.0) if measured else Unmeasured(),
        "has_grade": measured,
    }
    return RowSummary(**(defaults | overrides))


def test_an_empty_set_has_no_rate_and_no_cost() -> None:
    tally = rollup([])
    assert (tally.rows, tally.graded, tally.measured) == (0, 0, 0)
    assert isinstance(tally.pass_rate, Unmeasured)
    assert isinstance(tally.error_share, Unmeasured)
    assert (tally.agent_cost_usd, tally.total_cost_usd, tally.eval_overhead_cost_usd) == (None, None, None)
    assert tally.cost_complete is True


def test_the_buckets_and_the_rates() -> None:
    rows = [_row(FinalStatus.SUCCESS), _row(FinalStatus.FAILURE), _row(FinalStatus.ERROR), _row(FinalStatus.NOT_GRADED)]
    tally = rollup(rows)
    assert (tally.rows, tally.succeeded, tally.failed, tally.error, tally.ungraded) == (4, 1, 1, 1, 1)
    assert tally.graded == 3
    assert score_value(tally.pass_rate) == 1 / 3
    assert score_value(tally.error_share) == 1 / 3


def test_an_ungraded_only_set_has_no_rate() -> None:
    tally = rollup([_row(FinalStatus.NOT_GRADED), _row(FinalStatus.NOT_GRADED)])
    assert isinstance(tally.pass_rate, Unmeasured)
    assert isinstance(tally.error_share, Unmeasured)


def test_an_execute_night_with_one_crash_still_has_no_rate() -> None:
    rows = [_row(FinalStatus.NOT_GRADED), _row(FinalStatus.ERROR, weighted_score=Unmeasured(), has_grade=False)]
    tally = rollup(rows)
    assert tally.measured == 0
    assert isinstance(tally.pass_rate, Unmeasured)


def test_graded_timeouts_with_one_ungraded_row_rate_zero() -> None:
    rows = [_row(FinalStatus.TIMEOUT, weighted_score=Unmeasured())] * 5 + [_row(FinalStatus.NOT_GRADED)]
    tally = rollup(rows)
    assert tally.measured == 5
    assert tally.pass_rate == Measured(value=0.0)
    assert isinstance(tally.error_share, Measured)
    assert tally.pass_at != []


def test_a_graded_row_in_an_unmeasured_bucket_is_not_measured() -> None:
    infra = _row(FinalStatus.ERROR, weighted_score=Unmeasured(), error_boundary=FailureBoundary.SANDBOX)
    rows = [_row(FinalStatus.NOT_GRADED, has_grade=True), infra]
    assert rollup(rows).measured == 0


def test_a_graded_success_with_no_measured_gate_is_measured() -> None:
    rows = [_row(FinalStatus.SUCCESS, weighted_score=Unmeasured()), _row(FinalStatus.NOT_GRADED)]
    tally = rollup(rows)
    assert tally.measured == 1
    assert tally.pass_rate == Measured(value=1.0)


def test_nothing_was_measured_needs_both_an_ungraded_row_and_no_verdict() -> None:
    assert nothing_was_measured(ungraded=1, measured=0) is True
    assert nothing_was_measured(ungraded=0, measured=0) is False
    assert nothing_was_measured(ungraded=1, measured=1) is False


def test_the_budget_sub_counters_are_not_buckets() -> None:
    rows = [_row(FinalStatus.TOKEN_BUDGET_EXCEEDED), _row(FinalStatus.COST_BUDGET_EXCEEDED)]
    tally = rollup(rows)
    assert (tally.token_budget_exceeded, tally.cost_budget_exceeded) == (1, 1)
    assert tally.failed == 2


def test_costs_add_up_and_never_invent_a_zero() -> None:
    rows = [
        _row(FinalStatus.SUCCESS, agent_cost_usd=1.0, judge_cost_usd=0.5, total_cost_usd=1.5),
        _row(FinalStatus.FAILURE, agent_cost_usd=None, simulator_cost_usd=0.25, total_cost_usd=0.25),
    ]
    tally = rollup(rows)
    assert tally.agent_cost_usd == 1.0
    assert tally.eval_overhead_cost_usd == 0.75
    assert tally.total_cost_usd == 1.75


def test_an_incomplete_row_makes_the_whole_tally_a_floor() -> None:
    tally = rollup([_row(FinalStatus.SUCCESS), _row(FinalStatus.FAILURE, cost_complete=False)])
    assert tally.cost_incomplete == 1
    assert tally.cost_complete is False


def test_tallies_group_by_variant_suite_and_task() -> None:
    rows = [
        _row(FinalStatus.SUCCESS, variant_id="a", suite_id="s", task_id="t1"),
        _row(FinalStatus.FAILURE, variant_id="b", task_id="t2"),
    ]
    grouped = tallies(rows)
    assert grouped.run.rows == 2
    assert sorted(grouped.by_variant) == ["a", "b"]
    assert sorted(grouped.by_suite) == ["s"]
    assert sorted(grouped.by_task) == ["t1", "t2"]
    assert grouped.by_variant["a"].succeeded == 1


def test_an_infra_error_leaves_both_sides_of_both_rates() -> None:
    infra = _row(FinalStatus.ERROR, weighted_score=Unmeasured(), error_boundary=FailureBoundary.SANDBOX)
    tally = rollup([_row(FinalStatus.SUCCESS), _row(FinalStatus.FAILURE), infra])
    assert (tally.rows, tally.error, tally.infra_error, tally.graded) == (3, 0, 1, 2)
    assert score_value(tally.pass_rate) == 0.5
    assert score_value(tally.error_share) == 0.0


def test_an_error_the_agent_or_the_task_owns_stays_in_the_rates() -> None:
    rows = [_row(FinalStatus.SUCCESS), _row(FinalStatus.ERROR, error_boundary=FailureBoundary.HARNESS)]
    tally = rollup(rows)
    assert (tally.error, tally.infra_error, tally.graded) == (1, 0, 2)


def test_an_all_infra_set_has_no_rate() -> None:
    rows = [_row(FinalStatus.BUILD_FAILED, weighted_score=Unmeasured(), error_boundary=FailureBoundary.PROVIDER)] * 2
    tally = rollup(rows)
    assert (tally.infra_error, tally.graded) == (2, 0)
    assert isinstance(tally.pass_rate, Unmeasured)
    assert isinstance(tally.error_share, Unmeasured)


def test_a_tally_whose_buckets_miss_the_infra_errors_is_refused() -> None:
    with pytest.raises(ValidationError, match="do not account for every row"):
        Tally(rows=2, succeeded=1, graded=1)
    with pytest.raises(ValidationError, match="graded must be rows minus ungraded minus infra_error"):
        Tally(rows=2, succeeded=1, infra_error=1, graded=2)


def test_a_tally_whose_buckets_do_not_account_for_every_row_is_refused() -> None:
    with pytest.raises(ValidationError, match="do not account for every row"):
        Tally(rows=3, succeeded=1, failed=1, graded=3)


def test_a_tally_whose_graded_contradicts_its_ungraded_count_is_refused() -> None:
    with pytest.raises(ValidationError, match="graded must be rows minus ungraded"):
        Tally(rows=2, succeeded=1, ungraded=1, graded=2)


def test_rollup_always_produces_a_consistent_tally() -> None:
    rows = [
        _row(status) for status in (FinalStatus.SUCCESS, FinalStatus.FAILURE, FinalStatus.ERROR, FinalStatus.NOT_GRADED)
    ]
    tally = rollup(rows)
    assert tally.succeeded + tally.failed + tally.error + tally.infra_error + tally.ungraded == tally.rows
    assert tally.graded == tally.rows - tally.ungraded - tally.infra_error


def test_the_suite_and_experiment_parts_default_to_none() -> None:
    """`Tally.suite` and `Tallies.experiment` are optional parts, so every earlier `run.json` parses."""
    assert rollup([_row(FinalStatus.SUCCESS)]).suite is None
    assert tallies([_row(FinalStatus.SUCCESS)]).experiment is None
    assert Tally.model_validate({}).suite is None


def test_ungraded_rows_leave_both_sides_of_the_pass_rate_over_two_hundred_seeded_draws() -> None:
    """The property, over any row set: `pass_rate` reads only the graded rows, on both sides."""
    rng = random.Random(20260922)  # noqa: S311 — a seeded fixture, not a secret
    statuses = [
        FinalStatus.SUCCESS,
        FinalStatus.FAILURE,
        FinalStatus.ERROR,
        FinalStatus.TIMEOUT,
        FinalStatus.NOT_GRADED,
    ]
    for _ in range(200):
        rows = [_row(rng.choice(statuses)) for _ in range(rng.randint(0, 12))]
        tally = rollup(rows)
        graded = [row for row in rows if row.category != "ungraded"]
        succeeded = sum(1 for row in graded if row.category == "succeeded")
        assert tally.graded == len(graded)
        assert tally.ungraded == len(rows) - len(graded)
        if not graded or (tally.ungraded and tally.measured == 0):
            assert isinstance(tally.pass_rate, Unmeasured)
        else:
            assert score_value(tally.pass_rate) == pytest.approx(succeeded / len(graded))


def _replicates(outcomes: str, **overrides: object) -> list[RowSummary]:
    """One row per character: ``s`` a success, ``f`` a failure."""
    return [_row(FinalStatus.SUCCESS if outcome == "s" else FinalStatus.FAILURE, **overrides) for outcome in outcomes]


def _pass_at(tally: Tally) -> list[tuple[int, int, float, float]]:
    return [(e.k, e.problems, round(e.pass_at_k, 6), round(e.pass_hat_k, 6)) for e in tally.pass_at]


def test_pass_at_k_is_the_unbiased_estimator_averaged_over_problems() -> None:
    rows = _replicates("sff", task_id="one") + _replicates("ss", task_id="two")
    assert _pass_at(rollup(rows)) == [
        (1, 2, round((1 / 3 + 1) / 2, 6), round((1 / 3 + 1) / 2, 6)),
        (2, 2, round((2 / 3 + 1) / 2, 6), 0.5),
        (3, 1, 1.0, 0.0),
    ]


def test_pass_at_k_leaves_out_ungraded_and_infra_rows() -> None:
    infra = _row(FinalStatus.ERROR, weighted_score=Unmeasured(), error_boundary=FailureBoundary.SANDBOX)
    rows = [*_replicates("sf"), infra, _row(FinalStatus.NOT_GRADED)]
    assert _pass_at(rollup(rows)) == [(1, 1, 0.5, 0.5), (2, 1, 1.0, 0.0)]


def test_variants_and_dataset_rows_are_separate_problems() -> None:
    rows = [
        *_replicates("ss", variant_id="a"),
        *_replicates("ff", variant_id="b"),
        *_replicates("sf", variant_id="a", row_id="r2"),
    ]
    assert _pass_at(rollup(rows)) == [(1, 3, 0.5, 0.5), (2, 3, round(2 / 3, 6), round(1 / 3, 6))]


def test_one_replicate_gives_pass_at_1_only() -> None:
    tally = rollup([_row(FinalStatus.SUCCESS, task_id="one"), _row(FinalStatus.FAILURE, task_id="two")])
    assert _pass_at(tally) == [(1, 2, 0.5, 0.5)]


def test_a_set_with_no_rate_has_no_pass_at_k() -> None:
    assert rollup([]).pass_at == []
    execute_night = [
        _row(FinalStatus.NOT_GRADED),
        _row(FinalStatus.ERROR, weighted_score=Unmeasured(), has_grade=False),
    ]
    assert rollup(execute_night).pass_at == []


def _tokens(input_tokens: int | None, output_tokens: int | None, cache_read: int | None = None) -> RowSummary:
    """A row whose total is the measured buckets' sum, ``None`` when none is, as `row_summary` builds it."""
    buckets = [count for count in (input_tokens, output_tokens, cache_read) if count is not None]
    return _row(
        FinalStatus.SUCCESS,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read,
        total_tokens=sum(buckets) if buckets else None,
    )


class TestTokenTotals:
    def test_all_measured(self) -> None:
        totals = token_totals([_tokens(10, 5, 100), _tokens(20, 7, 50)])
        assert totals == TokenTotals(input=30, output=12, cache_creation=None, cache_read=150, total=192, rows=2)

    def test_nothing_measured_is_none(self) -> None:
        assert token_totals([_tokens(None, None), _tokens(None, None)]) is None
        assert token_totals([]) is None

    def test_a_row_with_no_measured_bucket_is_left_out(self) -> None:
        totals = token_totals([_tokens(10, 5), _tokens(None, None), _tokens(None, 7)])
        assert totals == TokenTotals(input=10, output=12, cache_creation=None, cache_read=None, total=22, rows=2)

    @pytest.mark.parametrize(
        "rows",
        [[_tokens(10, 5, 1), _tokens(2, 3)], [_tokens(None, None), _tokens(1, None)], [_tokens(None, None)]],
        ids=["all-measured", "mixed", "none"],
    )
    def test_the_total_equals_each_old_readers_sum(self, rows: list[RowSummary]) -> None:
        """`run_view` summed the measured rows, `cli/summary` every row with `sum_int_measured`, and
        `experiment_view` the measured totals or `None`: one rule, because a row's total is `None`
        only when every bucket is."""
        totals = token_totals(rows)
        measured = [row.total_tokens for row in rows if row.total_tokens is not None]
        summary_sum = sum_int_measured(row.total_tokens for row in rows)
        experiment_sum = sum(measured) if measured else None
        assert (totals.total if totals is not None else None) == summary_sum == experiment_sum
