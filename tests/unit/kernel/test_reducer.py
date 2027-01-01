"""The scripted-facts suite: every invariant of the reducer, on facts.

Each case is a fact script driven through a ``ScriptedClock``. One object owns the open tools and
the head, so a timing defect has one place to live.
"""

from __future__ import annotations

from datetime import UTC, timedelta
from typing import Any
from unittest import mock

import pytest

from coder_eval.harness.replay import ScriptedClock
from coder_eval.kernel import close
from coder_eval.kernel.attempt_state import EMPTY_TURN_REASON, ModelTrail
from coder_eval.kernel.errors import CRASH_REASON_MAX_CHARS, truncate_crash_message
from coder_eval.kernel.facts import (
    ContextCompacted,
    CostReported,
    Fact,
    FirstOutputSeen,
    GenerationEnded,
    GenerationStarted,
    HarnessApplied,
    HarnessError,
    ModelTurnStarted,
    ProviderRetried,
    Refusal,
    RequestStarted,
    SessionId,
    SubagentStarted,
    TextDelta,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    UsageTotal,
)
from coder_eval.kernel.identities import check_identities
from coder_eval.kernel.pricing import calculate_cost, price_turn
from coder_eval.kernel.reducer import ClosedAttempt, ReducerError, StepAppended
from coder_eval.kernel.timing import at_ms
from coder_eval.schema.inputs.harness_contract import TimingBasis, UsageGranularity
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import ErrorCategory, Outcome, Usage
from coder_eval.schema.records.extension import (
    Applied,
    ProviderRetry,
    SimulatorInfo,
    SystemStepExtension,
    UserStepExtension,
    agent_extension,
    extension_of,
)
from coder_eval.schema.records.steps import COMPACTION_MARKER, CONTEXT_MANAGEMENT_KEY
from tests.unit.kernel.conftest import (
    BASE,
    EPOCH_BASE,
    RaisingSink,
    Recorder,
    generation,
    reducer,
    text_block,
    thinking_block,
    tool_block,
)


class TestBracketAndSinks:
    """The turn's bracket, and what a sink is told about it."""

    def test_the_bracket_is_stamped_from_the_clock(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        clock.advance_ms(500)
        entry = fold.end_turn(Outcome.COMPLETED, error="boom").entry
        assert entry.started_at == BASE
        assert entry.ended_at is not None
        assert entry.duration_ms == pytest.approx(500.0)

    def test_every_step_is_projected_as_it_is_appended(self) -> None:
        recorder = Recorder()
        fold, _ = reducer(sinks=[recorder])
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("hi")))
        fold.end_turn(Outcome.COMPLETED)
        kinds = [type(projection) for projection in recorder.projections]
        assert kinds == [StepAppended, StepAppended, ClosedAttempt]

    def test_a_raising_sink_is_logged_and_does_not_break_the_turn(self) -> None:
        fold, _ = reducer(sinks=[RaisingSink(), Recorder()])
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("hi")))
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.COMPLETED

    def test_no_sinks_is_fine(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("hi")))
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.COMPLETED

    def test_the_projection_is_the_closed_attempt(self) -> None:
        recorder = Recorder()
        fold, _ = reducer(sinks=[recorder])
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        closed = fold.end_turn(Outcome.COMPLETED)
        assert recorder.projections[-1] is closed


class TestTheUserStepThatOpensATurn:
    """What ``begin_turn`` writes for the utterance that opened the turn (arch#dialog)."""

    def test_a_turn_with_no_simulator_carries_the_prompt_alone(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        step = fold.end_turn(Outcome.COMPLETED).steps[0]
        extension = extension_of(step.extra, UserStepExtension)
        assert step.message == "go"
        assert extension is not None
        assert (extension.simulator, extension.raw_text, extension.generation_ms) == (None, None, None)
        assert (extension.turn, extension.attempt) == (1, 1)

    def test_a_dialog_utterance_is_written_whole_under_the_attempt_that_sent_it(self) -> None:
        """The driver knows the simulator; the reducer knows which attempt re-sent it."""
        fold, _ = reducer()
        spoken = UserStepExtension(
            turn=99,
            attempt=99,
            raw_text="all good now <<<DONE>>>",
            started_at=BASE,
            completed_at=BASE + timedelta(milliseconds=250),
            generation_ms=250.0,
            simulator=SimulatorInfo(model="scripted/user", input_tokens=5, output_tokens=7, stop_requested=True),
        )
        fold.begin_turn(3, 2, "all good now", user=spoken)
        fold.apply(ModelTurnStarted())
        step = fold.end_turn(Outcome.COMPLETED).steps[0]
        extension = extension_of(step.extra, UserStepExtension)
        assert extension is not None
        assert (extension.turn, extension.attempt) == (3, 2)
        assert extension.raw_text == "all good now <<<DONE>>>"
        assert extension.generation_ms == 250.0
        assert extension.simulator == spoken.simulator
        assert step.message == "all good now"


class TestEmptyTurn:
    """A completed turn that wrote nothing is never graded as agent behaviour."""

    def test_a_completed_turn_that_wrote_nothing_is_crashed(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        closed = fold.end_turn(Outcome.COMPLETED)
        assert closed.entry.outcome is Outcome.CRASHED
        assert closed.error == EMPTY_TURN_REASON

    @pytest.mark.parametrize(
        "fact",
        [ModelTurnStarted(), TextDelta("a word"), UsageTotal(Usage(output=1)), ToolStarted("c1", "Bash", "Bash")],
        ids=["an-inner-turn", "some-text", "a-usage-total", "a-tool-call"],
    )
    def test_any_write_at_all_is_not_empty(self, fact: object) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(fact)  # type: ignore[arg-type]
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.COMPLETED

    def test_a_requested_stop_is_exempt(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        assert fold.end_turn(Outcome.TOOL_CALL_CAP).entry.outcome is Outcome.TOOL_CALL_CAP

    def test_a_contract_that_exempts_empty_turns_keeps_them_completed(self) -> None:
        """The ``none`` harness answers nothing, on purpose."""
        fold, _ = reducer(empty_turn_exempt=True)
        fold.begin_turn(1, 1, "go")
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.COMPLETED


class TestToolBasis:
    """Who stamps a tool and a window: the kernel's clock, or the harness."""

    @pytest.mark.parametrize(
        "fact",
        [
            GenerationStarted(mark=BASE),
            GenerationEnded(completed_at=BASE, usage_delta=Usage(uncached_input=1, output=1)),
            RequestStarted(mark=BASE),
            FirstOutputSeen(mark=BASE),
            ToolStarted("c1", "Bash", "Bash", started_at=BASE),
            ToolEnded("c1", "success", completed_at=BASE),
            ToolEnded("c1", "success", started_at=BASE),
            ToolEnded("c1", "success", reported_duration_ms=12.0),
        ],
        ids=[
            "mark",
            "completed-at",
            "request-started-at",
            "first-output-at",
            "tool-start",
            "tool-completed",
            "tool-late-start",
            "tool-reported-duration",
        ],
    )
    def test_a_main_thread_stamp_under_turn_clock_raises(self, fact: object) -> None:
        fold, _ = reducer(basis=TimingBasis.TURN_CLOCK)
        fold.begin_turn(1, 1, "go")
        with pytest.raises(TypeError):
            fold.apply(fact)  # type: ignore[arg-type]

    def test_under_cli_epoch_ms_the_harness_stamps(self) -> None:
        """The CLI's stamps and the host's bracket are one wall clock, so the buckets still tile."""
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=EPOCH_BASE))
        fold.apply(generation(text_block("hi"), completed_at=_epoch(200)))
        clock.set_ms(300)
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.generation_ms == pytest.approx(200.0)
        assert entry.timing.head_ms == pytest.approx(0.0)
        assert entry.timing.tail_ms == pytest.approx(100.0)

    def test_under_cli_epoch_ms_a_none_completion_is_a_measured_nothing(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=EPOCH_BASE))
        fold.apply(generation(text_block("hi"), completed_at=None))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.generation_ms is None
        assert entry.timing.head_ms is None

    def test_under_cli_epoch_ms_an_untimed_tool_contributes_no_span(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=None))
        fold.apply(ToolEnded("c1", "success", completed_at=None))
        assert fold.end_turn(Outcome.COMPLETED).entry.timing.tool_ms is None

    def test_a_cli_reported_duration_times_a_call_the_stamps_missed(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=None))
        fold.apply(ToolEnded("c1", "success", completed_at=None, reported_duration_ms=250.0))
        call = views.tool_calls(fold.snapshot())[0]
        assert call.duration_ms == pytest.approx(250.0)

    def test_a_reported_duration_never_overrides_measured_stamps(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=EPOCH_BASE))
        fold.apply(ToolEnded("c1", "success", completed_at=_epoch(40), reported_duration_ms=999.0))
        assert views.tool_calls(fold.snapshot())[0].duration_ms == pytest.approx(40.0)

    def test_a_zero_or_negative_reported_duration_is_not_a_measurement(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=None))
        fold.apply(ToolEnded("c1", "success", completed_at=None, reported_duration_ms=0.0))
        assert views.tool_calls(fold.snapshot())[0].duration_ms is None

    def test_a_late_start_stamp_fills_a_call_opened_without_one(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=None))
        fold.apply(ToolEnded("c1", "success", started_at=EPOCH_BASE, completed_at=_epoch(75)))
        call = views.tool_calls(fold.snapshot())[0]
        assert call.execution_started_at == EPOCH_BASE
        assert call.duration_ms == pytest.approx(75.0)

    def test_a_late_start_stamp_never_replaces_an_existing_one(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=EPOCH_BASE))
        fold.apply(ToolEnded("c1", "success", started_at=_epoch(500), completed_at=_epoch(75)))
        assert views.tool_calls(fold.snapshot())[0].execution_started_at == EPOCH_BASE

    def test_a_completion_before_the_start_is_a_zero_not_a_negative(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=_epoch(100)))
        fold.apply(ToolEnded("c1", "success", completed_at=EPOCH_BASE))
        assert views.tool_calls(fold.snapshot())[0].duration_ms == 0.0

    def test_a_nested_stamp_is_taken_under_either_basis(self) -> None:
        fold, clock = reducer(basis=TimingBasis.TURN_CLOCK)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        clock.advance_ms(10)
        fold.apply(GenerationStarted(mark=BASE, thread="t1"))
        fold.apply(generation(text_block("child"), thread="t1", completed_at=_at(90)))
        fold.apply(ToolEnded("agent-1", "success"))
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.COMPLETED


class TestFirstOutputLatency:
    """The wait from `RequestStarted` to `FirstOutputSeen` that a main-thread step records, or None."""

    def test_measures_latency_across_generations_under_cli_epoch_ms(self) -> None:
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=_epoch(200)))
        fold.apply(RequestStarted(mark=_epoch(50)))
        fold.apply(FirstOutputSeen(mark=_epoch(200)))
        fold.apply(
            generation(
                text_block("one"),
                completed_at=_epoch(500),
            )
        )
        fold.apply(GenerationStarted(mark=_epoch(650)))
        fold.apply(RequestStarted(mark=_epoch(500)))
        fold.apply(FirstOutputSeen(mark=_epoch(650)))
        fold.apply(
            generation(
                text_block("two"),
                completed_at=_epoch(900),
            )
        )
        fold.apply(GenerationStarted(mark=_epoch(950)))
        fold.apply(generation(text_block("three"), completed_at=_epoch(1000)))
        clock.set_ms(1100)
        closed = fold.end_turn(Outcome.COMPLETED)
        assert check_identities(fold.snapshot()) == []
        latencies = [ext.first_output_latency_ms for step in closed.steps if (ext := agent_extension(step)) is not None]
        assert latencies == [pytest.approx(150.0), pytest.approx(150.0), None]

    def test_a_step_with_no_request_is_unmeasured_under_either_basis(self) -> None:
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=_epoch(100)))
        fold.apply(FirstOutputSeen(mark=_epoch(100)))
        fold.apply(generation(text_block("one"), completed_at=_epoch(200)))
        clock.set_ms(300)
        closed = fold.end_turn(Outcome.COMPLETED)
        assert [ext.first_output_latency_ms for ext in _agent_exts(closed)] == [None]

        turn_clock_fold, turn_clock = reducer(basis=TimingBasis.TURN_CLOCK)
        turn_clock_fold.begin_turn(1, 1, "go")
        turn_clock_fold.apply(GenerationStarted())
        turn_clock.advance_ms(50)
        turn_clock_fold.apply(generation(text_block("one")))
        assert [ext.first_output_latency_ms for ext in _agent_exts(turn_clock_fold.end_turn(Outcome.COMPLETED))] == [
            None
        ]

    def test_uses_raw_same_clock_stamps_and_drops_inverted_or_overlong(self) -> None:
        ahead_fold, ahead_clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        ahead_fold.begin_turn(1, 1, "go")
        ahead_fold.apply(GenerationStarted(mark=_epoch(5200)))
        ahead_fold.apply(RequestStarted(mark=_epoch(5050)))
        ahead_fold.apply(FirstOutputSeen(mark=_epoch(5200)))
        ahead_fold.apply(
            generation(
                text_block("ahead"),
                completed_at=_epoch(5300),
            )
        )
        ahead_clock.set_ms(500)
        ahead = ahead_fold.end_turn(Outcome.COMPLETED)
        assert [ext.first_output_latency_ms for ext in _agent_exts(ahead)] == [pytest.approx(150.0)]

        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=_epoch(50)))
        fold.apply(RequestStarted(mark=_epoch(-500)))
        fold.apply(FirstOutputSeen(mark=_epoch(-350)))
        fold.apply(
            generation(
                text_block("behind"),
                completed_at=_epoch(150),
            )
        )
        fold.apply(GenerationStarted(mark=_epoch(150)))
        fold.apply(RequestStarted(mark=_epoch(-500)))
        fold.apply(FirstOutputSeen(mark=_epoch(2000)))
        fold.apply(
            generation(
                text_block("overlong"),
                completed_at=_epoch(300),
            )
        )
        fold.apply(GenerationStarted(mark=_epoch(300)))
        fold.apply(RequestStarted(mark=_epoch(400)))
        fold.apply(FirstOutputSeen(mark=_epoch(350)))
        fold.apply(
            generation(
                text_block("inverted"),
                completed_at=_epoch(450),
            )
        )
        clock.set_ms(500)
        closed = fold.end_turn(Outcome.COMPLETED)
        assert [ext.first_output_latency_ms for ext in _agent_exts(closed)] == [
            pytest.approx(150.0),
            None,
            None,
        ]

    def test_an_absent_request_leaves_latency_none(self) -> None:
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=_epoch(100)))
        fold.apply(generation(text_block("one"), completed_at=_epoch(200)))
        fold.apply(GenerationStarted(mark=_epoch(300)))
        fold.apply(generation(text_block("two"), completed_at=None))
        fold.apply(GenerationStarted(mark=_epoch(400)))
        fold.apply(FirstOutputSeen(mark=_epoch(400)))
        fold.apply(
            generation(
                text_block("three"),
                completed_at=_epoch(500),
            )
        )
        clock.set_ms(600)
        closed = fold.end_turn(Outcome.COMPLETED)
        assert [ext.first_output_latency_ms for ext in _agent_exts(closed)] == [None, None, None]

    def test_subagent_latency_stays_isolated_from_main_thread(self) -> None:
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=_epoch(200)))
        fold.apply(RequestStarted(mark=_epoch(50)))
        fold.apply(FirstOutputSeen(mark=_epoch(200)))
        fold.apply(
            generation(
                text_block("main-1"),
                tool_block("a1", 1),
                completed_at=_epoch(300),
            )
        )
        fold.apply(ToolStarted("a1", "Agent", "Agent", started_at=_epoch(300)))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="a1"))
        fold.apply(GenerationStarted(mark=_epoch(400), thread="t1"))
        fold.apply(
            generation(
                text_block("child-1"),
                completed_at=_epoch(500),
                thread="t1",
            )
        )
        fold.apply(GenerationStarted(mark=_epoch(550), thread="t1"))
        fold.apply(
            generation(
                text_block("child-2"),
                completed_at=_epoch(700),
                thread="t1",
            )
        )
        fold.apply(ToolEnded("a1", "success", completed_at=_epoch(720)))
        fold.apply(GenerationStarted(mark=_epoch(750)))
        fold.apply(RequestStarted(mark=_epoch(300)))
        fold.apply(FirstOutputSeen(mark=_epoch(750)))
        fold.apply(
            generation(
                text_block("main-2"),
                completed_at=_epoch(900),
            )
        )
        clock.set_ms(1000)
        closed = fold.end_turn(Outcome.COMPLETED)
        assert [ext.first_output_latency_ms for ext in _agent_exts(closed)] == [
            pytest.approx(150.0),
            None,
            None,
            pytest.approx(450.0),
        ]

    def test_a_first_output_with_no_stamp_is_not_measured_by_a_later_one(self) -> None:
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=_epoch(100)))
        fold.apply(RequestStarted(mark=_epoch(0)))
        fold.apply(FirstOutputSeen())
        fold.apply(FirstOutputSeen(mark=_epoch(900)))
        fold.apply(generation(text_block("one"), completed_at=_epoch(950)))
        clock.set_ms(1000)
        assert [ext.first_output_latency_ms for ext in _agent_exts(fold.end_turn(Outcome.COMPLETED))] == [None]

    def _waited(self, *facts: Fact | float) -> list[float | None]:
        """Fold ``facts`` under ``TURN_CLOCK``, a number moving the clock, and read each step's latency."""
        fold, clock = reducer(basis=TimingBasis.TURN_CLOCK)
        fold.begin_turn(1, 1, "go")
        for fact in facts:
            if isinstance(fact, int | float):
                clock.advance_ms(fact)
            else:
                fold.apply(fact)
        return [ext.first_output_latency_ms for ext in _agent_exts(fold.end_turn(Outcome.COMPLETED))]

    @pytest.mark.parametrize(
        ("facts", "expected"),
        [
            pytest.param([RequestStarted(), 100, FirstOutputSeen(), 40], [100.0], id="the clock stamps both"),
            pytest.param([RequestStarted(), FirstOutputSeen(), 40], [0.0], id="a measured zero"),
            pytest.param([FirstOutputSeen(), 40], [None], id="no request"),
            pytest.param([RequestStarted(), 100], [None], id="no output"),
            pytest.param([RequestStarted(), 70, RequestStarted(), 30, FirstOutputSeen()], [30.0], id="a later request"),
            pytest.param([RequestStarted(), 10, FirstOutputSeen(), RequestStarted(), 5], [None], id="output forgotten"),
            pytest.param([RequestStarted(), 10, FirstOutputSeen(), 90, FirstOutputSeen()], [10.0], id="first output"),
            pytest.param(
                [RequestStarted(), 10, FirstOutputSeen(), 90, GenerationStarted(), 5, FirstOutputSeen()],
                [105.0],
                id="a broken try and its retry",
            ),
            pytest.param(
                [RequestStarted(), 10, FirstOutputSeen(), 90, GenerationStarted(), 5],
                [None],
                id="a broken try and an answer with no output item",
            ),
        ],
    )
    def test_the_kernel_stamps_the_wait_under_turn_clock(
        self, facts: list[Fact | float], expected: list[float | None]
    ) -> None:
        assert self._waited(*facts, generation(text_block("one"))) == expected

    def test_a_step_takes_its_request_so_the_next_one_has_none(self) -> None:
        one, two = generation(text_block("one")), generation(text_block("two"))
        assert self._waited(RequestStarted(), 10, FirstOutputSeen(), one, 10, two) == [10.0, None]

    def test_a_sub_agent_neither_takes_nor_clears_the_main_request(self) -> None:
        child = [
            GenerationStarted(thread="t1"),
            generation(text_block("child"), thread="t1"),
        ]
        spawn = [ToolStarted("a1", "Agent", "Agent"), SubagentStarted(thread="t1", parent_call_id="a1")]
        main = generation(text_block("main"))
        assert self._waited(*spawn, RequestStarted(), 10, FirstOutputSeen(), *child, main) == [None, 10.0]

    def test_a_request_with_no_generation_does_not_reach_the_next_turn(self) -> None:
        fold, clock = reducer(basis=TimingBasis.TURN_CLOCK)
        fold.begin_turn(1, 1, "go")
        fold.apply(RequestStarted())
        fold.end_turn(Outcome.TIMEOUT)
        fold.begin_turn(1, 2, "go")
        clock.advance_ms(10)
        fold.apply(FirstOutputSeen())
        fold.apply(generation(text_block("two")))
        assert [ext.first_output_latency_ms for ext in _agent_exts(fold.end_turn(Outcome.COMPLETED))] == [None]

    @pytest.mark.parametrize("fact", [RequestStarted(mark=BASE), FirstOutputSeen(mark=BASE)])
    def test_a_harness_stamp_is_refused_under_turn_clock_and_changes_nothing(self, fact: Fact) -> None:
        fold, clock = reducer(basis=TimingBasis.TURN_CLOCK)
        fold.begin_turn(1, 1, "go")
        fold.apply(RequestStarted())
        clock.advance_ms(10)
        with pytest.raises(TypeError, match="mark= is not accepted"):
            fold.apply(fact)
        fold.apply(FirstOutputSeen())
        fold.apply(generation(text_block("one")))
        assert [ext.first_output_latency_ms for ext in _agent_exts(fold.end_turn(Outcome.COMPLETED))] == [10.0]

    def test_a_refused_generation_start_keeps_the_open_first_output(self) -> None:
        fold, clock = reducer(basis=TimingBasis.TURN_CLOCK)
        fold.begin_turn(1, 1, "go")
        fold.apply(RequestStarted())
        clock.advance_ms(10)
        fold.apply(FirstOutputSeen())
        with pytest.raises(TypeError, match="mark= is not accepted"):
            fold.apply(GenerationStarted(mark=BASE))
        fold.apply(generation(text_block("one")))
        assert [ext.first_output_latency_ms for ext in _agent_exts(fold.end_turn(Outcome.COMPLETED))] == [10.0]


def _agent_exts(closed: ClosedAttempt) -> list[Any]:
    return [ext for step in closed.steps if (ext := agent_extension(step)) is not None]


def _at(milliseconds: float):
    from coder_eval.kernel.timing import at_ms

    return at_ms(BASE, milliseconds)


def _epoch(milliseconds: float):
    from coder_eval.kernel.timing import at_ms

    return at_ms(EPOCH_BASE, milliseconds)


class TestTools:
    """Sequence numbers, the orphan sweep, the synthesised call, and the first end winning."""

    def test_sequence_numbers_run_in_open_order(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        for call_id in ("c1", "c2", "c3"):
            fold.apply(ToolStarted(call_id, "Bash", "Bash"))
        for call_id in ("c3", "c1", "c2"):
            fold.apply(ToolEnded(call_id, "success"))
        fold.end_turn(Outcome.COMPLETED)
        calls = views.tool_calls(fold.snapshot())
        assert [call.tool_id for call in calls] == ["c1", "c2", "c3"]
        assert [call.sequence_number for call in calls] == [0, 1, 2]

    def test_an_unresolved_call_keeps_its_start_and_gets_no_completion(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        clock.advance_ms(50)
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        clock.advance_ms(50)
        fold.end_turn(Outcome.COMPLETED)
        call = views.tool_calls(fold.snapshot())[0]
        assert call.execution_started_at is not None
        assert call.execution_completed_at is None
        assert call.duration_ms is None
        assert call.result_status == "unknown"

    def test_the_orphan_sweep_closes_every_open_call(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolStarted("c2", "Read", "Read"))
        fold.end_turn(Outcome.COMPLETED)
        assert {call.result_status for call in views.tool_calls(fold.snapshot())} == {"unknown"}

    def test_a_call_that_only_ends_is_synthesised_as_unknown(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolEnded("ghost", "success", output="ok"))
        fold.end_turn(Outcome.COMPLETED)
        call = views.tool_calls(fold.snapshot())[0]
        assert (call.tool_id, call.tool_name) == ("ghost", "unknown")
        assert call.result_status == "success"

    def test_a_call_that_ended_without_a_start_is_unknown(self) -> None:
        """It keeps the unknown names, the thread its end named and the next sequence number."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(ToolEnded("ghost", "success", thread="t1"))
        assert fold.call_thread("ghost") == "t1"
        ghost = next(call for call in views.tool_calls(fold.snapshot()) if call.tool_id == "ghost")
        assert (ghost.tool_name, ghost.native_name, ghost.sequence_number) == ("unknown", "unknown", 1)

    def test_the_first_end_wins(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success", output="first"))
        fold.apply(ToolEnded("c1", "error", output="second", error="boom"))
        fold.end_turn(Outcome.COMPLETED)
        call = views.tool_calls(fold.snapshot())[0]
        assert (call.result_status, call.result_summary) == ("success", "first")

    def test_an_open_after_a_close_is_ignored(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        fold.apply(ToolStarted("c1", "Read", "Read"))
        fold.end_turn(Outcome.COMPLETED)
        calls = views.tool_calls(fold.snapshot())
        assert len(calls) == 1
        assert calls[0].tool_name == "Bash"

    def test_a_close_refreshes_the_arguments_and_the_result_data(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", args={"command": "ls"}))
        fold.apply(ToolEnded("c1", "success", args={"command": "ls -la"}, result_data={"files": 3}))
        fold.end_turn(Outcome.COMPLETED)
        call = views.tool_calls(fold.snapshot())[0]
        assert call.parameters == {"command": "ls -la"}
        assert call.result_data == {"files": 3}

    def test_the_raw_name_and_the_canonical_one_are_both_kept(self) -> None:
        """The old record stored one name; the new one keeps what the CLI said beside it."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "bash"))
        fold.apply(ToolEnded("c1", "success"))
        fold.end_turn(Outcome.COMPLETED)
        call = views.tool_calls(fold.snapshot())[0]
        assert (call.tool_name, call.native_name) == ("Bash", "bash")

    def test_permission_denied_keeps_its_own_status(self) -> None:
        """The record has the value; the projection is what maps it to the old ``error``."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "permission_denied", error="denied"))
        fold.end_turn(Outcome.COMPLETED)
        assert views.tool_calls(fold.snapshot())[0].result_status == "permission_denied"

    def test_the_assistant_turn_index_is_derived_from_the_blocks(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("first")))
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("second"), tool_block("c1", sequence=1)))
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        fold.end_turn(Outcome.COMPLETED)
        assert views.tool_calls(fold.snapshot())[0].assistant_turn_index == 1

    def test_a_call_no_step_names_lands_on_the_last_agent_step(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("first")))
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("second")))
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        fold.end_turn(Outcome.COMPLETED)
        call = views.tool_calls(fold.snapshot())[0]
        assert call.assistant_turn_index is None
        assert fold.snapshot().steps[-1].tool_calls is not None

    def test_a_turn_with_calls_and_no_generation_gets_one_synthetic_step(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        fold.end_turn(Outcome.COMPLETED)
        steps = fold.snapshot().steps
        assert [step.source for step in steps] == ["user", "agent"]
        assert steps[1].tool_calls is not None
        assert len(steps[1].tool_calls) == 1

    @pytest.mark.parametrize(
        ("refused", "reason"),
        [
            (ToolEnded("c1", "success", completed_at=BASE), "completed_at="),
            (ToolEnded("c1", "success", started_at=BASE), "ToolEnded.started_at"),
            (ToolEnded("c1", "success", reported_duration_ms=5.0), "reported_duration_ms"),
        ],
        ids=["completed_at", "started_at", "reported_duration"],
    )
    def test_a_refused_tool_end_leaves_the_call_open(self, refused: ToolEnded, reason: str) -> None:
        """A refusal must not delete the call: `sweep_orphans` closes it `unknown` instead."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        with pytest.raises(TypeError, match=reason):
            fold.apply(refused)
        fold.end_turn(Outcome.COMPLETED)
        calls = views.tool_calls(fold.snapshot())
        assert [(call.tool_name, call.result_status) for call in calls] == [("Bash", "unknown")]

    def test_a_call_whose_duration_is_refused_stays_open_too(self) -> None:
        """`_duration` raises through `elapsed_ms`; that raise must sit above the pop as well."""
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=EPOCH_BASE))
        with pytest.raises(TypeError, match="one stamp is timezone-aware and the other is naive"):
            fold.apply(ToolEnded("c1", "success", completed_at=_epoch(40).replace(tzinfo=UTC)))
        fold.end_turn(Outcome.COMPLETED)
        calls = views.tool_calls(fold.snapshot())
        assert [(call.tool_name, call.result_status) for call in calls] == [("Bash", "unknown")]


class TestTheRetryGuardCount:
    """``tool_calls`` is every call the attempt started, whatever became of it."""

    def test_tool_calls_counts_an_open_call(self) -> None:
        fold, _ = reducer(model="claude-haiku-4-5")
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        assert fold.tool_calls == 1

    def test_tool_calls_counts_a_sub_agent_call(self) -> None:
        fold, _ = reducer(model="claude-haiku-4-5")
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(ToolStarted("c1", "Bash", "Bash", thread="t1"))
        fold.apply(ToolEnded("c1", "success", thread="t1"))
        assert fold.tool_calls == 2

    def test_tool_calls_counts_an_end_without_a_start_once(self) -> None:
        fold, _ = reducer(model="claude-haiku-4-5")
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolEnded("ghost", "unknown"))
        assert fold.tool_calls == 1

    def test_a_repeated_end_does_not_count_twice(self) -> None:
        fold, _ = reducer(model="claude-haiku-4-5")
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        fold.apply(ToolEnded("c1", "error"))
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        assert fold.tool_calls == 1


class TestTheModelTrail:
    """Which model prices a turn, and which model the record names."""

    def test_the_start_holds_the_first_model_named_and_the_last_holds_the_latest(self) -> None:
        trail = ModelTrail()
        for model in ("a-first-model", None, "a-second-model"):
            trail.note(model)
        assert trail.ranked("what-was-asked-for") == ("what-was-asked-for", "a-first-model", "a-second-model")

    def test_a_trail_that_names_nothing_reports_what_was_asked_for(self) -> None:
        assert ModelTrail().reported("what-was-asked-for") == "what-was-asked-for"

    def test_the_start_model_prices_the_turn_and_the_last_model_names_it(self) -> None:
        fold, _ = reducer(model=None)
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted(turn_id="t1", model="claude-haiku-4-5"))
        fold.apply(ModelTurnStarted(turn_id="t2", model="claude-opus-4-1"))
        fold.apply(generation(uncached_input=1000, output=500))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        haiku = price_turn(entry.usage, reported_usd=None, models=(None, "claude-haiku-4-5", None))
        assert entry.model == "claude-opus-4-1"
        assert entry.cost.usd == pytest.approx(haiku.usd)

    def test_an_applied_model_prices_a_turn_no_other_fact_names(self) -> None:
        fold, _ = reducer(model=None)
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessApplied(Applied(model="gpt-5.5")))
        fold.apply(ModelTurnStarted(turn_id="t1"))
        fold.apply(generation(uncached_input=1000, output=500))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.model == "gpt-5.5"
        assert entry.cost is not None
        assert entry.cost.source == "rate_card"
        assert entry.cost.usd == pytest.approx(calculate_cost("gpt-5.5", 1000, 500))

    def test_a_turn_that_crashes_after_the_applied_model_names_it(self) -> None:
        fold, _ = reducer(model="claude-haiku-4-5")
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessApplied(Applied(model="us.anthropic.claude-haiku-4-5-20251001-v1:0")))
        fold.apply(HarnessError(kind=ErrorCategory.AGENT_CRASH, message="auth failed"))
        entry = fold.end_turn(Outcome.CRASHED).entry
        assert entry.model == "us.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_the_applied_model_names_a_turn_and_its_steps_and_the_requested_model_prices_it(self) -> None:
        fold, _ = reducer(model="claude-haiku-4-5")
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessApplied(Applied(model="claude-haiku-4-5-20251001")))
        fold.apply(ModelTurnStarted(turn_id="t1"))
        fold.apply(generation(uncached_input=1000, output=500))
        closed = fold.end_turn(Outcome.COMPLETED)
        assert closed.entry.model == "claude-haiku-4-5-20251001"
        assert [step.model_name for step in closed.steps if step.source == "agent"] == ["claude-haiku-4-5-20251001"]
        assert closed.entry.cost is not None
        assert closed.entry.cost.usd == pytest.approx(calculate_cost("claude-haiku-4-5", 1000, 500))

    def test_an_applied_value_with_no_model_leaves_the_trail(self) -> None:
        fold, _ = reducer(model=None)
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted(turn_id="t1", model="claude-haiku-4-5"))
        fold.apply(ModelTurnStarted(turn_id="t2", model="claude-opus-4-1"))
        fold.apply(HarnessApplied(Applied(skills_listed=["a-skill"])))
        fold.apply(generation(uncached_input=1000, output=500))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.model == "claude-opus-4-1"
        assert entry.cost is not None
        assert entry.cost.usd == pytest.approx(calculate_cost("claude-haiku-4-5", 1000, 500))


class TestInnerTurns:
    """What counts as a model turn, and what a fact before ``begin_turn`` does."""

    def test_a_main_thread_turn_counts(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.apply(ModelTurnStarted())
        assert fold.inner_turns == 2

    def test_a_nested_turn_does_not_count(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(ModelTurnStarted(thread="t1"))
        assert fold.inner_turns == 0

    def test_a_nested_turn_sets_no_model(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(ModelTurnStarted(model="a-child-model", thread="t1"))
        fold.apply(ModelTurnStarted(model="the-main-model"))
        fold.apply(ToolEnded("agent-1", "success"))
        assert fold.end_turn(Outcome.COMPLETED).entry.model == "the-main-model"

    def test_a_fact_before_begin_turn_raises(self) -> None:
        fold, _ = reducer()
        with pytest.raises(ReducerError, match="no turn is open"):
            fold.apply(ModelTurnStarted())

    def test_begin_turn_while_a_turn_is_open_raises(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        with pytest.raises(ReducerError, match="still open"):
            fold.begin_turn(2, 1, "again")

    def test_a_raise_from_the_close_pipeline_still_closes_the_attempt(self) -> None:
        """A wedged attempt would cost the runner the replicate, not the turn."""
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=EPOCH_BASE))
        fold.apply(generation(completed_at=_epoch(200)))
        # Both tool stamps aware, so `_duration` measures them and the fact is accepted; the
        # naive generation window only meets them inside `apply_net_generation`.
        fold.apply(ToolStarted("c1", "Bash", "Bash", started_at=_epoch(50).replace(tzinfo=UTC)))
        fold.apply(ToolEnded("c1", "success", completed_at=_epoch(120).replace(tzinfo=UTC)))
        clock.set_ms(300)
        with pytest.raises(TypeError, match="one stamp is timezone-aware and the other is naive"):
            fold.end_turn(Outcome.COMPLETED)
        assert fold.turn_open is False
        fold.begin_turn(2, 1, "next")
        fold.apply(generation(completed_at=_epoch(500)))
        assert fold.end_turn(Outcome.COMPLETED).entry.turn == 2, "the rejected entry was dropped, not kept"

    def test_a_raise_from_sweep_orphans_still_closes_the_attempt(self) -> None:
        """The first statement under the guard: a raise there must not skip the close either."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        with (
            mock.patch.object(close, "sweep_orphans", side_effect=TypeError("swept badly")),
            pytest.raises(TypeError, match="swept badly"),
        ):
            fold.end_turn(Outcome.COMPLETED)
        assert fold.turn_open is False
        fold.begin_turn(2, 1, "next")

    def test_a_fact_naming_an_unregistered_thread_raises(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        with pytest.raises(ReducerError, match="no SubagentStarted registered"):
            fold.apply(ModelTurnStarted(thread="ghost"))

    def test_the_counters_reset_between_attempts(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.end_turn(Outcome.COMPLETED)
        fold.begin_turn(1, 2, "again")
        assert fold.inner_turns == 0


class TestARefusedGenerationChangesNothing:
    """A fact the basis rejects must not be priced, stepped or counted as having written."""

    def _refused(self):
        """A total, then a generation whose stamp ``TURN_CLOCK`` refuses."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(UsageTotal(Usage(uncached_input=100, output=50)))
        refused = generation(uncached_input=9, output=7, completed_at=BASE)
        return fold, refused

    def test_a_refused_generation_is_not_priced(self) -> None:
        """The total must come FIRST: the mutation is guarded by ``usage_total is not None``,
        so without one the bug is invisible and this test would pass on the unfixed code."""
        fold, refused = self._refused()
        with pytest.raises(TypeError, match="completed_at= is not accepted"):
            fold.apply(refused)
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.usage.uncached_input, entry.usage.output) == (100, 50)

    def test_a_refused_generation_appends_no_step(self) -> None:
        fold, refused = self._refused()
        with pytest.raises(TypeError):
            fold.apply(refused)
        assert [step.source for step in fold.end_turn(Outcome.COMPLETED).steps] == ["user"]

    def test_a_refused_generation_does_not_mark_the_attempt_as_having_written(self) -> None:
        """Otherwise a turn that produced nothing but a rejected fact would count as a real one."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        with pytest.raises(TypeError):
            fold.apply(generation(completed_at=BASE))
        closed = fold.end_turn(Outcome.COMPLETED)
        assert closed.entry.outcome is Outcome.CRASHED
        assert closed.error == EMPTY_TURN_REASON

    def test_an_accepted_generation_after_a_refused_one_still_counts(self) -> None:
        """The refusal leaves no residue: the next delta books against the total as it should."""
        fold, refused = self._refused()
        with pytest.raises(TypeError):
            fold.apply(refused)
        fold.apply(generation(uncached_input=9, output=7))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.usage.uncached_input, entry.usage.output) == (109, 57)


class TestGenerations:
    """The window per step, the unmeasured generation, and how blocks reach the step."""

    def test_each_generation_gets_a_measured_window(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        clock.advance_ms(120)
        fold.apply(generation(text_block("one")))
        clock.advance_ms(30)
        fold.apply(GenerationStarted())
        clock.advance_ms(80)
        fold.apply(generation(text_block("two")))
        fold.end_turn(Outcome.COMPLETED)
        durations = [_agent(step).generation_ms for step in fold.snapshot().steps if step.source == "agent"]
        assert durations == [pytest.approx(120.0), pytest.approx(110.0)], "the second window tiles from the first close"

    def test_a_generation_with_no_open_window_is_unmeasured_but_still_stamped(self) -> None:
        """We know when it arrived and not how long it took, so the bounds are equal, not absent."""
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        clock.advance_ms(40)
        fold.apply(generation(text_block("out of nowhere")))
        fold.end_turn(Outcome.COMPLETED)
        extension = _agent(fold.snapshot().steps[1])
        assert extension.generation_ms is None
        assert extension.started_at == extension.completed_at
        assert extension.started_at is not None

    def test_a_generation_nothing_stamped_at_all_has_no_bounds(self) -> None:
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(generation(text_block("no stamp anywhere"), completed_at=None))
        fold.end_turn(Outcome.COMPLETED)
        extension = _agent(fold.snapshot().steps[1])
        assert (extension.started_at, extension.completed_at, extension.generation_ms) == (None, None, None)

    def test_a_text_block_becomes_a_content_part(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("hello"), text_block("world", sequence=1)))
        fold.end_turn(Outcome.COMPLETED)
        step = fold.snapshot().steps[1]
        assert [part.text for part in step.message] == ["hello", "world"]

    def test_a_thinking_block_keeps_its_text_and_its_signature(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(thinking_block("let me see", signature="sig-1"), text_block("done", sequence=1)))
        fold.end_turn(Outcome.COMPLETED)
        step = fold.snapshot().steps[1]
        assert step.reasoning_content == "let me see"
        blocks = _agent(step).blocks
        assert blocks[0].content == "let me see"
        assert blocks[0].signature == "sig-1"

    def test_the_blocks_keep_their_emission_order(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), tool_block("c1", 1), text_block("b", 2)))
        fold.end_turn(Outcome.COMPLETED)
        assert [block.kind for block in _agent(fold.snapshot().steps[1]).blocks] == ["text", "tool_use", "text"]

    def test_the_step_carries_the_generations_own_delta(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), uncached_input=7, output=3, cache_read=11))
        fold.end_turn(Outcome.COMPLETED)
        usage = _agent(fold.snapshot().steps[1]).usage
        assert (usage.uncached_input, usage.output, usage.cache_read) == (7, 3, 11)


class TestThreads:
    """A sub-agent is a flat step with a thread, and its tools stay out of the main buckets."""

    def test_a_nested_step_carries_its_thread_and_its_parent_call(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(GenerationStarted(thread="t1"))
        clock.advance_ms(60)
        fold.apply(generation(text_block("child"), thread="t1"))
        fold.apply(ToolEnded("agent-1", "success"))
        fold.end_turn(Outcome.COMPLETED)
        extension = _agent(fold.snapshot().steps[1])
        assert (extension.thread_id, extension.parent_tool_call_id) == ("t1", "agent-1")

    def test_a_sub_agent_tool_is_not_in_the_main_thread_union(self) -> None:
        """The call that spawned the thread already covers the child's whole run."""
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        clock.advance_ms(100)
        fold.apply(generation(text_block("spawning"), tool_block("agent-1", 1)))
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(ToolStarted("child-1", "Bash", "Bash", thread="t1"))
        clock.advance_ms(400)
        fold.apply(ToolEnded("child-1", "success"))
        clock.advance_ms(100)
        fold.apply(ToolEnded("agent-1", "success"))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.tool_ms == pytest.approx(500.0), "the parent call only, not the child's 400 ms"

    def test_a_sub_agent_generation_keeps_its_raw_duration(self) -> None:
        """Its own tools are not in the main span set, so nothing is subtracted from it."""
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(GenerationStarted(thread="t1"))
        clock.advance_ms(300)
        fold.apply(generation(text_block("child"), thread="t1"))
        fold.apply(ToolEnded("agent-1", "success"))
        fold.end_turn(Outcome.COMPLETED)
        nested = [step for step in fold.snapshot().steps if _agent(step) and _agent(step).thread_id == "t1"]
        assert _agent(nested[0]).generation_ms == pytest.approx(300.0)

    def test_a_sub_agent_generation_does_not_move_the_bracket(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        clock.advance_ms(100)
        fold.apply(generation(text_block("main"), tool_block("agent-1", 1)))
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(GenerationStarted(thread="t1"))
        clock.advance_ms(200)
        fold.apply(generation(text_block("child"), thread="t1"))
        fold.apply(ToolEnded("agent-1", "success"))
        clock.advance_ms(50)
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.head_ms == pytest.approx(0.0)
        assert entry.timing.generation_ms == pytest.approx(100.0), "the main thread's window alone"


class TestCompaction:
    """A compaction is a system step where it happened, and no count of the agent's moves."""

    @staticmethod
    def _two_generations(*between: ContextCompacted) -> Trajectory:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("one"), tool_block("c1", 1)))
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        for fact in between:
            fold.apply(fact)
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("two")))
        fold.end_turn(Outcome.COMPLETED)
        return fold.snapshot()

    def test_a_compaction_between_two_generations_is_a_system_step_in_place(self) -> None:
        trajectory = self._two_generations(ContextCompacted(trigger="auto", pre_tokens=900, post_tokens=40))
        plain = self._two_generations()
        step = trajectory.steps[2]
        assert [found.source for found in trajectory.steps] == ["user", "agent", "system", "agent"]
        assert step.extra is not None
        assert step.extra[CONTEXT_MANAGEMENT_KEY] == COMPACTION_MARKER
        assert extension_of(step.extra, SystemStepExtension) == SystemStepExtension(
            turn=1, trigger="auto", pre_tokens=900, post_tokens=40
        )
        assert len(views.agent_steps(trajectory)) == len(views.agent_steps(plain)) == 2
        assert views.tool_calls(trajectory) == views.tool_calls(plain)
        entries = views.turn_entries(trajectory)
        assert views.visible_turn_count(views.tool_calls(trajectory), entries) == views.visible_turn_count(
            views.tool_calls(plain), views.turn_entries(plain)
        )
        assert entries == views.turn_entries(plain), "the entry counts no compaction"
        assert trajectory.final_metrics is not None
        assert trajectory.final_metrics.total_steps == 4

    def test_a_turn_whose_only_output_is_a_compaction_wrote_nothing(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "/compact")
        fold.apply(ContextCompacted(trigger="manual"))
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.CRASHED

    def test_a_compaction_carries_its_turn_and_attempt(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(2, 2, "/compact")
        fold.apply(ContextCompacted())
        fold.end_turn(Outcome.COMPLETED)
        (step,) = [step for step in fold.snapshot().steps if step.source == "system"]
        assert extension_of(step.extra, SystemStepExtension) == SystemStepExtension(turn=2, attempt=2)

    def test_a_sub_agent_compaction_carries_its_thread(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(ContextCompacted(thread="t1"))
        fold.apply(ModelTurnStarted())
        fold.end_turn(Outcome.COMPLETED)
        systems = [
            extension_of(step.extra, SystemStepExtension) for step in fold.snapshot().steps if step.source == "system"
        ]
        assert systems == [SystemStepExtension(turn=1, thread_id="t1")]

    def test_a_compaction_on_an_unregistered_thread_raises(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        with pytest.raises(ReducerError, match="no SubagentStarted registered"):
            fold.apply(ContextCompacted(thread="t1"))


def _agent(step):
    from coder_eval.schema.records.extension import agent_extension

    return agent_extension(step)


class TestTokens:
    """The turn's total, the residual, and the delta a contract promised."""

    def test_the_total_defaults_to_the_sum_of_the_deltas(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), uncached_input=10, output=4))
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("b"), uncached_input=20, output=6))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.usage.uncached_input, entry.usage.output) == (30, 10)
        assert entry.reconciliation is None

    def test_a_positive_residual_books_what_the_stream_never_surfaced(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), uncached_input=10, output=4))
        fold.apply(UsageTotal(Usage(uncached_input=100, output=4)))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.reconciliation is not None
        assert entry.reconciliation.uncached_input == 90
        assert "billed but never surfaced" in entry.reconciliation.note

    def test_a_negative_residual_gets_the_other_note(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), uncached_input=100, output=4))
        fold.apply(UsageTotal(Usage(uncached_input=10, output=4)))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.reconciliation is not None
        assert entry.reconciliation.uncached_input == -90
        assert "over-reports" in entry.reconciliation.note

    def test_a_bucket_the_total_never_reported_falls_back_to_the_steps(self) -> None:
        """A silent total does not un-measure what the steps reported."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), uncached_input=10, output=4, cache_read=7))
        fold.apply(UsageTotal(Usage(uncached_input=10, output=4)))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.usage.cache_read == 7
        assert entry.reconciliation is None, "every bucket now agrees with its parts"

    def test_a_total_that_names_a_bucket_still_wins_over_the_steps(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), uncached_input=10, output=4, cache_read=7))
        fold.apply(UsageTotal(Usage(uncached_input=90, output=4, cache_read=7)))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.usage.uncached_input == 90
        assert entry.reconciliation is not None
        assert entry.reconciliation.uncached_input == 80

    def test_a_total_that_names_nothing_is_not_a_write(self) -> None:
        """An all-absent usage reads as no usage at all."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(UsageTotal(Usage()))
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.CRASHED

    def test_sub_agent_usage_counts_in_the_total_and_the_residual(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(GenerationStarted(thread="t1"))
        fold.apply(generation(text_block("child"), thread="t1", uncached_input=5, output=2))
        fold.apply(ToolEnded("agent-1", "success"))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.usage.uncached_input, entry.usage.output) == (5, 2)

    def test_a_granularity_the_contract_promised_must_be_delivered(self) -> None:
        fold, _ = reducer(granularity=UsageGranularity.STEP)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        with pytest.raises(ReducerError, match="reports usage per step"):
            fold.apply(generation(text_block("a"), output=None))

    def test_a_flushed_generation_that_names_no_bucket_is_unmeasured_rather_than_refused(self) -> None:
        """What `finish` flushes after the stream ended has no budget left to enforce (R04)."""
        fold, _ = reducer(granularity=UsageGranularity.GENERATION)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply_closing(generation(text_block("a"), output=None, uncached_input=None))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.usage.uncached_input, entry.usage.output) == (None, None)

    @pytest.mark.parametrize("granularity", [UsageGranularity.GENERATION, UsageGranularity.STEP])
    def test_a_generation_that_names_no_bucket_while_the_turn_runs_is_still_refused(
        self, granularity: UsageGranularity
    ) -> None:
        """A harness that stopped reporting mid-turn crashes the turn: `require_token_telemetry`."""
        fold, _ = reducer(granularity=granularity)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        with pytest.raises(ReducerError, match=f"reports usage per {granularity.value}"):
            fold.apply(generation(text_block("a"), output=None, uncached_input=None))

    def test_a_flushed_delta_that_names_one_bucket_and_not_the_one_a_budget_reads_is_refused(self) -> None:
        """Half a measurement is the shape a decoder that stopped reading a bucket makes."""
        fold, _ = reducer(granularity=UsageGranularity.GENERATION)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        with pytest.raises(ReducerError, match="reports usage per generation"):
            fold.apply_closing(generation(text_block("a"), output=None, uncached_input=None, cache_read=0))

    def test_a_flushed_delta_that_names_only_reasoning_is_refused(self) -> None:
        """`reasoning` counts as a bucket named, so reasoning alone is a PARTIAL delta, not an absent one."""
        fold, _ = reducer(granularity=UsageGranularity.GENERATION)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        with pytest.raises(ReducerError, match="reports usage per generation"):
            fold.apply_closing(GenerationEnded(blocks=(text_block("a"),), usage_delta=Usage(reasoning=3)))

    @pytest.mark.parametrize(("turn", "attempt"), [(1, 2), (2, 1)])
    def test_the_closing_acceptance_ends_with_the_attempt_that_flushed(self, turn: int, attempt: int) -> None:
        """A retry or the next turn is mid-stream again: a delta naming no bucket there still crashes it."""
        fold, _ = reducer(granularity=UsageGranularity.GENERATION)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply_closing(generation(text_block("a"), output=None, uncached_input=None))
        fold.end_turn(Outcome.COMPLETED)
        fold.begin_turn(turn, attempt, "again")
        fold.apply(GenerationStarted())
        with pytest.raises(ReducerError, match="reports usage per generation"):
            fold.apply(generation(text_block("b"), output=None, uncached_input=None))

    def test_a_turn_granularity_contract_may_send_an_empty_delta(self) -> None:
        fold, _ = reducer(granularity=UsageGranularity.TURN)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), output=None, uncached_input=None))
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.COMPLETED

    def test_a_nested_delta_is_never_held_to_the_granularity(self) -> None:
        fold, _ = reducer(granularity=UsageGranularity.STEP)
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(GenerationStarted(thread="t1"))
        fold.apply(generation(text_block("child"), thread="t1", output=None, uncached_input=None))
        fold.apply(ToolEnded("agent-1", "success"))
        assert fold.end_turn(Outcome.COMPLETED).entry.outcome is Outcome.COMPLETED

    def test_a_measured_zero_never_coalesces_to_absent(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), uncached_input=0, output=0))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.usage.uncached_input, entry.usage.output) == (0, 0)


class TestTheEnd:
    """What the entry says once the turn is over, and what happens after."""

    @pytest.mark.parametrize("skew", [0, 10, 5_000])
    def test_a_container_clock_ahead_of_the_host_still_closes_the_turn(self, skew: int) -> None:
        """A CLI stamp outside the host's bracket is clipped into it (arch#values-records), so the four
        buckets sum to the turn; without skew nothing moves."""
        fold, clock = reducer(basis=TimingBasis.CLI_EPOCH_MS)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=at_ms(EPOCH_BASE, 50 + skew)))
        fold.apply(generation(text_block("hi"), completed_at=at_ms(EPOCH_BASE, 200 + skew)))
        clock.set_ms(205)
        closed = fold.end_turn(Outcome.COMPLETED)
        timing = closed.entry.timing
        assert closed.entry.outcome is Outcome.COMPLETED
        assert sum(
            value or 0.0 for value in (timing.head_ms, timing.generation_ms, timing.tool_ms, timing.tail_ms)
        ) == pytest.approx(205.0)
        if skew == 0:
            assert (timing.head_ms, timing.generation_ms, timing.tail_ms) == (50.0, 150.0, 5.0)

    def test_a_rejected_turn_still_closes_its_attempt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A turn whose arithmetic fails costs that turn, not the whole replicate.

        Nothing of the rejected attempt reaches the trajectory, but the attempt does close: the
        runner has to be able to record it crashed and to begin the turn after it.
        """
        clock = ScriptedClock(EPOCH_BASE)
        fold, _ = reducer(basis=TimingBasis.CLI_EPOCH_MS, clock=clock)
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted(mark=EPOCH_BASE))
        fold.apply(generation(completed_at=EPOCH_BASE + timedelta(milliseconds=40)))
        clock.advance_ms(50)
        real = close.decompose_turn

        def off_by_a_second(**kwargs: Any) -> tuple[float | None, float | None]:
            head, tail = real(**kwargs)
            return (head or 0.0) + 1000.0, tail

        monkeypatch.setattr(close, "decompose_turn", off_by_a_second)
        with pytest.raises(ReducerError, match="does not close its own arithmetic"):
            fold.end_turn(Outcome.COMPLETED)
        assert not fold.turn_open
        fold.begin_turn(2, 1, "next")
        assert views.turn_entries(fold.snapshot()) == [], "the rejected turn reached no record"

    def test_a_tool_end_on_an_unregistered_thread_raises(self) -> None:
        """The same rule a tool START gets: an unknown thread is the reducer's own bookkeeping.

        Accepting it filed the call as a sub-agent's, which drops it from the tool bucket, from
        the resolved-call count and from the cap, all in silence.
        """
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        with pytest.raises(ReducerError):
            fold.apply(ToolEnded("zz", "success", thread="never-registered"))

    def test_a_crashed_turn_keeps_the_full_error_and_the_truncated_one(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        long = "word " * 100
        closed = fold.end_turn(Outcome.CRASHED, error=long)
        assert closed.error == long
        assert closed.entry.error is not None
        assert len(closed.entry.error) == 201

    def test_a_harness_error_fact_supplies_the_failure_and_its_kind(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessError(kind=ErrorCategory.AGENT_RATE_LIMIT, message="slow down"))
        decoded = fold.harness_error
        assert decoded is not None
        assert decoded.kind is ErrorCategory.AGENT_RATE_LIMIT
        closed = fold.end_turn(Outcome.CRASHED)
        assert closed.error == "slow down"
        assert closed.error_request_id is None

    def test_the_fact_s_request_id_reaches_the_closed_attempt(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessError(kind=ErrorCategory.AGENT_BILLING_ERROR, message="no credit", request_id="req_1"))
        assert fold.end_turn(Outcome.CRASHED).error_request_id == "req_1"

    def test_the_last_fact_s_request_id_wins_even_when_it_has_none(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessError(kind=ErrorCategory.AGENT_BILLING_ERROR, message="no credit", request_id="req_1"))
        fold.apply(HarnessError(kind=ErrorCategory.AGENT_CRASH, message="then this"))
        assert fold.end_turn(Outcome.CRASHED).error_request_id is None

    def test_harness_error_survives_a_later_refusal(self) -> None:
        """A refusal names the turn's error; the decoded error stays what the runner's verdict reads."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.apply(HarnessError(kind=ErrorCategory.AGENT_RATE_LIMIT, message="slow down"))
        fold.apply(Refusal("policy"))
        decoded = fold.harness_error
        assert decoded is not None
        assert (decoded.message, decoded.kind) == ("slow down", ErrorCategory.AGENT_RATE_LIMIT)
        assert fold.end_turn(Outcome.CRASHED).error == "policy"
        assert fold.harness_error is None, "nothing is open after the close"

    def test_an_explicit_error_wins_over_the_fact(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessError(kind=ErrorCategory.AGENT_CRASH, message="from the stream"))
        assert fold.end_turn(Outcome.CRASHED, error="from the runner").error == "from the runner"

    def test_the_final_reply_is_the_text_after_the_last_tool_call(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("before"), tool_block("c1", 1), text_block("after", 2)))
        assert fold.end_turn(Outcome.COMPLETED).entry.final_reply == "after"

    def test_the_final_reply_is_the_whole_text_when_no_tool_was_called(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("all of it")))
        assert fold.end_turn(Outcome.COMPLETED).entry.final_reply == "all of it"

    def test_the_final_reply_is_none_when_the_last_step_ends_on_a_tool(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("thinking"), tool_block("c1", 1)))
        assert fold.end_turn(Outcome.COMPLETED).entry.final_reply is None

    def test_the_final_reply_comes_from_the_last_main_thread_step(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("first")))
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("last")))
        assert fold.end_turn(Outcome.COMPLETED).entry.final_reply == "last"

    def test_the_harness_own_counts_win_when_it_gave_them(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.apply(TurnEnded(harness_reported_turns=9, assistant_turns=7))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.harness_reported_turns, entry.assistant_turns) == (9, 7)

    def test_without_them_the_reducer_counts(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.apply(ModelTurnStarted())
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.harness_reported_turns, entry.assistant_turns) == (2, 2)

    def test_the_end_is_idempotent(self) -> None:
        recorder = Recorder()
        fold, _ = reducer(sinks=[recorder])
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        first = fold.end_turn(Outcome.COMPLETED)
        assert first is fold.end_turn(Outcome.COMPLETED)
        assert sum(isinstance(p, ClosedAttempt) for p in recorder.projections) == 1

    def test_a_fact_after_the_end_raises(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.end_turn(Outcome.COMPLETED)
        with pytest.raises(ReducerError, match="no turn is open"):
            fold.apply(ModelTurnStarted())

    def test_a_refusal_completes_the_turn_and_says_it_errored(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("I will not")))
        fold.apply(Refusal("policy"))
        closed = fold.end_turn(Outcome.COMPLETED)
        assert closed.entry.outcome is Outcome.COMPLETED
        assert closed.entry.is_error is True
        assert closed.entry.stop_reason == "refusal"

    def test_a_retried_request_lands_on_the_entry_stamped_with_the_clock(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        clock.advance_ms(250)
        retry = ProviderRetry(kind=ErrorCategory.AGENT_CRASH, code="overloaded", message="try again", http_status=529)
        fold.apply(ProviderRetried(retry))
        closed = fold.end_turn(Outcome.COMPLETED)
        assert closed.entry.provider_retries == [retry.model_copy(update={"at": BASE + timedelta(milliseconds=250)})]

    def test_retried_requests_keep_their_order_and_their_own_stamps(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.apply(ProviderRetried(ProviderRetry(kind=ErrorCategory.AGENT_CRASH, message="retry 1", http_status=503)))
        clock.advance_ms(100)
        fold.apply(ProviderRetried(ProviderRetry(kind=ErrorCategory.AGENT_RATE_LIMIT, message="retry 2")))
        retries = fold.end_turn(Outcome.COMPLETED).entry.provider_retries
        assert [(r.message, r.at) for r in retries] == [
            ("retry 1", BASE),
            ("retry 2", BASE + timedelta(milliseconds=100)),
        ]

    def test_a_retried_request_keeps_a_capped_message(self) -> None:
        """A vendor's text can be a whole HTML page; the entry keeps what a crash reason keeps."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        long = "x" * (CRASH_REASON_MAX_CHARS + 50)
        fold.apply(ProviderRetried(ProviderRetry(kind=ErrorCategory.AGENT_CRASH, message=long)))
        [kept] = fold.end_turn(Outcome.COMPLETED).entry.provider_retries
        assert kept.message == truncate_crash_message(long)

    def test_a_retried_request_is_not_the_turn_s_error(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.apply(
            ProviderRetried(ProviderRetry(kind=ErrorCategory.AGENT_CRASH, message="stream cut", http_status=503))
        )
        assert fold.harness_error is None
        closed = fold.end_turn(Outcome.COMPLETED)
        assert (closed.entry.outcome, closed.entry.error) == (Outcome.COMPLETED, None)

    def test_a_new_attempt_starts_with_no_retried_request(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        fold.apply(ProviderRetried(ProviderRetry(kind=ErrorCategory.AGENT_CRASH, message="once")))
        fold.end_turn(Outcome.CRASHED, error="gone")
        fold.begin_turn(1, 2, "go")
        fold.apply(ModelTurnStarted())
        assert fold.end_turn(Outcome.COMPLETED).entry.provider_retries == []

    def test_the_duration_is_exactly_the_bracket(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        clock.advance_ms(1234.5)
        assert fold.end_turn(Outcome.COMPLETED).entry.duration_ms == pytest.approx(1234.5)

    def test_the_session_id_and_the_applied_values_reach_the_trajectory(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(SessionId("ses_1"))
        fold.apply(HarnessApplied(Applied(model="the-model")))
        fold.apply(HarnessApplied(Applied(skills_listed=["a-skill"])))
        fold.end_turn(Outcome.COMPLETED, error="stop")
        trajectory = fold.snapshot()
        extension = views.trajectory_extension(trajectory)
        assert trajectory.session_id == "ses_1"
        assert extension is not None
        assert extension.applied.model == "the-model"
        assert extension.applied.skills_listed == ["a-skill"], "a later report refines, never erases"

    def test_an_applied_report_with_every_field_absent_changes_nothing(self) -> None:
        """The merge is per field, so a report that says nothing cannot erase what one said."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(HarnessApplied(Applied(model="the-model")))
        fold.apply(HarnessApplied(Applied()))
        fold.end_turn(Outcome.COMPLETED, error="stop")
        extension = views.trajectory_extension(fold.snapshot())
        assert extension is not None
        assert extension.applied.model == "the-model"

    def test_a_cost_the_harness_reported_prices_the_turn(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a")))
        fold.apply(CostReported(0.42))
        cost = fold.end_turn(Outcome.COMPLETED).entry.cost
        assert cost is not None
        assert (cost.usd, cost.source) == (0.42, "native")

    def test_snapshot_before_any_turn_raises(self) -> None:
        fold, _ = reducer()
        with pytest.raises(ReducerError, match="before the first begin_turn"):
            fold.snapshot()

    def test_snapshot_mid_turn_shows_the_steps_so_far_and_no_entry(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a")))
        trajectory = fold.snapshot()
        extension = views.trajectory_extension(trajectory)
        assert [step.source for step in trajectory.steps] == ["user", "agent"]
        assert extension is not None
        assert extension.turns == []

    def test_a_resolved_call_is_visible_before_its_generation_ends(self) -> None:
        """An armed criterion must see the call that should fire it."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success", output="done"))
        calls = views.tool_calls(fold.snapshot())
        assert [call.tool_id for call in calls] == ["c1"]

    def test_a_call_whose_owner_exists_is_shown_on_it_mid_turn(self) -> None:
        """``snapshot()`` is the shape ``end_turn`` will store, so no extra step appears."""
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        fold.apply(generation(text_block("a"), tool_block("c1", 1)))
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        mid = fold.snapshot()
        assert [step.source for step in mid.steps] == ["user", "agent"]
        assert views.tool_calls(mid)[0].assistant_turn_index == 0
        fold.end_turn(Outcome.COMPLETED)
        assert len(fold.snapshot().steps) == len(mid.steps)

    def test_a_call_no_step_owns_yet_gets_one_synthetic_step_that_is_never_stored(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        fold.apply(GenerationStarted())
        mid = fold.snapshot()
        assert [step.source for step in mid.steps] == ["user", "agent"], "the provisional step holds it"
        fold.apply(generation(text_block("a"), tool_block("c1", 1)))
        fold.end_turn(Outcome.COMPLETED)
        stored = fold.snapshot()
        assert [step.source for step in stored.steps] == ["user", "agent"]
        assert views.tool_calls(stored)[0].assistant_turn_index == 0, "it moved onto the step that named it"

    def test_two_turns_each_get_their_own_entry(self) -> None:
        fold, clock = reducer()
        for turn in (1, 2):
            fold.begin_turn(turn, 1, f"turn {turn}")
            fold.apply(ModelTurnStarted())
            clock.advance_ms(100)
            fold.end_turn(Outcome.COMPLETED)
        extension = views.trajectory_extension(fold.snapshot())
        assert extension is not None
        assert [entry.turn for entry in extension.turns] == [1, 2]

    def test_every_scripted_turn_closes_its_own_identities(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        clock.advance_ms(200)
        fold.apply(generation(text_block("a"), tool_block("c1", 1)))
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        clock.advance_ms(50)
        fold.apply(ToolEnded("c1", "success"))
        fold.apply(GenerationStarted())
        clock.advance_ms(100)
        fold.apply(generation(text_block("b")))
        clock.advance_ms(25)
        fold.end_turn(Outcome.COMPLETED)
        assert check_identities(fold.snapshot()) == []


class TestHarnessOverheadBuckets:
    """The head and the tail, measured from the bracket with the tool spans removed."""

    def test_the_head_runs_from_the_bracket_to_the_first_window(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        clock.advance_ms(300)
        fold.apply(GenerationStarted())
        clock.advance_ms(200)
        fold.apply(generation(text_block("a")))
        clock.advance_ms(50)
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.head_ms == pytest.approx(300.0)
        assert entry.timing.tail_ms == pytest.approx(50.0)

    def test_a_main_thread_tool_inside_the_head_shrinks_it(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        clock.advance_ms(100)
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        clock.advance_ms(300)
        fold.apply(ToolEnded("c1", "success"))
        clock.advance_ms(100)
        fold.apply(GenerationStarted())
        clock.advance_ms(200)
        fold.apply(generation(text_block("a")))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.head_ms == pytest.approx(200.0), "500 ms of head minus a 300 ms tool"

    def test_a_turn_with_no_generation_measures_neither_end(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ModelTurnStarted())
        clock.advance_ms(500)
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert (entry.timing.head_ms, entry.timing.tail_ms) == (None, None)

    def test_a_measured_zero_head_is_a_zero_not_an_absence(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        clock.advance_ms(100)
        fold.apply(generation(text_block("a")))
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.head_ms == 0.0

    def test_a_tool_running_past_the_last_window_is_not_counted_twice(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        clock.advance_ms(100)
        fold.apply(generation(text_block("a"), tool_block("c1", 1)))
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        clock.advance_ms(400)
        fold.apply(ToolEnded("c1", "success"))
        clock.advance_ms(100)
        entry = fold.end_turn(Outcome.COMPLETED).entry
        assert entry.timing.tail_ms == pytest.approx(100.0), "500 ms after the window minus the 400 ms tool"
        assert check_identities(fold.snapshot()) == []


class TestTheToolUnionIsStored:
    """The turn's tool bucket: a union, main thread only, ``None`` when nothing was bounded."""

    def test_overlapping_calls_record_their_union_not_their_sum(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        clock.advance_ms(100)
        fold.apply(ToolStarted("c2", "Bash", "Bash"))
        clock.advance_ms(1900)
        fold.apply(ToolEnded("c1", "success"))
        clock.advance_ms(100)
        fold.apply(ToolEnded("c2", "success"))
        assert fold.end_turn(Outcome.COMPLETED).entry.timing.tool_ms == pytest.approx(2100.0)

    def test_sequential_calls_record_their_total(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        clock.advance_ms(1000)
        fold.apply(ToolEnded("c1", "success"))
        clock.advance_ms(2000)
        fold.apply(ToolStarted("c2", "Bash", "Bash"))
        clock.advance_ms(500)
        fold.apply(ToolEnded("c2", "success"))
        assert fold.end_turn(Outcome.COMPLETED).entry.timing.tool_ms == pytest.approx(1500.0)

    def test_a_turn_with_no_bounded_span_records_none_not_zero(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        assert fold.end_turn(Outcome.COMPLETED).entry.timing.tool_ms is None

    def test_a_zero_length_bounded_span_records_zero(self) -> None:
        fold, _ = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("c1", "Bash", "Bash"))
        fold.apply(ToolEnded("c1", "success"))
        assert fold.end_turn(Outcome.COMPLETED).entry.timing.tool_ms == 0.0


class TestTheWindowOpensWhereTheLastOneClosed:
    """A repeated terminal line still spent the wall clock since the last generation."""

    def test_a_generation_with_no_new_start_opens_at_the_previous_close(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(GenerationStarted())
        clock.advance_ms(200)
        fold.apply(generation(text_block("first")))
        clock.advance_ms(300)
        fold.apply(generation(uncached_input=1, output=1))
        fold.end_turn(Outcome.COMPLETED)
        durations = [_agent(step).generation_ms for step in fold.snapshot().steps if step.source == "agent"]
        assert durations == [pytest.approx(200.0), pytest.approx(300.0)]

    def test_the_very_first_generation_with_no_start_is_still_unmeasured(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        clock.advance_ms(200)
        fold.apply(generation(text_block("out of nowhere")))
        fold.end_turn(Outcome.COMPLETED)
        assert _agent(fold.snapshot().steps[1]).generation_ms is None

    def test_each_thread_tiles_on_its_own(self) -> None:
        fold, clock = reducer()
        fold.begin_turn(1, 1, "go")
        fold.apply(ToolStarted("agent-1", "Agent", "Agent"))
        fold.apply(SubagentStarted(thread="t1", parent_call_id="agent-1"))
        fold.apply(GenerationStarted())
        clock.advance_ms(100)
        fold.apply(generation(text_block("main")))
        clock.advance_ms(400)
        fold.apply(generation(text_block("child"), thread="t1"))
        fold.apply(ToolEnded("agent-1", "success"))
        fold.end_turn(Outcome.COMPLETED)
        nested = [step for step in fold.snapshot().steps if _agent(step) and _agent(step).thread_id == "t1"]
        assert _agent(nested[0]).generation_ms is None, "the child thread had no previous close of its own"
