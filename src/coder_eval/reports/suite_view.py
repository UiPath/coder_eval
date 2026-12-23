"""The suite verdicts and the judge findings of a run, for `run.md` and `run.html`.

A suite's verdict is `SuiteVerdict` as `reindex` stored it: this module lays it out and adds
what a reader needs to act on it (criterion stats, failed samples), never a second verdict.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from coder_eval.grading.suite import gate_verdict
from coder_eval.reports.extract import ReplicateExtract
from coder_eval.reports.row_facts import criterion_mark, driver_summary
from coder_eval.reports.templating import MISSING, Line, Table, gate_text, preview, rate_text, score_text
from coder_eval.schema.records.common import Measured, ReplicateKey, Unmeasured, score_value
from coder_eval.schema.records.grade import CriterionResult, JudgeDetail
from coder_eval.schema.records.index import RowSummary, RunIndex, Tally
from coder_eval.schema.records.suite import CriterionAggregate
from coder_eval.schema.records.tally import variant_suite_key


FAILED_SAMPLE_LIMIT = 20
FAILURE_REASONS_PER_ROW = 3
FAILURE_REASON_MAX_LEN = 240


@dataclass(frozen=True)
class AggregateBlock:
    """One criterion's across-row aggregate."""

    criterion_type: str
    status: str
    error: str | None
    denominator: str | None
    metrics: Table | None
    thresholds: Table | None
    per_label: Table | None
    labels: tuple[str, ...]
    confusion: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class FailedSample:
    task_id: str
    status: str
    lines: tuple[str, ...]
    href: str | None


@dataclass(frozen=True)
class SuiteView:
    suite_id: str
    variant_id: str
    summary: tuple[Line, ...]
    criterion_stats: Table | None
    aggregates: tuple[AggregateBlock, ...]
    gate: str | None
    failed: tuple[FailedSample, ...]


@dataclass(frozen=True)
class JudgeFinding:
    """What one judge criterion cited on one replicate."""

    task: str
    criterion_type: str
    description: str
    score: str
    diagnostic: bool
    findings: tuple[str, ...]


def suite_views(index: RunIndex, extracts: Sequence[ReplicateExtract]) -> tuple[SuiteView, ...]:
    """One view per ``by_variant_suite`` tally, in the tallies' order."""
    by_key = {extract.key: extract for extract in extracts}
    views: list[SuiteView] = []
    for name, tally in index.tallies.by_variant_suite.items():
        rows = [row for row in index.rows if variant_suite_key(row) == name]
        if rows:
            views.append(_suite_view(rows, tally, by_key))
    return tuple(views)


def judge_findings(extracts: Sequence[ReplicateExtract]) -> tuple[JudgeFinding, ...]:
    """Each judge result with findings on each replicate's last grade: criteria, then diagnostics."""
    return tuple(finding for extract in extracts for finding in _findings(extract))


def _suite_view(rows: Sequence[RowSummary], tally: Tally, by_key: Mapping[ReplicateKey, ReplicateExtract]) -> SuiteView:
    first = rows[0]
    verdict = tally.suite
    counts = f"{tally.rows} total — {tally.succeeded} passed, {tally.failed} failed, {tally.error} errored"
    if tally.infra_error:
        counts += f", {tally.infra_error} infra"
    if tally.ungraded:
        counts += f", {tally.ungraded} not graded"
    match tally.pass_rate:
        case Measured():
            rate = f"{rate_text(tally.pass_rate)} ({tally.succeeded}/{tally.graded})"
        case Unmeasured():
            rate = "n/a (no rows were graded)"
    summary: list[Line] = [("Rows", counts), ("Pass rate", rate)]
    if verdict is not None and (average := score_value(verdict.average_weighted_score)) is not None:
        summary.append(("Average weighted score", f"{average:.3f}"))
    labels = [d for row in rows if row.key in by_key and (d := by_key[row.key].driver) is not None]
    if (driver := driver_summary(labels)) is not None:
        summary.append(("Driver", driver))
    extracts = [by_key[row.key] for row in rows if row.key in by_key]
    aggregates = tuple(_aggregate(aggregate) for aggregate in verdict.criterion_aggregates) if verdict else ()
    return SuiteView(
        suite_id=first.suite_id or MISSING,
        variant_id=first.key.variant_id,
        summary=tuple(summary),
        criterion_stats=_criterion_stats(extracts),
        aggregates=aggregates,
        gate=gate_text(found, verdict.not_evaluated_reason if verdict else None)
        if (found := gate_verdict(tally)) is not None
        else None,
        failed=tuple(_failed_samples(rows, by_key)),
    )


def _criterion_stats(extracts: Sequence[ReplicateExtract]) -> Table | None:
    grouped: dict[tuple[str, str], list[CriterionResult]] = {}
    for extract in extracts:
        for result in extract.grade.criteria if extract.grade else ():
            grouped.setdefault((result.type, result.description), []).append(result)
    if not grouped:
        return None
    body: list[tuple[str, ...]] = []
    for (criterion_type, description), results in sorted(grouped.items()):
        scores = [value for result in results if (value := score_value(result.score)) is not None]
        average = f"{sum(scores) / len(scores):.3f}" if scores else MISSING
        errors = sum(1 for result in results if result.error is not None)
        body.append((criterion_type, description, str(len(results)), average, str(errors)))
    return Table(header=("Criterion", "Description", "Rows", "Avg score", "Errors"), rows=tuple(body))


def _failed_samples(
    rows: Sequence[RowSummary], by_key: Mapping[ReplicateKey, ReplicateExtract]
) -> Iterator[FailedSample]:
    failed = [row for row in rows if row.category in ("failed", "error", "infra_error")]
    for row in failed[:FAILED_SAMPLE_LIMIT]:
        extract = by_key.get(row.key)
        lines: list[str] = []
        if (score := score_value(row.weighted_score)) is not None:
            lines.append(f"score: {score:.3f}")
        if row.error_message:
            lines.append(f"error: {row.error_message[:FAILURE_REASON_MAX_LEN]}")
        if extract is not None and extract.grade is not None:
            lines.extend(_reasons(extract.grade.criteria))
        yield FailedSample(row.task_id, row.status.value, tuple(lines), extract.href if extract else None)


def _reasons(results: Sequence[CriterionResult]) -> list[str]:
    """Why a row failed: its gating criteria that did not pass. Informational and not-evaluated ones
    never say."""
    reasons: list[str] = []
    for result in results:
        if criterion_mark(result) != "FAIL":
            continue
        reason = result.error or result.details or f"{result.type}: score={score_text(result.score)}"
        reasons.append(reason[:FAILURE_REASON_MAX_LEN])
        if len(reasons) >= FAILURE_REASONS_PER_ROW:
            break
    return reasons


def _aggregate(aggregate: CriterionAggregate) -> AggregateBlock:
    included = aggregate.rows_total - aggregate.rows_excluded
    reasons = "ungraded, an infrastructure error, or a misaligned grade"
    denominator = (
        f"{included}/{aggregate.rows_total} rows ({aggregate.rows_excluded} excluded — {reasons})"
        if aggregate.rows_excluded
        else None
    )
    metrics = tuple((key, f"{aggregate.metrics[key]:.3f}") for key in sorted(aggregate.metrics))
    checks = tuple(
        (
            check.metric,
            f"{check.min_value:.3f}",
            f"{check.actual_value:.3f}" if check.actual_value is not None else MISSING,
            "✓" if check.passed else "✗",
        )
        for check in aggregate.threshold_checks
    )
    per_label = tuple(
        (s.label, f"{s.precision:.3f}", f"{s.recall:.3f}", f"{s.f1:.3f}", str(s.support)) for s in aggregate.per_label
    )
    labels = tuple(sorted({name for entry in aggregate.confusion for name in (entry.expected, entry.observed)}))
    cells = {(entry.expected, entry.observed): entry.count for entry in aggregate.confusion}
    return AggregateBlock(
        criterion_type=aggregate.criterion_type,
        status="PASSED" if aggregate.passed else "FAILED",
        error=aggregate.error,
        denominator=denominator,
        metrics=Table(("metric", "value"), metrics) if metrics else None,
        thresholds=Table(("metric", "minimum", "actual", "passed"), checks) if checks else None,
        per_label=Table(("label", "precision", "recall", "f1", "support"), per_label) if per_label else None,
        labels=labels,
        confusion=tuple((expected, *(str(cells.get((expected, o), 0)) for o in labels)) for expected in labels),
    )


def _findings(extract: ReplicateExtract) -> Iterator[JudgeFinding]:
    if extract.grade is None:
        return
    task = f"{extract.key.task_id} [{extract.key.replicate:02d}]"
    for diagnostic, results in ((False, extract.grade.criteria), (True, extract.grade.diagnostics)):
        for result in results:
            if isinstance(result.detail, JudgeDetail) and result.detail.findings:
                yield JudgeFinding(
                    task=task,
                    criterion_type=result.type,
                    description=preview(result.description, FAILURE_REASON_MAX_LEN),
                    score=score_text(result.score),
                    diagnostic=diagnostic,
                    findings=tuple(result.detail.findings),
                )
