"""Random fact sequences: the reducer refuses a script it may reject, or closes one that holds.

The reducer's gate, stated so that "finalize always raises" does NOT satisfy it: a case either
raises one of the refusals a SCRIPT can earn — today only an incomplete delta under a contract
that promised one — or it closes, and the closed turn's numbers are then re-derived HERE. Any
other ``ReducerError`` is a defect in the fold and fails. ``tests/conftest.py`` floors how many
of the 1200 cases must reach each outcome.

The generator draws from a small vocabulary — two threads, three tool ids, measured and unmeasured
generations, deltas with ``None`` and ``int`` buckets, an optional total, a compaction, a model
request and its first output — under every basis and granularity. ``random.Random(seed)`` makes a
failure name one integer to replay.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest

from coder_eval.harness.replay import ScriptedClock
from coder_eval.kernel.facts import (
    ContextCompacted,
    CostReported,
    Fact,
    FactBlock,
    FirstOutputSeen,
    GenerationEnded,
    GenerationStarted,
    ModelTurnStarted,
    ProviderRetried,
    Refusal,
    RequestStarted,
    SubagentStarted,
    TextDelta,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    UsageTotal,
)
from coder_eval.kernel.identities import TOLERANCE_MS
from coder_eval.kernel.reducer import GRANULARITY_REFUSAL, ReducerError
from coder_eval.schema.inputs.harness_contract import TimingBasis, UsageGranularity
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import ErrorCategory, Outcome, Usage
from coder_eval.schema.records.extension import AgentStepExtension, Block, ProviderRetry, TurnEntry, extension_of
from tests.conftest import REACH_PROPERTY, REACH_TOTAL
from tests.unit.kernel.conftest import reducer


SEEDS = range(200)
_EXPECTED_REFUSALS = (GRANULARITY_REFUSAL,)
"""An ALLOWLIST, not "anything but the arithmetic one": every one of the 450 refusals the corpus
produces today is the granularity contract, so a NEW class of `ReducerError` must fail here rather
than quietly counting as one more refusal. `ARITHMETIC_REFUSAL` is the case this exists for — the
reducer rejecting its own numbers, which no script can cause."""
_TOKEN_BUCKETS = ("uncached_input", "output", "cache_creation", "cache_read")
_THREADS = (None, "t1")
_CALLS = ("c1", "c2", "c3")
_STATUSES = ("success", "error", "permission_denied", "unknown")
_BUCKETS = (None, 0, 3, 17)


def _usage(draw: random.Random) -> Usage:
    return Usage(
        uncached_input=draw.choice(_BUCKETS),
        output=draw.choice(_BUCKETS),
        cache_creation=draw.choice(_BUCKETS),
        cache_read=draw.choice(_BUCKETS),
    )


def _fact(draw: random.Random, *, stamped: bool) -> Fact:
    """One fact from the vocabulary. ``stamped`` is False under ``TURN_CLOCK``, where the
    kernel stamps and a fact that carried one would be a harness bug rather than a fold."""
    thread = draw.choice(_THREADS)
    match draw.randrange(10):
        case 0:
            return ModelTurnStarted(model=draw.choice(("m1", "m2", None)), thread=thread)
        case 1:
            return GenerationStarted(thread=thread)
        case 2 | 3:
            blocks = tuple(
                FactBlock(Block(kind="text", sequence=index), f"part {index}") for index in range(draw.randrange(3))
            )
            return GenerationEnded(blocks=blocks, usage_delta=_usage(draw), thread=thread)
        case 4:
            return ToolStarted(draw.choice(_CALLS), "Bash", "Bash", thread=thread)
        case 5:
            call_id = draw.choice(_CALLS)
            return ToolEnded(
                call_id,
                draw.choice(_STATUSES),
                reported_duration_ms=draw.choice((None, 12.0)) if stamped else None,
            )
        case 6:
            return UsageTotal(_usage(draw))
        case 7:
            return TextDelta(f"chunk {draw.randrange(5)}", thread=thread)
        case 8:
            return CostReported(round(draw.random(), 4))
        case _:
            return draw.choice(
                [
                    Refusal("policy"),
                    TurnEnded(stop_reason="stop", is_error=False),
                    ProviderRetried(ProviderRetry(kind=ErrorCategory.AGENT_CRASH, message="retry 1", http_status=503)),
                    ContextCompacted(trigger="auto", pre_tokens=900, post_tokens=40, thread=thread),
                ]
            )


def _advance(clock: ScriptedClock, draw: random.Random) -> float:
    """One step of the scripted clock, returned so the test can sum the turn it is timing."""
    step = float(draw.randrange(0, 50))
    clock.advance_ms(step)
    return step


def _with_requests(facts: list[Fact], draw: random.Random) -> list[Fact]:
    """``facts`` with the two request facts put between them, from a draw of their own."""
    mixed: list[Fact] = []
    for fact in facts:
        mixed += [kind() for kind in (RequestStarted, FirstOutputSeen) if draw.random() < 0.3]
        mixed.append(fact)
    return mixed


def _script(draw: random.Random, *, stamped: bool) -> list[Fact]:
    facts: list[Fact] = [SubagentStarted(thread="t1", parent_call_id="c1")]
    facts += [_fact(draw, stamped=stamped) for _ in range(draw.randrange(1, 40))]
    return facts


def _assert_tokens_hold(trajectory: Trajectory, entry: TurnEntry, seed: int) -> bool:
    """The turn's usage is its steps' deltas plus the residual it recorded — re-derived here.

    Not ``check_identities``: ``end_turn`` already ran that and raised if it failed, so calling it
    again can only agree with itself and the assertion could never fail.

    Returns whether any bucket was actually compared. A turn whose every bucket is ``None``
    asserts nothing here, and the reach floor counts the ones that do.
    """
    compared = False
    deltas = [
        step_extension.usage
        for step in views.agent_steps(trajectory, entry.turn, entry.attempt)
        if (step_extension := extension_of(step.extra, AgentStepExtension)) is not None
    ]
    for bucket in _TOKEN_BUCKETS:
        reported = getattr(entry.usage, bucket)
        if reported is None:
            continue
        summed = sum(getattr(delta, bucket) or 0 for delta in deltas)
        residual = getattr(entry.reconciliation, bucket) if entry.reconciliation is not None else 0
        assert summed + residual == reported, (
            f"seed {seed}: {bucket} reports {reported}, its {len(deltas)} steps book {summed} "
            f"and the residual books {residual}"
        )
        compared = True
    return compared


def _assert_first_outputs_hold(trajectory: Trajectory, entry: TurnEntry, seed: int) -> bool:
    """Returns whether any step had a latency. Only ``TURN_CLOCK`` cases can: a fact here carries no mark."""
    measured = False
    for step in views.agent_steps(trajectory, entry.turn, entry.attempt):
        extension = extension_of(step.extra, AgentStepExtension)
        if extension is None or extension.first_output_latency_ms is None:
            continue
        assert extension.thread_id is None, f"seed {seed}: a sub-agent step has a first-output latency"
        assert 0 <= extension.first_output_latency_ms <= entry.duration_ms + TOLERANCE_MS, f"seed {seed}"
        measured = True
    return measured


def _assert_clock_holds(entry: TurnEntry, elapsed_ms: float, seed: int) -> bool:
    """The four buckets tile the turn the SCRIPTED CLOCK ran, not the turn's own claim about itself.

    Returns whether the generation was measured, which is what the reach floor counts.
    """
    timing = entry.timing
    assert entry.duration_ms == pytest.approx(elapsed_ms, abs=TOLERANCE_MS), (
        f"seed {seed}: the turn books {entry.duration_ms} ms against {elapsed_ms} ms on the clock"
    )
    if timing.generation_ms is None:
        booked = sum(bucket for bucket in (timing.head_ms, timing.tool_ms, timing.tail_ms) if bucket is not None)
        assert booked <= elapsed_ms + TOLERANCE_MS, (
            f"seed {seed}: no generation was measured, but the buckets that were book {booked} ms "
            f"inside a {elapsed_ms} ms turn"
        )
        return False
    measured = f"seed {seed}: generation is measured ({timing.generation_ms} ms) but head or tail is not"
    assert timing.head_ms is not None, measured
    assert timing.tail_ms is not None, measured
    booked = timing.head_ms + timing.generation_ms + (timing.tool_ms or 0.0) + timing.tail_ms
    assert booked == pytest.approx(elapsed_ms, abs=TOLERANCE_MS), (
        f"seed {seed}: head {timing.head_ms} + generation {timing.generation_ms} + tool "
        f"{timing.tool_ms} + tail {timing.tail_ms} book {booked} ms against a {elapsed_ms} ms turn"
    )
    return True


def test_the_corpus_is_the_size_the_reach_floors_assume() -> None:
    """Bumping ``SEEDS`` without moving ``REACH_TOTAL`` would silently disable the floors."""
    assert len(SEEDS) * len(TimingBasis) * len(UsageGranularity) == REACH_TOTAL


@pytest.mark.parametrize("seed", SEEDS, ids=lambda seed: f"seed-{seed}")
@pytest.mark.parametrize("basis", list(TimingBasis), ids=lambda basis: basis.value)
@pytest.mark.parametrize("granularity", list(UsageGranularity), ids=lambda value: value.value)
def test_a_random_script_either_refuses_or_closes(
    seed: int,
    basis: TimingBasis,
    granularity: UsageGranularity,
    record_property: Callable[[str, object], None],
) -> None:
    draw = random.Random(seed)  # noqa: S311 — a test corpus, not a security token
    fold, clock = reducer(basis=basis, granularity=granularity)
    fold.begin_turn(1, 1, "go")
    elapsed_ms = 0.0
    try:
        script = _script(draw, stamped=basis is TimingBasis.CLI_EPOCH_MS)
        for fact in _with_requests(script, random.Random(-seed - 1)):  # noqa: S311 — a test corpus
            elapsed_ms += _advance(clock, draw)
            fold.apply(fact)
        elapsed_ms += _advance(clock, draw)
        entry = fold.end_turn(draw.choice((Outcome.COMPLETED, Outcome.CRASHED, Outcome.TIMEOUT))).entry
    except ReducerError as raised:
        refusal = str(raised)
    else:
        refusal = None
    if refusal is not None:
        assert any(expected in refusal for expected in _EXPECTED_REFUSALS), (
            f"seed {seed}: no script can earn this refusal, so the fold is at fault — {refusal}"
        )
        record_property(REACH_PROPERTY, "refused")
        return

    trajectory = fold.snapshot()
    record_property(REACH_PROPERTY, "closed")
    if _assert_tokens_hold(trajectory, entry, seed):
        record_property(REACH_PROPERTY, "closed-tokens")
    if _assert_clock_holds(entry, elapsed_ms, seed):
        record_property(REACH_PROPERTY, "closed-measured")
    if _assert_first_outputs_hold(trajectory, entry, seed):
        record_property(REACH_PROPERTY, "closed-first-output")
    assert Trajectory.model_validate_json(trajectory.model_dump_json()) == trajectory
