"""What a run prints about itself: what it will run, and, once it finishes its index, the tally and
the totals, the error groups and their tips, one line for each suite verdict, the `task.log` of each
errored row, any page it could not write, and why it exits 1.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from pathlib import Path
from typing import NoReturn

import typer

from coder_eval.grading.suite import gate_verdict
from coder_eval.kernel.errors import error_tip, failure_text
from coder_eval.pipeline.options import GRADE_ONLY
from coder_eval.pipeline.resume import Decision
from coder_eval.pipeline.run import RunResult
from coder_eval.pipeline.run_layout import RUN_MD, TASK_LOG
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.harbor.trajectory import flatten_trajectory
from coder_eval.reports.publish import Published, publish
from coder_eval.reports.templating import gate_text, rate_text, thousands, usd
from coder_eval.resolve.render import reach_warnings, task_labelled
from coder_eval.schema.records.common import UNMEASURED_TEXT, ErrorCategory, Outcome
from coder_eval.schema.records.index import RunIndex, Tally
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.records.tally import token_totals
from coder_eval.schema.status import ERROR_BUCKETS


INTERRUPTED_MESSAGE = "Execution interrupted."


def start_line(decisions: Collection[Decision | None], *, max_parallel: int) -> str:
    """``Running N replicate(s), J at a time``, where N counts every entry a resume does not skip
    (``None``, an entry whose status could not be read, is still tried), with ``(K already done)``
    when it skips some; ``Nothing to run: …`` when it skips them all."""
    done = sum(1 for decision in decisions if decision == "skip")
    running = len(decisions) - done
    if done and not running:
        return f"Nothing to run: all {done} replicate(s) are done"
    already = f" ({done} already done)" if done else ""
    return f"Running {running} replicate(s), {max_parallel} at a time{already}"


def tally_line(index: RunIndex) -> str:
    """``rows N  succeeded N  failed N  error N  infra_error N  ungraded N  quarantined N``."""
    tally = index.tallies.run
    quarantined = sum(1 for row in index.rows if row.quarantine is not None)
    counts = f"rows {tally.rows}  succeeded {tally.succeeded}  failed {tally.failed}"
    errors = f"error {tally.error}  infra_error {tally.infra_error}"
    return f"{counts}  {errors}  ungraded {tally.ungraded}  quarantined {quarantined}"


ENDED_BEFORE_FIRST_TURN_LINE = (
    "{count} row(s) ended before the agent's first turn: the user simulator's opener carried its stop token "
    + "(check the persona and the task)"
)
"""Why an ungraded row that ended at the opener has no verdict: it has no error to group."""

REFUSED_LINE = "{files} task file(s) refused at plan; their {rows} row(s) are errors"
"""How many task files the plan refused, each one error row per variant; the error groups list each."""


def error_lines(index: RunIndex) -> list[str]:
    """One line per distinct (category, message) of the errored rows, in first-seen order, then one tip
    per category, then one line that counts the task files the plan refused and their rows, then one
    line for the rows that ended before the agent's first turn."""
    groups: dict[tuple[ErrorCategory | None, str | None], int] = {}
    for row in index.rows:
        if row.category in ERROR_BUCKETS:
            group = (row.error_category, row.error_message)
            groups[group] = groups.get(group, 0) + 1
    lines = [f"{count} row(s) {failure_text(category, message)}" for (category, message), count in groups.items()]
    categories = dict.fromkeys(category for category, _ in groups if category is not None)
    tips = [f"tip ({category.value}): {error_tip(category)}" for category in categories]
    refused = [row.task_path for row in index.rows if row.outcome is Outcome.REFUSED]
    counted = [REFUSED_LINE.format(files=len(set(refused)), rows=len(refused))] if refused else []
    ended = sum(1 for row in index.rows if row.outcome is Outcome.ENDED_BEFORE_FIRST_TURN)
    return lines + tips + counted + ([ENDED_BEFORE_FIRST_TURN_LINE.format(count=ended)] if ended else [])


def totals_line(index: RunIndex) -> str:
    """``pass rate <pct> (<succeeded>/<graded> graded)  cost <cost>  tokens <n>``, with ``unmeasured``
    for what nobody measured and ``≥$<usd> (incomplete)`` for a cost that is a floor."""
    run = index.tallies.run
    tokens = token_totals(index.rows)
    rate = f"pass rate {rate_text(run.pass_rate, UNMEASURED_TEXT)} ({run.succeeded}/{run.graded} graded)"
    counted = thousands(tokens.total) if tokens is not None else UNMEASURED_TEXT
    return f"{rate}  cost {_cost_text(run)}  tokens {counted}"


def _cost_text(run: Tally) -> str:
    if run.total_cost_usd is None:
        return UNMEASURED_TEXT
    return usd(run.total_cost_usd) if run.cost_complete else f"≥{usd(run.total_cost_usd)} (incomplete)"


def suite_lines(index: RunIndex) -> list[str]:
    """One line for each ``<variant>/<suite>`` that carries a verdict, in key order: its pass count and
    rate, then ``, gate PASSED`` or ``, gate FAILED`` when it is gated; or ``gate not evaluated
    (<reason>)`` alone."""
    lines: list[str] = []
    for key, tally in sorted(index.tallies.by_variant_suite.items()):
        if tally.suite is None:
            continue
        counts = f"{tally.succeeded}/{tally.graded} passed ({rate_text(tally.pass_rate, UNMEASURED_TEXT)})"
        match gate_verdict(tally):
            case None:
                lines.append(f"suite {key}: {counts}")
            case "not evaluated" as verdict:
                lines.append(f"suite {key}: gate {gate_text(verdict, tally.suite.not_evaluated_reason)}")
            case "passed" | "failed" as verdict:
                lines.append(f"suite {key}: {counts}, gate {gate_text(verdict, tally.suite.not_evaluated_reason)}")
    return lines


def unevaluated_suite_lines(index: RunIndex) -> list[str]:
    """``suite <key>: gate not evaluated (<reason>)`` for each suite whose verdict has a
    ``not_evaluated_reason`` (no row of a gated suite was measured, or its graded rows ran different
    criteria), in key order: the one suite line a grade-only run prints."""
    return [
        f"suite {key}: gate {gate_text('not evaluated', tally.suite.not_evaluated_reason)}"
        for key, tally in sorted(index.tallies.by_variant_suite.items())
        if tally.suite is not None and tally.suite.not_evaluated_reason is not None
    ]


def exit_line(code: int, reasons: Sequence[str]) -> str | None:
    """``exit 1: <reason>, …`` when the run exits 1; ``None`` for 0, and for 2, which
    ``INTERRUPTED_MESSAGE`` already explains."""
    return f"exit 1: {', '.join(reasons)}" if code == 1 else None


TASK_LOG_LINES = 5
"""The most ``task.log`` paths the end of a run lists; the rest are counted."""


def task_log_lines(index: RunIndex, store: RunStore) -> list[str]:
    """``task.log: <path>`` for each errored row whose ``task.log`` exists, in index order, at most
    `TASK_LOG_LINES`, then ``… and K more``."""
    paths = [
        path for row in index.rows if row.category in ERROR_BUCKETS and (path := store.task_log_path(row.key)).exists()
    ]
    more = len(paths) - TASK_LOG_LINES
    return [f"{TASK_LOG}: {path}" for path in paths[:TASK_LOG_LINES]] + ([f"… and {more} more"] if more > 0 else [])


def echo_failures(published: Published) -> None:
    """One stderr line per page `publish` could not write. The exit code does not change."""
    for failure in published.failures:
        typer.echo(failure, err=True)


def reach_lines(index: RunIndex, plan: Plan) -> list[str]:
    """The reference and template reach warnings of each task with a failed row: the likely cause of the
    failure."""
    failed = {(row.key.variant_id, row.key.task_id) for row in index.rows if row.category == "failed"}
    entries = [entry for entry in plan.tasks if (entry.key.variant_id, entry.key.task_id) in failed]
    return [f"warning: {line}" for line in task_labelled(entries, reach_warnings)]


def finish(
    outcome: RunResult, store: RunStore, *, plan: Plan, junit_xml: Path | None = None, harbor: bool = False
) -> NoReturn:
    """The end of a run, in the order a run's epilogue keeps: the tally, the totals, the error groups,
    the reference and template reach warnings of ``plan``'s tasks with a failed row, the suite lines (for
    `GRADE_ONLY`, whose exit reads no gate, only the `unevaluated_suite_lines` of the whole ``outcome.index``)
    and the ``task.log`` paths (all of ``outcome.reported``), the published pages (of the
    whole ``outcome.index``), the JUnit and harbor lines, the run directory (the last stdout line), then
    why it exits.

    Raises:
        typer.Exit: always, with the outcome's exit code.
    """
    reported = outcome.reported
    typer.echo(tally_line(reported))
    typer.echo(totals_line(reported), err=True)
    suites = suite_lines(reported) if outcome.phases != GRADE_ONLY else unevaluated_suite_lines(outcome.index)
    for line in [*error_lines(reported), *reach_lines(reported, plan), *suites, *task_log_lines(reported, store)]:
        typer.echo(line, err=True)
    published = publish(store, outcome.index, junit_xml=junit_xml)
    echo_failures(published)
    if published.run_md is not None:
        typer.echo(f"report: {store.run_dir / RUN_MD}")
    if junit_xml is not None and junit_xml in published.written:
        typer.echo(f"JUnit report written to {junit_xml}")
    if harbor:
        flat = flatten_trajectory(store, outcome.index)
        typer.echo(f"Trajectory written to {flat}" if isinstance(flat, Path) else flat, err=isinstance(flat, str))
    typer.echo(str(store.run_dir))
    if outcome.interrupted:
        typer.echo(INTERRUPTED_MESSAGE, err=True)
    code = outcome.exit_code()
    if code != 0 and (line := exit_line(code, outcome.exit_reasons())) is not None:
        typer.echo(line, err=True)
    raise typer.Exit(code)
