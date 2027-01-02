"""The test surface a harness package builds on (arch#extension-spi).

Replay a recorded ``stream.jsonl`` through a decoder and get the trajectory it produced; assert
the two identities; and assert which token buckets the decoder still reads. Nothing here imports
``pytest``: every check raises ``AssertionError``, and a caller parametrises it however its own
suite does.

``contract`` proves a live criterion is deterministic and monotonic; ``conformance`` and ``bench``
launch a harness. Each is its own submodule, imported by name. `write_fake_adapter` writes a
scripted adapter file for a session test, and `read_fake_requests` reads back what it was sent.
`GRANULARITY_REFUSAL`, `ReducerError`, `agent_extension` and `parse_stream_line` are the kernel and
schema names a harness's own tests read. `FOLLOW_WRITER` gives a fake CLI a followed file to write,
and `assert_followed` reads back what the runner stored of it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime

from coder_eval.harness.replay import UserTurn, replay
from coder_eval.kernel.identities import check_identities
from coder_eval.kernel.reducer import ARITHMETIC_REFUSAL, GRANULARITY_REFUSAL, ReducerError
from coder_eval.kernel.timing import at_ms
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import USAGE_BUCKETS, AttemptOutcome, BucketExpectation, Outcome
from coder_eval.schema.records.extension import agent_extension
from coder_eval.schema.records.stream import (
    AttemptEnded,
    AttemptStarted,
    HarnessLine,
    HarnessSource,
    RunnerLine,
    StreamOpened,
    parse_stream_line,
)
from coder_eval.testing.fake_adapter import (
    FAKE_ADAPTER_NAME,
    FAKE_REQUESTS_NAME,
    read_fake_requests,
    write_fake_adapter,
)


__all__ = [
    "FAKE_ADAPTER_NAME",
    "FAKE_REQUESTS_NAME",
    "FOLLOW_WRITER",
    "GRANULARITY_REFUSAL",
    "STAMP",
    "ReducerError",
    "UserTurn",
    "agent_extension",
    "assert_buckets",
    "assert_followed",
    "assert_identities",
    "assert_turn_outcomes",
    "harness_line",
    "parse_stream_line",
    "read_fake_requests",
    "replay",
    "stored_stream",
    "write_fake_adapter",
]

STAMP: datetime = datetime(2026, 1, 15, 9, 0, 0)  # noqa: DTZ001 — naive UTC, the one stamp basis
"""What a hand-built stored line carries as its ``t``. A decoder never reads it (R10)."""


def harness_line(
    text: str,
    *,
    src: HarnessSource = "stdout",
    stream: str | None = None,
    turn: int = 1,
    attempt: int = 1,
    t: datetime = STAMP,
) -> HarnessLine:
    """One stored line as the runner writes it: ``text`` from ``src``, in turn 1, attempt 1.

    A ``follow`` line names its ``stream``, and a line of any other ``src`` names none.
    """
    return HarnessLine(t=t, turn=turn, attempt=attempt, src=src, line=text, stream=stream)


def stored_stream(kind: str, *turns: Sequence[tuple[float, Mapping[str, object]]]) -> list[str]:
    """The stream of a CLI of ``kind`` for `replay`: each turn is its JSON stdout lines, each with its millisecond.

    The milliseconds count from the start of the stream. A turn opens where the last one ended, and ends
    ``COMPLETED`` at its last line.
    """
    opened = StreamOpened(t=STAMP, turn=0, attempt=0, raw_kind="cli_line", harness_kind=kind, harness_version="1")
    lines: list[HarnessLine | RunnerLine] = [opened]
    for turn, payloads in enumerate(turns, start=1):
        lines.append(AttemptStarted(t=lines[-1].t, turn=turn, attempt=1))
        lines += [harness_line(json.dumps(line), turn=turn, t=at_ms(STAMP, ms)) for ms, line in payloads]
        lines.append(AttemptEnded(t=lines[-1].t, turn=turn, attempt=1, outcome=Outcome.COMPLETED))
    return [line.model_dump_json() for line in lines]


FOLLOW_WRITER = """\
def append(path, text, *, torn=False, pause=0.0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = text.encode("utf-8")
    cut = len(data) // 2 if torn else len(data)
    with open(path, "ab") as handle:
        handle.write(data[:cut])
        handle.flush()
        if torn:
            time.sleep(pause)
        handle.write(data[cut:] + b"\\n")
"""
"""Python source that defines ``append(path, text, *, torn=False, pause=0.0)`` in a fake CLI body.

``append`` makes the parent folders, then opens ``path`` to append, writes ``text`` and a newline,
and closes it, as a CLI that writes a journal does. With ``torn``, it writes the first half,
flushes, waits ``pause`` seconds, then writes the rest. A body is
``FOLLOW_WRITER + textwrap.dedent(body)`` for `coder_eval.testing.conformance.write_fake_cli`.
"""


def assert_followed(lines: Sequence[HarnessLine | RunnerLine], stream: str, expected: Sequence[str]) -> None:
    """The stored ``follow`` lines of ``stream`` are ``expected``: each text once, in order.

    Raises:
        AssertionError: they differ, with both lists.
    """
    found = [
        line.line for line in lines if isinstance(line, HarnessLine) and line.src == "follow" and line.stream == stream
    ]
    if found != list(expected):
        raise AssertionError(f"the {stream!r} follow lines are {found!r}, not {list(expected)!r}")


def assert_identities(trajectory: Trajectory) -> None:
    """Both identities hold on this trajectory.

    Raises:
        AssertionError: the tokens or the four wall-clock buckets do not add up, with every
            problem listed.
    """
    problems = check_identities(trajectory)
    if problems:
        raise AssertionError(f"the trajectory {ARITHMETIC_REFUSAL}:\n" + "\n".join(problems))


def assert_turn_outcomes(trajectory: Trajectory, expected: Sequence[AttemptOutcome]) -> None:
    """The trajectory holds exactly these turns, in order, each ending as named.

    What a replay is usually asserted on, so a harness package reads it here rather than reaching
    into `coder_eval.schema.records.views` for the entries itself.

    Raises:
        AssertionError: a different number of turns, or one that ended differently.
    """
    found = [entry.outcome for entry in views.turn_entries(trajectory)]
    if found != list(expected):
        named = [outcome.value for outcome in found]
        raise AssertionError(f"the trajectory holds turns {named}, not {[outcome.value for outcome in expected]}")


def assert_buckets(trajectory: Trajectory, expected: Mapping[str, BucketExpectation]) -> None:
    """Which token buckets this harness reports on every main-thread agent step.

    ``reported`` means an ``int`` on every such step, ``absent`` means ``None`` on every one.
    This is what catches a decoder that has stopped reading a bucket the harness still sends: the
    totals move together, so no identity can see it. A trajectory with no main-thread agent step
    fails any ``reported`` expectation — a decoder that produced nothing reports nothing.

    Raises:
        AssertionError: a bucket does not match on some step.
        ValueError: a name is not one of the five buckets.
    """
    unknown = set(expected) - set(USAGE_BUCKETS)
    if unknown:
        raise ValueError(f"unknown token bucket(s) {sorted(unknown)}; the buckets are {list(USAGE_BUCKETS)}")
    steps = [
        (step.step_id, extension)
        for step in trajectory.steps
        if (extension := agent_extension(step, main_only=True)) is not None
    ]
    reported = [bucket for bucket, expectation in expected.items() if expectation == "reported"]
    if reported and not steps:
        raise AssertionError(
            f"no main-thread agent step reports {sorted(reported)}, because there is none: the "
            + "decoder produced no generation at all"
        )
    for bucket, expectation in expected.items():
        for step_id, extension in steps:
            value: int | None = getattr(extension.usage, bucket)
            if expectation == "reported" and value is None:
                raise AssertionError(f"step {step_id} reports no {bucket}, but this harness is expected to")
            if expectation == "absent" and value is not None:
                raise AssertionError(f"step {step_id} reports {bucket}={value}, but this harness is expected not to")
