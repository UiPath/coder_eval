"""A dialog's turns with a simulated user (arch#dialog).

An ordinary task runs one `TurnRunner.run_turn`; the pipeline builds `DialogDriver` for one whose
``simulation`` is enabled, and a harness learns it only from `LaunchSpec.dialog`. The driver owns the loop
only: the runner still owns the process, the clock, the caps and the record, and no turn,
simulator or grader failure escapes as an exception.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, get_args

from coder_eval.env.protocol import HandOverError
from coder_eval.harness.attempt import AttemptResult
from coder_eval.harness.launch import LaunchSpec
from coder_eval.harness.runner import TurnRunner
from coder_eval.harness.simulator import SimulatorResult, UserSimulator, evaluate_stop
from coder_eval.kernel.errors import JudgeInfrastructureError, truncate_crash_message
from coder_eval.kernel.pricing import UNPRICED, price_turn, total_cost
from coder_eval.kernel.reducer import ClosedAttempt
from coder_eval.kernel.timing import Clock, elapsed_ms
from coder_eval.schema.inputs.simulation import SimulationConfig
from coder_eval.schema.records.common import Cost, Outcome, StopOutcome, Usage, reports_tokens, sum_usage
from coder_eval.schema.records.execution import DialogInfo, DialogStopReason
from coder_eval.schema.records.extension import SimulatorInfo, UserStepExtension
from coder_eval.schema.records.steps import UNNUMBERED


logger = logging.getLogger(__name__)

type SpecFor = Callable[[str, str | None, int], LaunchSpec]
"""How a dialog turn is launched: its prompt, the session to resume and its one-based turn."""

DIALOG_STOP_FOR: dict[StopOutcome, DialogStopReason | None] = {
    Outcome.TOOL_CALL_CAP: "tool_call_cap",
    Outcome.MODEL_TURN_CAP: "run_limit_exceeded",
    Outcome.TOKEN_BUDGET: "run_limit_exceeded",
    Outcome.COST_BUDGET: "run_limit_exceeded",
    Outcome.STOPPED_EARLY: None,
}
"""What the monitor's latched stop means for a dialog, and ``None`` where it means nothing.

Total over :data:`StopOutcome`, so a stop added later cannot be dropped in silence.
``STOPPED_EARLY`` latches on ``criterion_failed`` and ``decision_budget_exceeded`` as well as
on a pass, so no one dialog reason is true of it, and calling it ``criteria_passed`` would book
a dialog whose criteria demonstrably failed as a success. It cannot fire today —
`resolve/checks.py::validate_early_stop` refuses criterion-level arming together with
``simulation.enabled`` — and a latch that reaches the driver means that refusal was relaxed
without deciding this."""

assert set(DIALOG_STOP_FOR) == set(get_args(StopOutcome)), "Missing dialog stop reason for a StopOutcome"  # noqa: S101 — totality, checked at import

_PER_TURN_CHECKS = ("every_turn", "both")


class DialogGrader(Protocol):
    """Whether the task's criteria already pass, asked after each agent turn."""

    async def check(self) -> bool | None:
        """``True`` when every criterion passes now; ``None`` when nothing was checked.

        The pipeline binds the workspace, the reference and the criteria; the driver only asks.

        Raises:
            Exception: grading failed. The dialog ends and the pipeline records it ``CRASHED``.
        """
        ...


@dataclass(frozen=True, slots=True)
class DialogResult:
    """What a whole dialog produced: every agent attempt, and the dialog's own record part."""

    attempts: list[AttemptResult]
    dialog: DialogInfo
    grader_failed: bool = False
    """The between-turn grader raised and cut the dialog short, before its own stop rules fired."""
    simulator_failure: str | None = None
    """Why the simulator failed: its call raised, or its reply could not be used. ``None`` when it did not fail."""


@dataclass(frozen=True, slots=True)
class _Utterance:
    """One simulated utterance, and the user step the next turn opens with."""

    result: SimulatorResult
    user: UserStepExtension


@dataclass
class _Totals:
    """What a dialog accumulates across its turns."""

    tokens: int = 0
    """Agent plus simulator, which is what ``simulation.max_total_tokens`` bounds."""

    simulator: Usage = field(default_factory=Usage)
    simulator_costs: list[Cost] = field(default_factory=list)
    """One price per simulator call: a sum of usage would hide a bucket that one call left unreported."""

    failures: int = 0

    floor_warned: bool = False
    """The dialog already logged that its token total is a floor."""


class DialogDriver:
    """A simulated user and a coding agent, turn about, until one of the stop rules fires."""

    def __init__(
        self,
        runner: TurnRunner,
        simulator: UserSimulator,
        grader: DialogGrader,
        config: SimulationConfig,
        *,
        initial_prompt: str | None,
        trial_index: int,
        n_trials: int,
        clock: Clock,
    ) -> None:
        self._runner = runner
        self._simulator = simulator
        self._grader = grader
        self._config = config
        self._initial_prompt = initial_prompt
        self._trial_index = trial_index
        self._n_trials = n_trials
        self._clock = clock
        self._totals = _Totals()
        self._grader_failed = False
        self._simulator_failure: str | None = None

    async def run(self, spec_for: SpecFor) -> DialogResult:
        """Run the dialog to its end.

        The attempt's outcome is read before every other stop rule. ``TIMEOUT`` ends the dialog as
        ``run_limit_exceeded``: the agent was killed mid-turn, which 0.12.7 treated as
        terminal for the task. ``CRASHED`` (after the retries, or a turn the reducer refused)
        ends it as ``agent_crashed``, and the simulator is not asked again.

        Raises:
            RuntimeError: the harness promised `session_resume` and named no session, so the
                next turn would forget this one; or the monitor latched a stop `DIALOG_STOP_FOR`
                maps to nothing. Both are a defect elsewhere, not a dialog outcome.
        """
        opener = await self._opener()
        if isinstance(opener, str):
            return self._outcome(opener, total_turns=0, attempts=[])
        prompt, user = opener
        attempts: list[AttemptResult] = []
        history: list[tuple[str, str]] = []
        turns = 0
        passed = False
        while True:
            turns += 1
            attempt = await self._runner.run_turn(spec_for(prompt, self._runner.session, turns), user=user)
            attempts.append(attempt)
            if attempt.line.outcome is Outcome.TIMEOUT:
                return self._outcome("run_limit_exceeded", total_turns=turns, attempts=attempts)
            if attempt.line.outcome is Outcome.CRASHED or attempt.closed is None:
                return self._outcome("agent_crashed", total_turns=turns, attempts=attempts)
            history.append((prompt, attempt.closed.entry.agent_output or ""))
            self._totals.tokens += _agent_tokens(attempt.closed)
            usage = attempt.closed.entry.usage
            if usage.uncached_input is None or usage.output is None:
                self._warn_floor()
            if self._config.check_criteria in _PER_TURN_CHECKS:
                passed = await self._criteria_pass()
                if self._grader_failed:
                    return self._outcome("error", total_turns=turns, attempts=attempts, grader_failed=True)
            stop = self._stop_after_turn(turns_completed=turns, criteria_all_passed=passed)
            if stop is not None:
                return self._outcome(stop, total_turns=turns, attempts=attempts)
            spoken = await self._solicit(history)
            if spoken is None:
                self._totals.failures += 1
                return self._outcome("error", total_turns=turns, attempts=attempts)
            prompt, user = spoken.result.text, spoken.user
            if spoken.result.info.stop_requested:
                return self._outcome("stop_token", total_turns=turns, attempts=attempts)
            self._require_a_session_to_resume()

    async def _opener(self) -> tuple[str, UserStepExtension | None] | DialogStopReason:
        """The first user message: the task's own, or one the simulator writes from nothing.

        A stop reason instead means the dialog is over before an agent turn ran — the simulator
        failed, or its opener already said the task is done, and spending an agent turn to learn
        that would waste the turn budget. The pipeline records a failure as a crash and a stop
        token as ``ENDED_BEFORE_FIRST_TURN``; neither is graded.
        """
        if self._initial_prompt is not None:
            return self._initial_prompt, None
        spoken = await self._solicit([])
        if spoken is None:
            self._totals.failures += 1
            return "error"
        if spoken.result.info.stop_requested:
            return "stop_token"
        return spoken.result.text, spoken.user

    def _stop_after_turn(self, *, turns_completed: int, criteria_all_passed: bool) -> DialogStopReason | None:
        """Why the dialog ends here, in 0.12.7's order.

        A run limit the monitor latched ends it whatever the criteria say; the tool-call cap
        yields to criteria that passed, because a turn that ran out of calls and satisfied the
        task is a success, not a cap.
        """
        latched = self._latched()
        if latched == "run_limit_exceeded":
            return latched
        decision = evaluate_stop(
            self._config,
            turns_completed=turns_completed,
            total_tokens_used=self._totals.tokens,
            criteria_all_passed=criteria_all_passed,
        )
        if latched is not None and decision != "criteria_passed":
            return latched
        return decision

    def _latched(self) -> DialogStopReason | None:
        """What the monitor already decided about this replicate, in the dialog's vocabulary.

        It latches once and never clears, so a cap reached on turn 2 still ends the dialog when
        turn 3 would have started: one monitor serves the whole replicate.

        Raises:
            RuntimeError: the monitor latched a stop `DIALOG_STOP_FOR` maps to nothing. Two
                modules disagree, and any answer here would be a guess recorded as a fact.
        """
        stop = self._runner.monitor.should_stop()
        if stop is None:
            return None
        mapped = DIALOG_STOP_FOR[stop]
        if mapped is None:
            raise RuntimeError(
                f"the monitor latched {stop.value!r} inside a dialog, which has no dialog stop reason: "
                + "criterion-level early stop fires on a criterion that FAILED as well as on one that passed, "
                + "so recording either as the dialog's outcome would state something the run did not show. "
                + "resolve/checks.py::validate_early_stop refuses to arm a criterion together with "
                + "simulation.enabled; if that refusal is relaxed, DIALOG_STOP_FOR must say what a dialog "
                + "does about it first."
            )
        return mapped

    def _require_a_session_to_resume(self) -> None:
        """A harness that promised resume must have named its session before the next turn.

        Raises:
            RuntimeError: the contract sets ``session_resume`` and no `SessionId` fact arrived.
        """
        if not self._runner.contract.session_resume or self._runner.session is not None:
            return
        raise RuntimeError(
            f"the {self._runner.kind!r} harness declares session_resume and its decoder named no session, "
            + "so the next dialog turn would open a conversation that forgets this one. Emit a SessionId "
            + "fact, or declare session_resume: False on the contract."
        )

    async def _solicit(self, history: Sequence[tuple[str, str]]) -> _Utterance | None:
        """One simulated utterance, timed, or ``None`` when the simulator raised (ruff BLE001) or its
        reply is not a whole message (ADR 0015#cut-reply-ends-dialog)."""
        started = self._clock.now()
        try:
            result = await self._simulator.next_user_message(history)
        except Exception as error:
            logger.exception("the user simulator failed; the dialog ends")
            reason = str(error) if isinstance(error, JudgeInfrastructureError) else f"{type(error).__name__}: {error}"
            self._simulator_failure = truncate_crash_message(f"its call failed: {reason}")
            self._totals.simulator_costs.append(self._simulator_cost(Usage()))
            return None
        completed = self._clock.now()
        usage = _simulator_usage(result.info)
        self._totals.simulator = sum_usage(self._totals.simulator, usage)
        self._totals.simulator_costs.append(self._simulator_cost(usage))
        self._totals.tokens += (result.info.input_tokens or 0) + (result.info.output_tokens or 0)
        if self._simulator.model is not None and (
            result.info.input_tokens is None or result.info.output_tokens is None
        ):
            self._warn_floor()
        self._simulator_failure = _unusable(result)
        if self._simulator_failure is not None:
            logger.error(
                "the user simulator failed: %s; the dialog ends (for a token limit, raise simulation.max_reply_tokens)",
                self._simulator_failure,
            )
            return None
        return _Utterance(
            result=result,
            user=UserStepExtension(
                turn=UNNUMBERED,
                attempt=UNNUMBERED,
                raw_text=result.raw_text,
                started_at=started,
                completed_at=completed,
                generation_ms=elapsed_ms(started, completed),
                simulator=result.info,
            ),
        )

    def _simulator_cost(self, usage: Usage) -> Cost:
        """One simulator call's price. A model call that reported no billed token, or that raised,
        can have spent tokens that nobody measured, so it is ``UNPRICED``; a scripted user costs nothing."""
        if self._simulator.model is not None and not reports_tokens(usage):
            return UNPRICED
        return price_turn(usage, reported_usd=None, models=[self._simulator.model])

    def _warn_floor(self) -> None:
        """Log once per dialog that the token budget read an unmeasured count as 0. It never stops the
        dialog, and a dialog with no budget logs nothing (ADR 0008#dialog-token-budget-floor)."""
        if self._config.max_total_tokens is None or self._totals.floor_warned:
            return
        self._totals.floor_warned = True
        logger.warning(
            "the dialog's token budget read an unmeasured count as 0; the total that max_total_tokens reads is a floor"
        )

    async def _criteria_pass(self) -> bool:
        """Whether every criterion passes now. A grader that raises ends the dialog (ruff BLE001); a
        `HandOverError` ends the agent phase: the next turn could not run as the agent's user."""
        try:
            return bool(await self._grader.check())
        except HandOverError:
            raise
        except Exception:
            logger.exception("the dialog grader failed; the dialog ends")
            self._grader_failed = True
            return False

    def _outcome(
        self, stop: DialogStopReason, *, total_turns: int, attempts: list[AttemptResult], grader_failed: bool = False
    ) -> DialogResult:
        """The one construction of what this dialog produced, whichever exit reached it."""
        return DialogResult(
            attempts=attempts,
            grader_failed=grader_failed,
            simulator_failure=self._simulator_failure,
            dialog=DialogInfo(
                n_trials=self._n_trials,
                trial_index=self._trial_index,
                total_turns=total_turns,
                stop_reason=stop,
                simulator_model=self._simulator.model,
                simulator_usage=self._totals.simulator,
                simulator_failures=self._totals.failures,
                cost=total_cost(self._totals.simulator_costs),
            ),
        )


def _unusable(result: SimulatorResult) -> str | None:
    """Why the agent cannot get this reply, or ``None``. A cut reply that holds the stop token is
    usable: it ends the dialog, and the agent never gets its text."""
    if result.cut is not None and not result.info.stop_requested:
        return f"its reply was cut ({result.cut})"
    return None if result.text else "its reply has no text"


def _agent_tokens(closed: ClosedAttempt) -> int:
    """What the turn burned, for the dialog budget: the two buckets 0.12.7 counted."""
    usage = closed.entry.usage
    return (usage.uncached_input or 0) + (usage.output or 0)


def _simulator_usage(info: SimulatorInfo) -> Usage:
    """One simulator call's spend, in the record's own buckets. Never the agent's."""
    return Usage(
        uncached_input=info.input_tokens,
        output=info.output_tokens,
        cache_creation=info.cache_creation,
        cache_read=info.cache_read,
    )
