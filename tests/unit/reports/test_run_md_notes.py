"""The `run.md` paths that the other suites do not reach: the early-stop notes, the cost floor lines,
the Skill callout, the ungraded and error lines, a missing date, and the main-thread calls."""

from __future__ import annotations

from dataclasses import replace

import pytest

from coder_eval.reports.extract import replicate_extract
from coder_eval.reports.row_facts import early_stop_gate_note
from coder_eval.schema.records import views
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.execution import DialogStopReason, EarlyStopReason
from coder_eval.schema.records.index import Tally
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.contract.schema.test_views import _with_thread
from tests.unit.reports.conftest import extract, render, row


GENERIC = "gated on armed criteria only; other criteria are advisory"


@pytest.mark.parametrize("reason", ["criterion_passed", "criterion_failed"])
def test_a_criterion_stop_gets_the_generic_gate_note(reason: EarlyStopReason) -> None:
    md = render([row("a", stopped_early=True, early_stop_reason=reason)])
    assert f"> **NOTE:** [a] stopped early ({reason}); {GENERIC}" in md


def test_a_decision_budget_stop_says_the_criterion_timed_out() -> None:
    md = render([row("a", stopped_early=True, early_stop_reason="decision_budget_exceeded")])
    assert "stopped early (decision_budget_exceeded); decision-step budget exceeded" in md
    assert early_stop_gate_note("decision_budget_exceeded").endswith(GENERIC)


def test_a_stop_with_no_recorded_reason_says_unknown() -> None:
    md = render([row("a", stopped_early=True)])
    assert f"> **NOTE:** [a] stopped early (unknown); {GENERIC}" in md


def test_a_run_that_did_not_stop_early_has_no_note() -> None:
    assert "stopped early" not in render([row("a", early_stop_reason="criterion_passed")])


@pytest.mark.parametrize(("stop", "noted"), [("budget", True), ("max_turns", False), (None, False)])
def test_only_a_dialog_that_its_token_budget_ended_has_a_note(stop: DialogStopReason | None, noted: bool) -> None:
    one = row("a")
    md = render([one], extracts=[replace(extract(one.key), dialog_stop=stop)])
    note = "> **WARNING:** [a] the dialog ended on its token budget (simulation.max_total_tokens)"
    assert (note in md) is noted


def test_the_budget_note_names_its_own_row() -> None:
    rows = [row("a"), row("b")]
    md = render(rows, extracts=[replace(extract(rows[1].key), dialog_stop="budget")])
    assert "[b] the dialog ended on its token budget" in md
    assert "[a] the dialog ended" not in md


def _tokens(**tally: object) -> str:
    run = Tally(rows=1, succeeded=1, graded=1, measured=1, **tally)  # type: ignore[arg-type]
    return render([row("a", total_tokens=10, input_tokens=4, output_tokens=6)], run=run)


def test_a_cost_with_missing_spend_is_a_floor() -> None:
    md = _tokens(total_cost_usd=0.5, cost_incomplete=1, cost_complete=False)
    assert "**Total Cost**: $0.5000 (floor — 1 task(s) have spend missing from this total)" in md


def test_a_cost_that_nobody_priced_is_unavailable_not_zero() -> None:
    md = _tokens(cost_incomplete=2, cost_complete=False)
    assert "**Total Cost**: unavailable — 2 task(s) have spend missing from this total" in md
    assert "$0.0000" not in md


def test_eval_overhead_splits_the_agent_cost_out() -> None:
    md = _tokens(agent_cost_usd=0.25, eval_overhead_cost_usd=0.05, total_cost_usd=0.3)
    assert "**Agent Cost**: $0.2500\n**Eval Overhead (checks + simulator)**: $0.0500\n**Total Cost**: $0.3000" in md


def _calls(*tools: str) -> list[views.ToolCallView]:
    steps = [factories.user_step(1, 1)]
    steps += [factories.tool_step(i + 2, 1, tool=t, call_id=f"t{i}") for i, t in enumerate(tools)]
    return views.tool_calls(factories.trajectory(steps))


def test_the_skill_tool_is_called_out() -> None:
    md = render([row()], extracts=[extract(calls=_calls("Skill", "Bash", "Skill"))])
    assert "**Skill Tool Invoked**: 2 time(s)" in md


def test_no_skill_call_no_callout() -> None:
    assert "Skill Tool Invoked" not in render([row()], extracts=[extract(calls=_calls("Bash"))])


def test_the_not_graded_line_and_the_error_share() -> None:
    md = render(
        [
            row("a", weighted_score=1.0),
            row("b", FinalStatus.ERROR),
            row("c", FinalStatus.NOT_GRADED),
        ]
    )
    assert "- **Not Graded**: 1" in md
    assert "- **Pass Rate**: 50.0% (1/2)" in md
    assert "- **Error Share**: 50.0% of tasks never produced a gradeable attempt and count as misses" in md


def test_an_infra_error_is_counted_and_left_out_of_the_rate() -> None:
    md = render(
        [
            row("a", weighted_score=1.0),
            row("b", FinalStatus.FAILURE, weighted_score=0.0),
            row("c", FinalStatus.BUILD_FAILED, error_boundary=FailureBoundary.SANDBOX),
        ]
    )
    assert "- **Errors**: 0" in md
    assert "- **Infra Errors**: 1" in md
    assert "- **Pass Rate**: 50.0% (1/2)" in md
    assert "- **Infra Note**: 1 task(s) failed on infrastructure and are left out of the rate" in md


def test_an_all_infra_run_has_no_rate() -> None:
    md = render([row("a", FinalStatus.ERROR, error_boundary=FailureBoundary.PROVIDER)])
    assert "- **Pass Rate**: n/a (0/0)" in md
    assert "0.0%" not in md
    assert "- **Infra Note**: 1 task(s) failed on infrastructure" in md


def test_a_run_without_a_compile_time_shows_a_dash_for_its_date() -> None:
    assert "**Date**: —" in render([], created_at=None)


def test_the_extract_keeps_every_threads_calls() -> None:
    """The extract keeps a sub-agent's calls."""
    steps = [factories.tool_step(1, 1, call_id="main"), factories.tool_step(2, 1, call_id="sub")]
    steps[1] = steps[1].model_copy(update={"extra": _with_thread(steps[1], "sub-1")})
    replicate = Replicate(
        task_plan=factories.task_plan(),
        execution=None,
        trajectory=factories.trajectory(steps),
        grades=(),
    )
    assert [call.tool_id for call in replicate_extract(replicate, "x").calls] == ["main", "sub"]
