"""The dialog loop: the opener, the stop rules, the user steps, and what the record keeps.

The subject is `DialogDriver` alone: the runner drives the fake CLI, a `ScriptedUserSimulator`
plays the user and a `ScriptedGrader` answers the criteria, so no model, no orchestrator and no
run directory take part.

The user step is appended when the turn OPENS, so no user message is left with no turn.
`TestTheUserSteps` holds the simulator's own duration on the step, and none for a pinned opener.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, get_args

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import BuildError, HandOverError
from coder_eval.harness.attempt import AttemptResult, RunnerBudgets
from coder_eval.harness.driver import DIALOG_STOP_FOR, DialogDriver, DialogResult, SpecFor, _simulator_usage
from coder_eval.harness.launch import LaunchSpec
from coder_eval.harness.replay import ScriptedClock
from coder_eval.harness.runner import TurnRunner
from coder_eval.harness.simulator import DialogHistory, ScriptedUser, SimulatorResult
from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.kernel.monitor import TurnMonitor
from coder_eval.kernel.pricing import UNPRICED, calculate_cost, is_estimate, is_priced
from coder_eval.kernel.reducer import ReducerError, TurnReducer
from coder_eval.kernel.timing import EPOCH, Clock, at_ms
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.simulation import SimulationConfig
from coder_eval.schema.records.common import (
    Cost,
    ErrorCategory,
    FailureBoundary,
    Outcome,
    StopOutcome,
    Usage,
)
from coder_eval.schema.records.execution import DialogStopReason
from coder_eval.schema.records.extension import SimulatorInfo, UserStepExtension, extension_of
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from tests.unit.harness.conftest import install_fake, runner_for, spec_for
from tests.unit.harness.fake_harness import NoStallHarness, ResumingHarness
from tests.unit.harness.fake_simulator import (
    NO_CACHE,
    SCRIPTED_MODEL,
    SCRIPTED_TOKENS,
    ScriptedGrader,
    ScriptedUserSimulator,
    TokenPair,
)


STOP = "<<<DONE>>>"
PINNED = "Please create the file."
TICK_MS = 250.0
"""What :class:`TickingClock` moves on every read, so a simulator's duration is exact."""

AGENT_USAGE = Usage(uncached_input=10, output=5)
"""What one `clean` turn of the fake CLI reports. 15 tokens, which the dialog budget counts."""

SIMULATOR_USAGE = Usage(uncached_input=5, output=7)
"""What one scripted utterance reports."""

PRICED_MODEL = "claude-haiku-4-5-20251001"
"""A simulator model on the rate card, priced at its own rate."""

FLOOR_WARNING = "the total that max_total_tokens reads is a floor"
"""The end of the one WARNING that a dialog logs when its token budget read an unmeasured count."""


class TickingClock:
    """A clock that moves a fixed step on every read, so an interval between two is exact."""

    def __init__(self, step_ms: float = TICK_MS) -> None:
        self._step_ms = step_ms
        self._reads = 0

    def now(self) -> datetime:
        self._reads += 1
        return at_ms(EPOCH, (self._reads - 1) * self._step_ms)


def sim_config(**overrides: Any) -> SimulationConfig:
    fields: dict[str, Any] = {
        "enabled": True,
        "persona": "A business user",
        "goal": "make it work",
        "max_turns": 4,
        "stop_token": STOP,
        "stop_on_criteria_pass": False,
        "check_criteria": "end_of_dialog",
    }
    return SimulationConfig(**(fields | overrides))


@dataclass
class Dialog:
    """One driver, the runner under it, and everything a case reads afterwards."""

    runner: TurnRunner
    simulator: ScriptedUserSimulator
    grader: ScriptedGrader
    driver: DialogDriver
    lines: list[HarnessLine | RunnerLine]
    launched: list[tuple[str, str | None]]
    turns: list[int]
    spec_for: SpecFor

    async def run(self) -> DialogResult:
        return await self.driver.run(self.spec_for)

    def user_steps(self) -> list[UserStepExtension]:
        """The extension of every user step the trajectory holds, in order."""
        found = [
            extension_of(step.extra, UserStepExtension)
            for step in self.runner.reducer.snapshot().steps
            if step.source == "user"
        ]
        return [step for step in found if step is not None]


async def dialog(
    env: LocalEnvironment,
    fake_dir: Path,
    *,
    scenario: str = "clean",
    utterances: Sequence[str] = (),
    simulator_raises: bool | Exception = False,
    grader: ScriptedGrader | None = None,
    harness: NoStallHarness | None = None,
    limits: RunLimits | None = None,
    budgets: RunnerBudgets | None = None,
    clock: Clock | None = None,
    initial_prompt: str | None = PINNED,
    trial_index: int = 0,
    n_trials: int = 1,
    retries: bool = False,
    simulator_model: str | None = SCRIPTED_MODEL,
    simulator_tokens: TokenPair = SCRIPTED_TOKENS,
    simulator_cache: TokenPair = NO_CACHE,
    simulator_cut: str | None = None,
    **simulation: Any,
) -> Dialog:
    """A driver wired to the fake CLI, a scripted user and a scripted grader, ready to run."""
    install_fake(fake_dir, scenario)
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(
        harness or NoStallHarness(), env, fake_dir, lines=lines, budgets=budgets, limits=limits, retries=retries
    )
    await runner.open()
    launched: list[tuple[str, str | None]] = []
    turns: list[int] = []

    def launch(prompt: str, session: str | None, turn: int) -> LaunchSpec:
        launched.append((prompt, session))
        turns.append(turn)
        return replace(spec_for(env, fake_dir, prompt=prompt), session=session)

    simulator = ScriptedUserSimulator(
        utterances,
        stop_token=STOP,
        tokens=simulator_tokens,
        cache=simulator_cache,
        raises=simulator_raises,
        model=simulator_model,
        cut=simulator_cut,
    )
    graded = grader if grader is not None else ScriptedGrader()
    return Dialog(
        runner=runner,
        simulator=simulator,
        grader=graded,
        driver=DialogDriver(
            runner,
            simulator,
            graded,
            sim_config(**simulation),
            initial_prompt=initial_prompt,
            trial_index=trial_index,
            n_trials=n_trials,
            clock=clock if clock is not None else ScriptedClock(EPOCH),
        ),
        lines=lines,
        launched=launched,
        turns=turns,
        spec_for=launch,
    )


class TestEveryStopReason:
    """One case per member of `DialogStopReason`, so no member of the Literal is unreachable."""

    def test_there_is_one_case_per_member(self) -> None:
        cases = {name.removeprefix("test_") for name in vars(TestEveryStopReason) if name.startswith("test_")}
        assert set(get_args(DialogStopReason)) <= cases

    async def test_stop_token(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A stop token in the user's reply ends the dialog."""
        ready = await dialog(env, fake_dir, utterances=[f"Looks good. {STOP}"])
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "stop_token"
        assert outcome.dialog.total_turns == 1
        assert ready.simulator.calls == 1
        assert outcome.dialog.simulator_usage == SIMULATOR_USAGE
        assert outcome.dialog.simulator_model == SCRIPTED_MODEL

    async def test_max_turns(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The dialog stops at `max_turns`."""
        ready = await dialog(env, fake_dir, utterances=["keep trying"] * 10, max_turns=3)
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "max_turns"
        assert outcome.dialog.total_turns == 3
        assert ready.simulator.calls == 2

    async def test_criteria_passed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A criteria pass stops the dialog early."""
        ready = await dialog(
            env,
            fake_dir,
            utterances=["keep going"] * 10,
            grader=ScriptedGrader([True]),
            max_turns=5,
            check_criteria="every_turn",
            stop_on_criteria_pass=True,
        )
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "criteria_passed"
        assert outcome.dialog.total_turns == 1

    async def test_tool_call_cap(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The tool-call cap counts across every dialog turn.

        Two resolved calls a turn under a cap of three: the monitor counts across the whole
        replicate, so the cap latches inside turn 2 and ends the dialog there.
        """
        ready = await dialog(
            env,
            fake_dir,
            scenario="two_tools_then_exit",
            utterances=["keep going"] * 10,
            limits=RunLimits(max_tool_calls=3),
        )
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "tool_call_cap"
        assert outcome.dialog.total_turns == 2
        assert ready.simulator.calls == 1

    async def test_budget(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """`simulation.max_total_tokens` counts the agent AND the simulator, between turns."""
        ready = await dialog(env, fake_dir, utterances=["keep going"] * 10, max_total_tokens=10)
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "budget"
        assert outcome.dialog.total_turns == 1

    async def test_run_limit_exceeded(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """`RunLimits` is the monitor's, mid-turn: it latches, and the dialog reads the latch."""
        ready = await dialog(env, fake_dir, utterances=["keep going"] * 10, limits=RunLimits(max_total_tokens=10))
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "run_limit_exceeded"
        assert outcome.dialog.total_turns == 1

    async def test_agent_crashed(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A turn the runner ended ``crashed`` ends the dialog, and the simulator is not asked again."""
        ready = await dialog(env, fake_dir, scenario="crash", utterances=["keep going"] * 10)
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "agent_crashed"
        assert outcome.dialog.total_turns == 1
        assert ready.simulator.calls == 0

    async def test_error(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A simulator failure ends the dialog as an error."""
        ready = await dialog(env, fake_dir, simulator_raises=True)
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "error"
        assert outcome.dialog.simulator_failures == 1
        assert outcome.dialog.total_turns == 1
        assert outcome.simulator_failure == "its call failed: RuntimeError: this simulator always fails"

    async def test_a_transport_failure_does_not_name_a_judge(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The simulator shares the judges' transport, and the row's error must not blame a judge."""
        failure = JudgeInfrastructureError("model request failed: 400 bad")
        ready = await dialog(env, fake_dir, simulator_raises=failure)
        outcome = await ready.run()
        assert outcome.simulator_failure == "its call failed: model request failed: 400 bad"

    @pytest.mark.parametrize(("model", "complete"), [(PRICED_MODEL, False), (None, True)])
    async def test_a_raised_model_call_leaves_the_cost_a_floor(
        self, env: LocalEnvironment, fake_dir: Path, model: str | None, complete: bool
    ) -> None:
        """A try that timed out can be billed, and no answer says how much."""
        ready = await dialog(env, fake_dir, simulator_raises=True, simulator_model=model)
        outcome = await ready.run()
        assert outcome.dialog.cost.usd is None
        assert outcome.dialog.cost.complete is complete

    async def test_an_empty_reply_is_a_simulator_failure(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """Thinking can spend the whole cap: the agent gets no empty prompt, and the call is still paid for."""
        ready = await dialog(env, fake_dir, utterances=[""], simulator_model=PRICED_MODEL)
        outcome = await ready.run()
        assert [prompt for prompt, _session in ready.launched] == [PINNED]
        assert (outcome.dialog.stop_reason, outcome.dialog.simulator_failures) == ("error", 1)
        assert outcome.dialog.simulator_usage == SIMULATOR_USAGE
        assert outcome.dialog.cost.usd is not None

    @pytest.mark.parametrize("reason", ["max_tokens", "refusal"])
    async def test_a_cut_reply_is_a_simulator_failure(self, env: LocalEnvironment, fake_dir: Path, reason: str) -> None:
        """The agent is never graded on half a request, and the call is still paid for."""
        ready = await dialog(
            env, fake_dir, utterances=["now delete the"], simulator_model=PRICED_MODEL, simulator_cut=reason
        )
        outcome = await ready.run()
        assert [prompt for prompt, _session in ready.launched] == [PINNED]
        assert (outcome.dialog.stop_reason, outcome.dialog.simulator_failures) == ("error", 1)
        assert outcome.simulator_failure == f"its reply was cut ({reason})"
        assert outcome.dialog.simulator_usage == SIMULATOR_USAGE

    async def test_a_cut_opener_launches_nothing(self, env: LocalEnvironment, fake_dir: Path) -> None:
        ready = await dialog(
            env, fake_dir, utterances=["please build"], initial_prompt=None, simulator_cut="max_tokens"
        )
        outcome = await ready.run()
        assert ready.launched == []
        assert (outcome.dialog.stop_reason, outcome.dialog.simulator_failures) == ("error", 1)

    async def test_a_cut_reply_that_holds_the_stop_token_still_ends_the_dialog_normally(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP} thank"], simulator_cut="max_tokens")
        outcome = await ready.run()
        assert (outcome.dialog.stop_reason, outcome.dialog.simulator_failures) == ("stop_token", 0)

    async def test_an_empty_opener_launches_nothing(self, env: LocalEnvironment, fake_dir: Path) -> None:
        ready = await dialog(env, fake_dir, utterances=[""], initial_prompt=None)
        outcome = await ready.run()
        assert ready.launched == []
        assert (outcome.dialog.stop_reason, outcome.dialog.simulator_failures) == ("error", 1)


class TestTheSimulatorCost:
    """The simulator is priced with `price_turn` at its pinned model (ADR 0008#row-complete-covers-every-part)."""

    async def test_a_model_off_the_rate_card_is_unpriced(self, env: LocalEnvironment, fake_dir: Path) -> None:
        outcome = await (await dialog(env, fake_dir, utterances=[f"done {STOP}"])).run()
        assert outcome.dialog.cost == UNPRICED

    async def test_a_priced_model_is_priced_at_the_rate_card(self, env: LocalEnvironment, fake_dir: Path) -> None:
        model = "claude-haiku-4-5-20251001"
        assert is_priced(model)
        assert not is_estimate(model)
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"], simulator_model=model)
        outcome = await ready.run()
        assert outcome.dialog.cost is not None
        assert outcome.dialog.cost.usd == calculate_cost(model, *SCRIPTED_TOKENS, 0, 0)
        assert outcome.dialog.cost.complete is True

    async def test_a_call_that_reported_no_output_makes_the_price_a_floor(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """Each call is priced alone: summed usage would hide the unmeasured bucket of one call."""
        model = "claude-haiku-4-5-20251001"
        ready = await dialog(env, fake_dir, utterances=["again", f"done {STOP}"], max_turns=4, simulator_model=model)
        real = ready.simulator.next_user_message

        async def second_without_output(history: DialogHistory) -> SimulatorResult:
            result = await real(history)
            if ready.simulator.calls < 2:
                return result
            return replace(result, info=result.info.model_copy(update={"output_tokens": None}))

        ready.simulator.next_user_message = second_without_output  # type: ignore[method-assign]
        outcome = await ready.run()
        assert outcome.dialog.cost is not None
        assert outcome.dialog.cost.complete is False

    async def test_a_model_call_that_reported_no_usage_is_unpriced(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A model call always spends tokens, so a call with no usage is not "nothing billed"."""
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"], simulator_model=PRICED_MODEL)
        real = ready.simulator.next_user_message

        async def without_usage(history: DialogHistory) -> SimulatorResult:
            result = await real(history)
            return replace(result, info=result.info.model_copy(update={"input_tokens": None, "output_tokens": None}))

        ready.simulator.next_user_message = without_usage  # type: ignore[method-assign]
        outcome = await ready.run()
        assert outcome.dialog.cost == UNPRICED

    async def test_a_simulator_that_never_spoke_costs_nothing_measured(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        outcome = await (await dialog(env, fake_dir, utterances=[], max_turns=1)).run()
        assert outcome.dialog.simulator_usage == Usage()
        assert outcome.dialog.cost == Cost()

    async def test_the_cache_buckets_are_recorded_and_priced_but_not_spent_of_the_budget(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """Turn 2 ends at 42 counted tokens, under the budget of 50; a counted cache write or read would
        make it 142, and the dialog would stop there as ``budget`` (ADR 0008#dialog-token-budget-floor)."""
        ready = await dialog(
            env,
            fake_dir,
            utterances=["again"] * 4,
            max_turns=3,
            max_total_tokens=50,
            simulator_model=PRICED_MODEL,
            simulator_cache=(100, 100),
        )
        outcome = await ready.run()
        assert (outcome.dialog.stop_reason, outcome.dialog.total_turns) == ("max_turns", 3)
        assert outcome.dialog.simulator_usage == Usage(uncached_input=10, output=14, cache_creation=200, cache_read=200)
        only_write, only_read, one_call = (
            calculate_cost(PRICED_MODEL, *SCRIPTED_TOKENS, *cache) for cache in ((100, 0), (0, 100), (100, 100))
        )
        assert only_write is not None
        assert only_read is not None
        assert one_call is not None
        assert one_call > max(only_write, only_read)
        assert outcome.dialog.cost is not None
        assert outcome.dialog.cost.usd == pytest.approx(2 * one_call)
        assert outcome.dialog.cost.complete is True


def floor_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The budget-floor WARNINGs among what the driver logged."""
    return [record for record in caplog.records if FLOOR_WARNING in record.getMessage()]


class TestTheBudgetFloorWarning:
    """A count that the dialog budget reads as 0 because nobody measured it logs one WARNING per dialog,
    and never stops the dialog (ADR 0008#dialog-token-budget-floor)."""

    async def test_an_unmeasured_simulator_output_warns_once_over_two_turns(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        ready = await dialog(env, fake_dir, utterances=["again", f"done {STOP}"], simulator_tokens=(5, None))
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.driver"):
            outcome = await ready.run()
        assert (outcome.dialog.stop_reason, outcome.dialog.total_turns) == ("stop_token", 2)
        assert ready.simulator.calls == 2
        assert [record.levelno for record in floor_warnings(caplog)] == [logging.WARNING]

    async def test_an_unmeasured_agent_input_warns(
        self, env: LocalEnvironment, fake_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A per-turn usage can leave the uncached input unmeasured; the reducer refuses it per step."""
        ready = await dialog(env, fake_dir, utterances=["again", f"done {STOP}"])
        real = ready.runner.run_turn

        async def without_input(spec: LaunchSpec, *, user: UserStepExtension | None = None) -> AttemptResult:
            attempt = await real(spec, user=user)
            assert attempt.closed is not None
            entry = attempt.closed.entry.model_copy(update={"usage": Usage(output=5)})
            return attempt._replace(closed=replace(attempt.closed, entry=entry))

        ready.runner.run_turn = without_input  # type: ignore[method-assign]
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.driver"):
            outcome = await ready.run()
        assert outcome.dialog.total_turns == 2
        assert len(floor_warnings(caplog)) == 1

    @pytest.mark.parametrize(
        ("model", "tokens", "budget"),
        [
            pytest.param(SCRIPTED_MODEL, SCRIPTED_TOKENS, 1_000, id="fully-measured"),
            pytest.param(None, (None, None), 1_000, id="no-model-plays-the-user"),
            pytest.param(SCRIPTED_MODEL, (5, None), None, id="no-budget"),
        ],
    )
    async def test_no_warning_without_a_budget_that_read_an_unmeasured_model_count(
        self,
        env: LocalEnvironment,
        fake_dir: Path,
        caplog: pytest.LogCaptureFixture,
        model: str | None,
        tokens: TokenPair,
        budget: int | None,
    ) -> None:
        ready = await dialog(
            env,
            fake_dir,
            utterances=["again", f"done {STOP}"],
            simulator_model=model,
            simulator_tokens=tokens,
            max_total_tokens=budget,
        )
        with caplog.at_level(logging.WARNING, logger="coder_eval.harness.driver"):
            outcome = await ready.run()
        assert outcome.dialog.total_turns == 2
        assert floor_warnings(caplog) == []


class TestTheOpener:
    """Who opens the dialog: the simulator when no `initial_prompt` is pinned, else the pin."""

    async def test_the_simulator_opens_when_no_initial_prompt_is_pinned(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """With no pinned `initial_prompt`, the simulator writes the opener."""
        ready = await dialog(
            env,
            fake_dir,
            initial_prompt=None,
            utterances=["I want to build a little thing.", f"Great, thanks. {STOP}"],
        )
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "stop_token"
        assert outcome.dialog.total_turns == 1
        assert ready.simulator.calls == 2
        assert ready.simulator.histories[0] == []
        assert ready.launched[0][0] == "I want to build a little thing."
        assert outcome.dialog.simulator_usage == Usage(uncached_input=10, output=14)
        opener = ready.user_steps()[0]
        assert opener.raw_text == "I want to build a little thing."
        assert opener.simulator is not None, "a generated opener is an utterance, and it cost a call"
        assert (opener.simulator.model, opener.simulator.input_tokens) == (SCRIPTED_MODEL, 5)
        assert opener.simulator.stop_requested is False
        assert (opener.turn, opener.attempt) == (1, 1)

    async def test_an_opener_that_fails_aborts_before_any_agent_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A failed opener aborts the dialog before any turn."""
        ready = await dialog(env, fake_dir, initial_prompt=None, simulator_raises=True)
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "error"
        assert outcome.dialog.simulator_failures == 1
        assert outcome.dialog.total_turns == 0
        assert (outcome.attempts, ready.launched, ready.grader.checks) == ([], [], 0)

    async def test_an_opener_carrying_the_stop_token_short_circuits(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """An opener that holds the stop token ends the dialog before any turn.

        Running an agent turn only to learn the user is already done would spend a turn budget.
        """
        ready = await dialog(
            env, fake_dir, initial_prompt=None, utterances=[f"Actually, nevermind — not needed. {STOP}"]
        )
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "stop_token"
        assert outcome.dialog.total_turns == 0
        assert (outcome.attempts, ready.launched) == ([], [])
        assert outcome.dialog.simulator_usage == SIMULATOR_USAGE


class TestTheUserSteps:
    """Each turn starts with its own user step, which holds the simulator's duration."""

    async def test_each_turns_agent_steps_follow_its_own_user_step(self, env: LocalEnvironment, fake_dir: Path) -> None:
        ready = await dialog(env, fake_dir, utterances=["try again please", f"all good now {STOP}"])
        outcome = await ready.run()
        assert outcome.dialog.total_turns == 2
        assert [step.source for step in ready.runner.reducer.snapshot().steps] == ["user", "agent", "user", "agent"]
        assert [step.message for step in ready.runner.reducer.snapshot().steps if step.source == "user"] == [
            PINNED,
            "try again please",
        ]

    async def test_a_pinned_opener_records_no_simulator(self, env: LocalEnvironment, fake_dir: Path) -> None:
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"])
        await ready.run()
        opener = ready.user_steps()[0]
        assert (opener.simulator, opener.raw_text, opener.generation_ms) == (None, None, None)
        assert (opener.turn, opener.attempt) == (1, 1)

    async def test_a_simulated_step_records_the_call_it_cost_and_the_time_it_took(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        ready = await dialog(
            env,
            fake_dir,
            clock=TickingClock(),
            utterances=["try again please", f"all good now {STOP}"],
        )
        await ready.run()
        spoken = ready.user_steps()[1]
        assert spoken.generation_ms == TICK_MS
        assert spoken.started_at is not None
        assert spoken.completed_at is not None
        assert spoken.raw_text == "try again please"
        assert spoken.simulator is not None
        assert (spoken.simulator.model, spoken.simulator.input_tokens) == (SCRIPTED_MODEL, 5)
        assert spoken.simulator.stop_requested is False
        assert (spoken.turn, spoken.attempt) == (2, 1)

    async def test_the_simulators_tokens_never_join_the_turns_own(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The agent's bill is the agent's: a simulator token in it would break the identity."""
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"])
        outcome = await ready.run()
        assert outcome.attempts[0].closed is not None
        assert outcome.attempts[0].closed.entry.usage == AGENT_USAGE
        assert outcome.dialog.simulator_usage == SIMULATOR_USAGE

    async def test_an_empty_agent_reply_is_still_a_history_entry(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The fake writes no text, so `agent_output` is None and the history entry is ``''``."""
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"])
        await ready.run()
        assert ready.simulator.histories[0] == [(PINNED, "")]


class TestTheCriteriaCheck:
    """When the grader is asked, and what a grader that raises does to the dialog."""

    async def test_end_of_dialog_never_asks_the_grader(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """The final grade is the end-of-dialog check (ADR 0012#final-grade-ends-dialog)."""
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"])
        await ready.run()
        assert ready.grader.checks == 0

    async def test_both_asks_after_each_turn_only(self, env: LocalEnvironment, fake_dir: Path) -> None:
        ready = await dialog(env, fake_dir, utterances=["again", f"done {STOP}"], check_criteria="both", max_turns=4)
        await ready.run()
        assert ready.grader.checks == 2

    async def test_every_turn_does_not_ask_again_at_the_end(self, env: LocalEnvironment, fake_dir: Path) -> None:
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"], check_criteria="every_turn")
        await ready.run()
        assert ready.grader.checks == 1

    async def test_a_grader_that_raises_ends_the_dialog_and_keeps_the_attempts(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        ready = await dialog(
            env,
            fake_dir,
            utterances=["again"] * 4,
            grader=ScriptedGrader(raises=True),
            check_criteria="every_turn",
        )
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "error"
        assert outcome.dialog.total_turns == 1
        assert len(outcome.attempts) == 1
        assert ready.grader.checks == 1
        assert outcome.grader_failed

    async def test_a_grader_that_would_raise_is_never_asked_under_end_of_dialog(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"], grader=ScriptedGrader(raises=True))
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "stop_token"
        assert not outcome.grader_failed
        assert ready.grader.checks == 0

    async def test_a_sandbox_that_cannot_hand_the_files_back_fails_the_replicate(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """Not a grader failure: the next turn could not run as the agent."""

        class HandOverFails(ScriptedGrader):
            async def check(self) -> bool | None:
                raise HandOverError("could not hand ['/work', '/root'] over to uid 1000: read-only")

        ready = await dialog(
            env, fake_dir, utterances=["again"] * 4, grader=HandOverFails(), check_criteria="every_turn"
        )
        with pytest.raises(HandOverError, match="read-only") as raised:
            await ready.run()
        assert raised.value.boundary is FailureBoundary.SANDBOX

    async def test_any_other_build_error_of_the_check_is_a_grader_failure(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A `fresh` grade environment that would not start ends the dialog, as it always did."""

        class FreshGradeFails(ScriptedGrader):
            async def check(self) -> bool | None:
                raise BuildError("docker run failed for the restored copy")

        ready = await dialog(
            env, fake_dir, utterances=["again"] * 4, grader=FreshGradeFails(), check_criteria="every_turn"
        )
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "error"


class TestWhenTwoRulesFireOnTheSameTurn:
    """Which reason the dialog records when the cap and another rule both want the turn."""

    async def test_criteria_that_passed_outrank_the_tool_call_cap(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A criteria pass outranks the tool-call cap."""
        ready = await dialog(
            env,
            fake_dir,
            scenario="two_tools_then_exit",
            utterances=["keep going"] * 4,
            grader=ScriptedGrader([True]),
            limits=RunLimits(max_tool_calls=1),
            check_criteria="every_turn",
            stop_on_criteria_pass=True,
        )
        outcome = await ready.run()
        assert ready.runner.monitor.should_stop() is not None
        assert outcome.dialog.stop_reason == "criteria_passed"
        assert outcome.dialog.total_turns == 1

    async def test_a_run_limit_the_monitor_latched_outranks_criteria_that_passed(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """The budget gate runs first and is NOT guarded by the criteria (arch#dialog).

        Without that first branch the criteria pass wins the same turn, and a dialog that blew
        its token budget is recorded as a success.
        """
        ready = await dialog(
            env,
            fake_dir,
            utterances=["keep going"] * 4,
            grader=ScriptedGrader([True]),
            limits=RunLimits(max_total_tokens=10),
            check_criteria="every_turn",
            stop_on_criteria_pass=True,
        )
        outcome = await ready.run()
        assert ready.runner.monitor.should_stop() is Outcome.TOKEN_BUDGET
        assert ready.grader.checks == 1, "the grader really was asked and really said yes"
        assert outcome.dialog.stop_reason == "run_limit_exceeded"

    async def test_a_capped_last_turn_still_records_the_cap(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """A capped last turn still records the cap.

        The turn that reaches the cap is also the last exchange the turn cap allows, and the
        cap is what the dialog records: only a criteria pass outranks it.
        """
        ready = await dialog(
            env,
            fake_dir,
            scenario="two_tools_then_exit",
            utterances=["keep going"] * 4,
            limits=RunLimits(max_tool_calls=3),
            max_turns=2,
        )
        outcome = await ready.run()
        assert outcome.dialog.total_turns == 2
        assert outcome.dialog.stop_reason == "tool_call_cap"


class TestALatchWithNoDialogMeaning:
    """`EARLY_CRITERION` latches on a criterion that FAILED as well as on one that passed.

    `resolve/checks.py::validate_early_stop` refuses criterion-level arming together with
    `simulation.enabled`, so the monitor cannot latch it inside a dialog today. If that refusal is
    ever relaxed, the driver must not answer with a guess — least of all `criteria_passed`, which
    would book a dialog whose criteria failed as a success (arch#dialog).
    """

    def test_no_latch_of_the_monitors_means_the_criteria_passed(self) -> None:
        assert "criteria_passed" not in DIALOG_STOP_FOR.values()

    def test_the_early_criterion_latch_maps_to_no_dialog_reason(self) -> None:
        assert DIALOG_STOP_FOR[Outcome.STOPPED_EARLY] is None

    def test_every_stop_outcome_has_a_dialog_answer(self) -> None:
        assert set(DIALOG_STOP_FOR) == set(get_args(StopOutcome))

    async def test_it_raises_rather_than_record_a_reason_the_run_did_not_show(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"])
        monkeypatch.setattr(TurnMonitor, "should_stop", lambda _self: Outcome.STOPPED_EARLY)
        with pytest.raises(RuntimeError, match="no dialog stop reason"):
            await ready.run()


class TestTheSessionADialogResumes:
    """A kind that promised resume must name its session, or turn 2 forgets turn 1."""

    async def test_the_session_the_decoder_named_reaches_the_next_turn(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        ready = await dialog(env, fake_dir, harness=ResumingHarness(), utterances=["again", f"done {STOP}"])
        await ready.run()
        assert ready.launched == [(PINNED, None), ("again", "s-1")]

    async def test_each_turn_is_launched_with_its_own_one_based_number(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """`SpecFor` receives the turn about to run, so a gateway tag says ``turn=2`` on turn 2."""
        ready = await dialog(env, fake_dir, harness=ResumingHarness(), utterances=["again", f"done {STOP}"])
        await ready.run()
        assert ready.turns == [1, 2]

    async def test_a_promise_of_resume_with_no_session_named_is_a_plugin_bug(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        ready = await dialog(
            env, fake_dir, scenario="no_session", harness=ResumingHarness(), utterances=["again", f"done {STOP}"]
        )
        with pytest.raises(RuntimeError, match="declares session_resume"):
            await ready.run()

    async def test_a_first_turn_crash_on_a_resuming_harness_is_recorded_not_raised(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A crash names no session, and it is the agent's outcome, not a plugin bug."""
        ready = await dialog(env, fake_dir, scenario="crash", harness=ResumingHarness(), utterances=["again"] * 4)
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "agent_crashed"
        assert outcome.attempts[-1].error_kind is ErrorCategory.AGENT_CRASH
        assert ready.simulator.calls == 0

    async def test_a_kind_that_does_not_promise_resume_is_not_asked_for_a_session(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        ready = await dialog(env, fake_dir, scenario="no_session", utterances=["again", f"done {STOP}"])
        outcome = await ready.run()
        assert outcome.dialog.total_turns == 2
        assert ready.launched == [(PINNED, None), ("again", None)]


class TestACrashedTurn:
    """A turn that is ``crashed`` after its retries ends the dialog (arch#dialog)."""

    async def test_a_turn_the_reducer_refused_is_a_crash_and_ends_the_dialog(
        self, env: LocalEnvironment, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``AttemptResult.closed is None`` is the reducer's own refusal, recorded ``CRASHED``."""

        def refuse(self: TurnReducer, status: str, **fields: object) -> None:
            raise ReducerError("the arithmetic does not hold")

        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"])
        monkeypatch.setattr(TurnReducer, "end_turn", refuse)
        outcome = await ready.run()
        assert outcome.attempts[0].closed is None
        assert outcome.attempts[0].line.outcome is Outcome.CRASHED
        assert outcome.dialog.stop_reason == "agent_crashed"
        assert ready.simulator.calls == 0

    async def test_a_crash_a_retry_recovered_from_does_not_end_the_dialog(
        self, env: LocalEnvironment, fake_dir: Path, instant_backoff: list[float]
    ) -> None:
        """The runner returns only the turn's final attempt, so a recovered crash is not seen."""
        ready = await dialog(env, fake_dir, scenario="crash_then_clean", utterances=[f"done {STOP}"], retries=True)
        outcome = await ready.run()
        assert len(instant_backoff) == 1, "the first attempt crashed and was retried"
        assert outcome.attempts[0].line.outcome is Outcome.COMPLETED
        assert outcome.dialog.stop_reason == "stop_token"
        assert ready.simulator.calls == 1


class TestNoCheckAfterATerminalTurn:
    """A turn that ended ``crashed`` or ``timeout`` is a terminal failure: no criterion is checked.

    The pipeline runs only the diagnostic subset after it, and no judge (arch#judges).
    """

    @pytest.mark.parametrize("check_criteria", ["end_of_dialog", "both", "every_turn"])
    async def test_a_crashed_turn_asks_the_grader_nothing(
        self, env: LocalEnvironment, fake_dir: Path, check_criteria: str
    ) -> None:
        ready = await dialog(
            env, fake_dir, scenario="crash", utterances=["keep going"] * 4, check_criteria=check_criteria
        )
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "agent_crashed"
        assert ready.grader.checks == 0

    @pytest.mark.parametrize("check_criteria", ["end_of_dialog", "both", "every_turn"])
    async def test_a_timed_out_turn_asks_the_grader_nothing(
        self, env: LocalEnvironment, fake_dir: Path, check_criteria: str
    ) -> None:
        ready = await dialog(
            env,
            fake_dir,
            scenario="hang",
            utterances=["keep going"] * 4,
            budgets=RunnerBudgets(0.5, 0.3, 0.3),
            check_criteria=check_criteria,
        )
        outcome = await ready.run()
        assert outcome.attempts[-1].line.outcome is Outcome.TIMEOUT
        assert outcome.dialog.stop_reason == "run_limit_exceeded"
        assert ready.grader.checks == 0

    async def test_a_grader_that_would_hand_over_does_not_replace_the_crash(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A check that raises `HandOverError` after a crash would fail the replicate as the sandbox's."""

        class HandOverFails(ScriptedGrader):
            async def check(self) -> bool | None:
                raise HandOverError("could not hand ['/work'] over to uid 1000: read-only")

        ready = await dialog(env, fake_dir, scenario="crash", grader=HandOverFails())
        outcome = await ready.run()
        assert outcome.dialog.stop_reason == "agent_crashed"


class TestTheTrialIndex:
    """The driver records the trial index that it is given."""

    async def test_the_driver_records_the_trial_it_was_told_it_is(self, env: LocalEnvironment, fake_dir: Path) -> None:
        ready = await dialog(env, fake_dir, utterances=[f"done {STOP}"], trial_index=2, n_trials=3)
        outcome = await ready.run()
        assert (outcome.dialog.trial_index, outcome.dialog.n_trials) == (2, 3)


class TestAScriptedDialog:
    """`ScriptedUser` plays the user: each authored turn is sent verbatim, and the script is the cap."""

    SCRIPT = ("Create the file.", "Now add a line to it.", "Thanks, that is all.")

    async def test_every_turn_is_sent_verbatim_and_the_last_ends_it(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        install_fake(fake_dir, "clean")
        runner = runner_for(NoStallHarness(), env, fake_dir, lines=[], retries=False)
        await runner.open()
        launched: list[str] = []

        def launch(prompt: str, session: str | None, turn: int) -> LaunchSpec:
            launched.append(prompt)
            return replace(spec_for(env, fake_dir, prompt=prompt), session=session)

        driver = DialogDriver(
            runner,
            ScriptedUser(self.SCRIPT),
            ScriptedGrader(),
            SimulationConfig(enabled=True, turns=list(self.SCRIPT)),
            initial_prompt=None,
            trial_index=0,
            n_trials=1,
            clock=ScriptedClock(EPOCH),
        )
        outcome = await driver.run(launch)
        assert launched == list(self.SCRIPT)
        assert len(outcome.attempts) == 3
        assert (outcome.dialog.stop_reason, outcome.dialog.total_turns) == ("max_turns", 3)
        assert outcome.dialog.simulator_model is None
        assert outcome.dialog.cost == Cost(usd=None, source="none", complete=True)


def test_every_simulator_token_count_reaches_the_usage() -> None:
    """A token field added to `SimulatorInfo` and left out of the mapping is spend that no total counts."""
    counts = [name for name, field in SimulatorInfo.model_fields.items() if field.annotation == int | None]
    info = SimulatorInfo(**{name: 101 + index for index, name in enumerate(counts)})
    usage = _simulator_usage(info)
    mapped = sorted(value for value in usage.model_dump().values() if isinstance(value, int))
    assert mapped == sorted(getattr(info, name) for name in counts)
