"""``assert_contract_cases``: a live criterion is deterministic and monotonic, or it is not one."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass

import pytest

from coder_eval.grading.live_cases import ContractCase, LiveCase, ToolCallSpec, trajectory_of
from coder_eval.kernel.ports import LiveVerdict, Verdict
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion, StopEarlyPolicy
from coder_eval.schema.inputs.criteria.trajectory import CommandExecutedCriterion
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.views import tool_calls
from coder_eval.testing.contract import assert_contract_cases, assert_permutation_invariant, contract_cases
from tests import factories


def _criterion() -> LiveSuccessCriterion:
    return CommandExecutedCriterion(
        description="ran ls", command_pattern="ls", require_success=True, stop_early=StopEarlyPolicy()
    )


def _prefixes(count: int) -> tuple[Trajectory, ...]:
    return tuple(factories.trajectory([factories.user_step(1, 1), factories.agent_step(2, 1)]) for _ in range(count))


class _Scripted:
    """A verdict that answers from a list, one answer per DISTINCT prefix."""

    def __init__(self, answers: list[Verdict]) -> None:
        self._answers = answers
        self._seen: dict[int, Verdict] = {}
        self._next = itertools.count()

    @property
    def criterion(self) -> LiveSuccessCriterion:
        return _criterion()

    def decide(self, trajectory: Trajectory) -> Verdict:
        key = id(trajectory)
        if key not in self._seen:
            self._seen[key] = self._answers[min(next(self._next), len(self._answers) - 1)]
        return self._seen[key]


class _Flaky:
    """A verdict that answers differently every time it is asked."""

    def __init__(self) -> None:
        self._count = 0

    @property
    def criterion(self) -> LiveSuccessCriterion:
        return _criterion()

    def decide(self, trajectory: Trajectory) -> Verdict:
        self._count += 1
        return "pass" if self._count % 2 else "undecided"


def _case(answers: list[Verdict]) -> ContractCase:
    return ContractCase(name="ran ls", prefixes=_prefixes(len(answers)), expected=tuple(answers))


def test_a_monotonic_verdict_passes() -> None:
    answers: list[Verdict] = ["undecided", "undecided", "pass"]
    assert_contract_cases(_Scripted(answers), [_case(answers)])


def test_a_verdict_that_stays_undecided_passes() -> None:
    answers: list[Verdict] = ["undecided", "undecided"]
    assert_contract_cases(_Scripted(answers), [_case(answers)])


def test_a_verdict_that_flips_back_fails_and_names_the_prefix() -> None:
    answers: list[Verdict] = ["pass", "undecided"]
    with pytest.raises(AssertionError, match="prefix 1: answered 'undecided' after settling on 'pass'"):
        assert_contract_cases(_Scripted(answers), [_case(answers)])


def test_a_verdict_that_flips_from_pass_to_fail_fails() -> None:
    answers: list[Verdict] = ["pass", "fail"]
    with pytest.raises(AssertionError, match="after settling on 'pass'"):
        assert_contract_cases(_Scripted(answers), [_case(answers)])


def test_a_non_deterministic_verdict_fails() -> None:
    case = ContractCase(name="ran ls", prefixes=_prefixes(1), expected=("pass",))
    with pytest.raises(AssertionError, match="asked twice, answered"):
        assert_contract_cases(_Flaky(), [case])


def test_an_unexpected_answer_fails_and_names_both() -> None:
    case = ContractCase(name="ran ls", prefixes=_prefixes(1), expected=("fail",))
    with pytest.raises(AssertionError, match="expected 'fail', answered 'pass'"):
        assert_contract_cases(_Scripted(["pass"]), [case])


def test_several_cases_are_all_walked() -> None:
    answers: list[Verdict] = ["undecided", "pass"]
    assert_contract_cases(_Scripted(answers), [_case(answers)])


def test_a_case_whose_prefixes_and_answers_disagree_names_itself() -> None:
    """Built wrong, it says so where it is built, not as an interpreter message at the check."""
    with pytest.raises(ValueError, match="contract case 'ran ls' has 2 prefix"):
        ContractCase(name="ran ls", prefixes=_prefixes(2), expected=("pass",))


class _Recency:
    """A verdict read off the LATEST call: monotone on one ordering, not on its reorderings."""

    @property
    def criterion(self) -> LiveSuccessCriterion:
        return _criterion()

    def decide(self, trajectory: Trajectory) -> Verdict:
        calls = tool_calls(trajectory)
        return "pass" if calls and calls[-1].parameters.get("command") == "pwd" else "undecided"


def _bash(command: str) -> ToolCallSpec:
    return ToolCallSpec(tool="Bash", parameters={"command": command})


def _prefix_case(calls: list[ToolCallSpec], expected: tuple[Verdict, ...]) -> ContractCase:
    return ContractCase(
        name="recency", prefixes=tuple(trajectory_of(calls[:n]) for n in range(len(calls) + 1)), expected=expected
    )


class TestThePermutationLayer:
    def test_a_recency_verdict_holds_on_the_authored_order_and_fails_on_a_shuffle(self) -> None:
        case = _prefix_case(
            [_bash("ls"), _bash("cat x"), _bash("pwd")], ("undecided", "undecided", "undecided", "pass")
        )
        assert_contract_cases(_Recency(), [case])
        with pytest.raises(AssertionError, match=r"\[shuffle \d/5, seed 7919\] prefix \d: answered 'undecided'"):
            assert_permutation_invariant(_Recency(), case)

    def test_a_latching_verdict_holds_on_every_shuffle(self) -> None:
        from coder_eval.grading.live import CommandExecutedVerdict

        criterion = CommandExecutedCriterion(description="curl", command_pattern="curl", min_count=1)
        case = _prefix_case([_bash("ls"), _bash("curl x"), _bash("pwd")], ("undecided", "undecided", "pass", "pass"))
        assert_permutation_invariant(CommandExecutedVerdict(criterion), case, shuffles=8)

    def test_a_case_with_no_calls_is_a_single_empty_prefix(self) -> None:
        case = ContractCase(name="empty", prefixes=(trajectory_of([]),), expected=("undecided",))
        assert_permutation_invariant(_Recency(), case)


class TestContractCases:
    @dataclass(frozen=True)
    class Entry:
        type_name: str
        live: Callable[[LiveSuccessCriterion], LiveVerdict] | None
        cases: tuple[LiveCase, ...]

    def test_an_entry_without_a_verdict_has_no_cases_to_check(self) -> None:
        assert contract_cases(self.Entry("file_exists", None, ())) == ()

    def test_a_verdict_without_cases_is_refused(self) -> None:
        with pytest.raises(AssertionError, match="command_executed: a live criterion ships contract cases"):
            contract_cases(self.Entry("command_executed", lambda c: _Scripted(["pass"]), ()))

    def test_a_claimed_polarity_no_case_reaches_is_named(self) -> None:
        never = ContractCase(name="never", prefixes=(trajectory_of([]),), expected=("undecided",))
        entry = self.Entry("command_executed", lambda c: _Scripted(["undecided"]), (LiveCase(_criterion(), never),))
        with pytest.raises(AssertionError, match="claim polarity 'pass' is live-decidable, but no case reaches it"):
            contract_cases(entry)

    def test_complete_cases_come_back_as_given(self) -> None:
        reaches = ContractCase(name="pass", prefixes=(trajectory_of([_bash("ls")]),), expected=("pass",))
        cases = (LiveCase(_criterion(), reaches),)
        assert contract_cases(self.Entry("command_executed", lambda c: _Scripted(["pass"]), cases)) == cases


class TestTrajectoryOf:
    def test_it_round_trips_through_the_record_model(self) -> None:
        trajectory = trajectory_of([_bash("ls"), ToolCallSpec(tool="Read", parameters={"file_path": "a"}, status=None)])
        again = Trajectory.model_validate(trajectory.model_dump(mode="json"))
        assert again == trajectory
        assert [call.result_status for call in tool_calls(again)] == ["success", None]

    def test_the_sequence_is_the_position_unless_the_spec_names_one(self) -> None:
        trajectory = trajectory_of([_bash("a"), ToolCallSpec(tool="Bash", parameters={"command": "b"}, sequence=9)])
        assert [call.sequence_number for call in tool_calls(trajectory)] == [0, 9]
