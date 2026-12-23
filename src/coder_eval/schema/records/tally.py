"""Rolling rows up into tallies: the rate and cost rules, in one place.

Every reporting surface reads :func:`rollup`'s output rather than re-deriving a rate, because
two surfaces that each derive one end up publishing different numbers for the same run.

The rules: ungraded rows and infrastructure errors (``infra_error``) leave both
sides of a rate; a rate is unmeasured when no row produced a verdict; a cost that nothing priced
is ``None``, not zero.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import comb

from coder_eval.schema.records.common import Measured, Score, Unmeasured, sum_costs, sum_int_measured
from coder_eval.schema.records.index import PassAtK, RowSummary, Tallies, Tally
from coder_eval.schema.status import UNMEASURED_BUCKETS, FinalStatus, ReportBucket


def nothing_was_measured(*, ungraded: int, measured: int) -> bool:
    """True when a set has ungraded rows and no row produced a verdict.

    Evidence is a recorded grade on a row outside the ``ungraded`` and ``infra_error`` buckets, not
    the bucket alone: a ``TIMEOUT`` row lands in the failed bucket under ``execute`` too, where it
    has no grade, so counting buckets would read a run nobody measured as measured. A graded
    ``TIMEOUT`` row is evidence of a FAIL. An ``infra_error`` row is no evidence either way: it
    leaves the rate like an ungraded one, and an all-infra set has no graded row, so its rate is
    unmeasured through the denominator.
    """
    return ungraded > 0 and measured == 0


def unmeasured_set(tally: Tally) -> bool:
    """`nothing_was_measured` over a tally's own counts: its rate is unmeasured.

    So are the suite mean, the run.md mean, and a variant's experiment Score and replicate statistics.
    When any variant is one, the stored Welch p-value and the paired comparison are absent too.
    A suite gate that did not pass over such a tally is ``not evaluated`` (`gate_verdict`).
    """
    return nothing_was_measured(ungraded=tally.ungraded, measured=tally.measured)


def rollup(rows: Sequence[RowSummary]) -> Tally:
    """Counts, rates and cost floors over ``rows``. An empty set has every count 0 and no rate."""
    ungraded = _count(rows, "ungraded")
    infra_error = _count(rows, "infra_error")
    measured = sum(1 for row in rows if row.has_grade and row.category not in UNMEASURED_BUCKETS)
    graded = sum(1 for row in rows if row.category not in UNMEASURED_BUCKETS)
    blind = nothing_was_measured(ungraded=ungraded, measured=measured)
    succeeded = _count(rows, "succeeded")
    error = _count(rows, "error")
    cost_incomplete = sum(1 for row in rows if not row.cost_complete)

    return Tally(
        rows=len(rows),
        succeeded=succeeded,
        failed=_count(rows, "failed"),
        error=error,
        infra_error=infra_error,
        ungraded=ungraded,
        measured=measured,
        token_budget_exceeded=sum(1 for row in rows if row.status is FinalStatus.TOKEN_BUDGET_EXCEEDED),
        cost_budget_exceeded=sum(1 for row in rows if row.status is FinalStatus.COST_BUDGET_EXCEEDED),
        graded=graded,
        pass_rate=_rate(succeeded, graded, blind=blind),
        error_share=_rate(error, graded, blind=blind),
        pass_at=[] if blind else pass_at(rows),
        cost_incomplete=cost_incomplete,
        cost_complete=cost_incomplete == 0,
        agent_cost_usd=sum_costs(*(row.agent_cost_usd for row in rows)),
        eval_overhead_cost_usd=sum_costs(
            *(cost for row in rows for cost in (row.judge_cost_usd, row.simulator_cost_usd))
        ),
        total_cost_usd=sum_costs(*(row.total_cost_usd for row in rows)),
    )


@dataclass(frozen=True)
class TokenTotals:
    """The token counts of the rows whose total was measured; a bucket nobody measured is ``None``."""

    input: int | None
    output: int | None
    cache_creation: int | None
    cache_read: int | None
    total: int
    rows: int


def token_totals(rows: Sequence[RowSummary]) -> TokenTotals | None:
    """The sums over the rows whose ``total_tokens`` is measured; ``None`` when no row's is.

    A row's total is ``None`` only when every bucket is, so these sums equal the sums over all rows.
    """
    counted = [row for row in rows if row.total_tokens is not None]
    if not counted:
        return None
    return TokenTotals(
        input=sum_int_measured(row.input_tokens for row in counted),
        output=sum_int_measured(row.output_tokens for row in counted),
        cache_creation=sum_int_measured(row.cache_creation_input_tokens for row in counted),
        cache_read=sum_int_measured(row.cache_read_input_tokens for row in counted),
        total=sum(row.total_tokens for row in counted if row.total_tokens is not None),
        rows=len(counted),
    )


def pass_at(rows: Sequence[RowSummary]) -> list[PassAtK]:
    """Unbiased pass@k and pass^k for k = 1 up to the most graded replicates of one problem.

    A problem is one ``(variant_id, task_id, row_id)``. A row counts when it is graded, the rule
    of ``pass_rate``. Each k is the mean over the problems with at least k graded replicates.
    """
    problems: dict[tuple[str | None, str, str | None], tuple[int, int]] = {}
    for row in rows:
        if row.category in UNMEASURED_BUCKETS:
            continue
        key = (row.variant_id, row.task_id, row.row_id)
        tries, successes = problems.get(key, (0, 0))
        problems[key] = (tries + 1, successes + (row.category == "succeeded"))
    entries: list[PassAtK] = []
    for k in range(1, max((n for n, _ in problems.values()), default=0) + 1):
        eligible = [(n, c) for n, c in problems.values() if n >= k]
        entries.append(
            PassAtK(
                k=k,
                problems=len(eligible),
                pass_at_k=sum(1 - comb(n - c, k) / comb(n, k) for n, c in eligible) / len(eligible),
                pass_hat_k=sum(comb(c, k) / comb(n, k) for n, c in eligible) / len(eligible),
            )
        )
    return entries


def tallies(rows: Sequence[RowSummary]) -> Tallies:
    """The run tally plus the same rollup grouped by variant, by suite, by task and by variant-and-suite."""
    return Tallies(
        run=rollup(rows),
        by_variant=_grouped(rows, lambda row: row.variant_id),
        by_suite=_grouped(rows, lambda row: row.suite_id),
        by_task=_grouped(rows, lambda row: row.task_id),
        by_variant_suite=_grouped(rows, variant_suite_key),
    )


def variant_suite_key(row: RowSummary) -> str | None:
    """``<variant id>/<suite id>`` for a row of a suite, else ``None``."""
    return f"{row.variant_id}/{row.suite_id}" if row.suite_id is not None else None


def _count(rows: Sequence[RowSummary], bucket: ReportBucket) -> int:
    return sum(1 for row in rows if row.category == bucket)


def _rate(numerator: int, denominator: int, *, blind: bool) -> Score:
    """``numerator / denominator``, or unmeasured when nothing produced a verdict."""
    if blind or denominator == 0:
        return Unmeasured()
    return Measured(value=numerator / denominator)


def _grouped(rows: Sequence[RowSummary], key: Callable[[RowSummary], str | None]) -> dict[str, Tally]:
    buckets: dict[str, list[RowSummary]] = {}
    for row in rows:
        name = key(row)
        if name is not None:
            buckets.setdefault(name, []).append(row)
    return {name: rollup(group) for name, group in sorted(buckets.items())}
