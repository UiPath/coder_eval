"""R08: every live criterion ships contract cases, and its verdict honours them (ADR 0013).

`TurnMonitor` latches a verdict and never asks again, so a verdict that flips or wobbles corrupts
the stop logic silently. Monotonicity over arbitrary Python is undecidable, so the rule replays:
for every registered entry that carries a verdict, the cases exist, every polarity an instance
claims decidable is reached, the authored order holds, and seeded, renumbered shuffles hold too.
A pytest check rather than an AST rule because it executes verdicts (`tests/lint/rules/` reads
one file at a time), and it reads the registry, so a third-party live criterion is checked the
same way. The meta-cases at the end prove the replay fires.

Honest limit: this proves the contract on the trajectories an author supplied, not in general.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from coder_eval.grading.live_cases import ContractCase, LiveCase, ToolCallSpec, trajectory_of
from coder_eval.grading.registry import CriterionEntry, criteria
from coder_eval.kernel.ports import LiveVerdict, Verdict
from coder_eval.schema.inputs.criteria import SkillTriggeredCriterion
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.views import tool_calls
from coder_eval.testing.contract import assert_contract_cases, assert_permutation_invariant, contract_cases


pytestmark = pytest.mark.lint


def live_entries() -> list[CriterionEntry]:
    return [entry for entry in criteria().values() if issubclass(entry.model, LiveSuccessCriterion)]


def live_cases() -> list[tuple[str, LiveCase]]:
    return [(entry.type_name, live_case) for entry in live_entries() for live_case in contract_cases(entry)]


def verdict_of(type_name: str, live_case: LiveCase) -> LiveVerdict:
    entry = criteria()[type_name]
    assert entry.live is not None
    return entry.live(live_case.criterion)


class TestEveryLiveCriterionShipsItsCases:
    def test_the_registry_holds_live_criteria_at_all(self) -> None:
        assert {entry.type_name for entry in live_entries()} >= {"command_executed", "skill_triggered"}

    @pytest.mark.parametrize("entry", live_entries(), ids=lambda entry: entry.type_name)
    def test_a_live_model_carries_a_verdict_and_complete_cases(self, entry: CriterionEntry) -> None:
        assert entry.live is not None, f"{entry.type_name} is live-observable and registers no verdict"
        assert contract_cases(entry), f"{entry.type_name} ships no contract case"


def case_id(value: object) -> str:
    return value.case.name if isinstance(value, LiveCase) else str(value)


class TestTheVerdictsHonourTheirCases:
    @pytest.mark.parametrize(("type_name", "live_case"), live_cases(), ids=case_id)
    def test_the_authored_order(self, type_name: str, live_case: LiveCase) -> None:
        assert_contract_cases(verdict_of(type_name, live_case), [live_case.case])

    @pytest.mark.parametrize(("type_name", "live_case"), live_cases(), ids=case_id)
    def test_every_seeded_shuffle(self, type_name: str, live_case: LiveCase) -> None:
        assert_permutation_invariant(verdict_of(type_name, live_case), live_case.case)


@dataclass(frozen=True)
class Synthetic:
    """A verdict scripted by a function of the trajectory, for the meta-cases."""

    decision: Callable[[Trajectory], Verdict]

    @property
    def criterion(self) -> LiveSuccessCriterion:
        return SkillTriggeredCriterion(description="synthetic", skill_name="alpha", expected_skill="alpha")

    def decide(self, trajectory: Trajectory) -> Verdict:
        return self.decision(trajectory)


def bash(command: str) -> ToolCallSpec:
    return ToolCallSpec(tool="Bash", parameters={"command": command})


def recency_case() -> ContractCase:
    calls = [bash("ls"), bash("cat x"), bash("pwd")]
    return ContractCase(
        name="synthetic recency",
        prefixes=tuple(trajectory_of(calls[:length]) for length in range(len(calls) + 1)),
        expected=("undecided", "undecided", "undecided", "pass"),
    )


def last_command(trajectory: Trajectory, *, sort: bool) -> str | None:
    calls = tool_calls(trajectory)
    if sort:
        calls = sorted(calls, key=lambda call: call.sequence_number or 0)
    return str(calls[-1].parameters.get("command")) if calls else None


class TestTheReplayFires:
    """A green replay proves nothing unless the layer catches the bug shapes it exists for."""

    def test_permutation_layer_detects_an_order_sensitive_verdict(self) -> None:
        """A recency bug is monotone on an ordering that ends with the match; only a reordering shows it."""
        verdict = Synthetic(lambda trajectory: "pass" if last_command(trajectory, sort=False) == "pwd" else "undecided")
        case = recency_case()
        assert_contract_cases(verdict, [case])
        with pytest.raises(AssertionError, match="never goes back"):
            assert_permutation_invariant(verdict, case)

    def test_permutation_renumbers_so_a_sequence_sorting_verdict_is_still_probed(self) -> None:
        """A verdict that sorts by ``sequence`` would undo an un-renumbered shuffle and hide the same bug."""
        verdict = Synthetic(lambda trajectory: "pass" if last_command(trajectory, sort=True) == "pwd" else "undecided")
        with pytest.raises(AssertionError, match="never goes back"):
            assert_permutation_invariant(verdict, recency_case())

    def test_a_polarity_gap_is_named(self) -> None:
        @dataclass(frozen=True)
        class Entry:
            type_name: str
            live: Callable[[LiveSuccessCriterion], LiveVerdict] | None
            cases: tuple[LiveCase, ...]

        undecided_only = ContractCase(name="never decides", prefixes=(trajectory_of([]),), expected=("undecided",))
        criterion = SkillTriggeredCriterion(description="s", skill_name="alpha", expected_skill="alpha")
        entry = Entry("synthetic", lambda _: Synthetic(lambda _: "undecided"), (LiveCase(criterion, undecided_only),))
        with pytest.raises(AssertionError, match="claim polarity 'pass'"):
            contract_cases(entry)
        with pytest.raises(AssertionError, match="ships none"):
            contract_cases(Entry("synthetic", entry.live, ()))
