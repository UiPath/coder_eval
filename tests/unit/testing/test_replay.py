"""``replay`` over the recorded stream fixtures, and what it refuses.

The gate: with a stub decoder that yields nothing, every fixture's harness lines all reach the
decoder and every ``attempt_ended`` produces one turn entry. That is what proves the kit reads a
stream the way the runner wrote it, before any decoder exists to read the lines.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.harness.replay import ReplayError
from coder_eval.schema.records import views
from coder_eval.schema.records.common import AttemptOutcome, Outcome, StopOutcome
from coder_eval.schema.records.extension import Requested, TrajectoryExtension, extension_of
from coder_eval.schema.records.stream import AttemptEnded, HarnessLine, RunnerLine, parse_stream_line
from coder_eval.testing import assert_identities, replay
from coder_eval_pi.harness import PiHarness
from tests.unit.harness.conftest import install_fake, local_environment, runner_for, spec_for
from tests.unit.harness.fake_harness import FollowingHarness
from tests.unit.testing.conftest import ExemptStub, Stub, stub_of


STREAMS = Path(__file__).resolve().parents[3] / "tests" / "contract" / "harness"
FIXTURES = sorted(path for path in STREAMS.rglob("*.jsonl") if path.parent.parent == STREAMS)
KINDS = {"pi", "opencode", "none", "claude-code", "codex", "antigravity", "delegate", "grok-build", "freehand"}


def _lines(path: Path) -> list[object]:
    return [parse_stream_line(text) for text in path.read_text(encoding="utf-8").splitlines() if text.strip()]


def _counted(path: Path) -> tuple[int, int]:
    """``(harness lines a decoder should see, attempt_ended lines)``, read from the file itself.

    Counted from ``src``, as the plan states, and not from the same predicate ``replay`` uses:
    a gate derived from the thing it gates proves nothing. The two exclusions are stated here
    rather than shared — a ``recorder`` line is the shim's, and a line outside a turn belongs to
    no attempt.
    """
    lines = _lines(path)
    harness_lines = sum(
        1
        for line in lines
        if getattr(line, "src", "runner") not in {"runner", "recorder"} and getattr(line, "turn", 0) >= 1
    )
    ends = sum(1 for line in lines if isinstance(line, AttemptEnded))
    return harness_lines, ends


def _split(kind: str) -> tuple[int, int]:
    """``(converted scenarios, recorded live turns)`` for one kind's fixture directory."""
    found = [path for path in FIXTURES if path.parent.name == kind]
    recorded = [path for path in found if path.stem.startswith("live_")]
    return len(found) - len(recorded), len(recorded)


def test_every_fixture_is_present() -> None:
    """Claude converts nine of its ten scenarios (`g` exercised the old message formatter only)
    and records three real turns beside them; pi and opencode convert six each and record one real
    turn each; codex converts eight, writes two by hand (a usage notice re-sent before each reconnect,
    and a message that streamed no delta) and records three; antigravity converts six and records one
    real turn. Claude and pi each record a fourth and second one — the live dialog. Claude records a
    fifth, a billing refusal, and three more against a local stub: two broken streams and a compaction.
    Delegate converts none and records one real turn. Grok Build converts six and records one real turn.
    Freehand builds ten from live spike captures, an eleventh from one of them with its journal lines
    after its result, and records one real turn."""
    assert {path.parent.name for path in FIXTURES} == KINDS
    assert _split("pi") == (6, 2)
    assert _split("codex") == (10, 3)
    assert _split("antigravity") == (6, 1)
    assert _split("opencode") == (6, 1)
    assert _split("none") == (1, 0)
    assert _split("claude-code") == (9, 8)
    assert _split("delegate") == (0, 1)
    assert _split("grok-build") == (6, 1)
    assert _split("freehand") == (11, 1)


@pytest.mark.parametrize("path", FIXTURES, ids=[f"{p.parent.name}/{p.stem}" for p in FIXTURES])
def test_every_line_parses_and_the_header_comes_first(path: Path) -> None:
    lines = _lines(path)
    assert lines, "a stream is never empty"
    assert getattr(lines[0], "event", None) == "stream_opened"


@pytest.mark.parametrize("path", FIXTURES, ids=[f"{p.parent.name}/{p.stem}" for p in FIXTURES])
def test_a_stub_decoder_sees_every_harness_line_and_every_turn(path: Path) -> None:
    expected_lines, expected_turns = _counted(path)
    stub = stub_of(path.parent.name)
    trajectory = replay(path, stub)
    assert stub.seen == expected_lines
    assert len(views.turn_entries(trajectory)) == expected_turns


def test_a_scripted_decoder_produces_a_trajectory_that_holds() -> None:
    """The pi tiling scenario, decoded for real: the buckets tile and the tokens add up."""
    path = STREAMS / "pi" / "c_multi_turn_tiling.jsonl"
    trajectory = replay(path, PiHarness())
    assert_identities(trajectory)
    assert len(views.turn_entries(trajectory)) == 1
    assert views.tool_calls(trajectory), "the scenario resolves one tool call"


class TestWhatItRefuses:
    def test_an_empty_stream(self) -> None:
        with pytest.raises(ReplayError, match="an empty stream"):
            replay([], Stub())

    def test_a_stream_whose_first_line_is_a_harness_line(self) -> None:
        line = json.dumps({"t": "2026-01-15T09:00:00", "turn": 1, "attempt": 1, "src": "stdout", "line": "{}"})
        with pytest.raises(ReplayError, match="must be stream_opened, not a stdout line"):
            replay([line], Stub())

    def test_a_stream_that_names_no_turn(self) -> None:
        header = json.dumps(
            {
                "t": "2026-01-15T09:00:00",
                "turn": 0,
                "attempt": 0,
                "src": "runner",
                "event": "stream_opened",
                "raw_kind": "cli_line",
                "harness_kind": "pi",
            }
        )
        with pytest.raises(ReplayError, match="holds no turn at all"):
            replay([header], Stub())

    def test_an_sdk_stream_whose_package_is_not_installed(self) -> None:
        with pytest.raises(ReplayError, match="not installed"):
            replay(_sdk_stream("a-package-nobody-has", "1.0.0"), Stub())

    def test_an_sdk_stream_recorded_against_another_version(self) -> None:
        with pytest.raises(ReplayError, match="is installed; a replay would decode a different shape"):
            replay(_sdk_stream("pydantic", "0.0.1"), Stub())

    def test_a_stream_another_kind_recorded(self) -> None:
        lines = [_header("cli_line", harness_kind="codex"), _line(1, 1), _end(1, 1)]
        with pytest.raises(ReplayError, match="recorded by harness kind 'codex', but replayed through 'pi'"):
            replay(lines, Stub())

    def test_a_cli_stream_imports_nothing(self) -> None:
        """Naming no package is what makes a CLI replay independent of what is installed."""
        trajectory = replay(_cli_stream(), Stub())
        assert len(views.turn_entries(trajectory)) == 1


def test_a_stream_that_ends_mid_turn_crashes_that_turn() -> None:
    lines = [*_cli_stream()[:-1]]
    trajectory = replay(lines, ExemptStub())
    entries = views.turn_entries(trajectory)
    assert len(entries) == 1
    assert entries[0].outcome is Outcome.CRASHED
    assert entries[0].error == "the stream ended mid-turn"


def test_two_turns_get_two_entries() -> None:
    lines = [_header("cli_line"), _line(1, 1), _end(1, 1), _line(2, 1), _end(2, 1)]
    trajectory = replay(lines, ExemptStub())
    assert [entry.turn for entry in views.turn_entries(trajectory)] == [1, 2]


def test_an_attempt_ended_with_no_harness_line_still_ends_a_turn() -> None:
    """The ``none`` harness answers nothing, and its contract exempts the empty-turn rule."""
    trajectory = replay(STREAMS / "none" / "a_empty_turn.jsonl", stub_of("none"))
    entries = views.turn_entries(trajectory)
    assert len(entries) == 1
    assert entries[0].outcome is Outcome.COMPLETED


def test_the_empty_turn_rule_applies_unless_the_contract_exempts_it() -> None:
    trajectory = replay(STREAMS / "none" / "a_empty_turn.jsonl", stub_of("none", Stub))
    assert views.turn_entries(trajectory)[0].outcome is Outcome.CRASHED


def test_the_harness_version_is_the_one_the_header_names() -> None:
    """The runner writes the header and the record from one probe, so a replay reads it there."""
    trajectory = replay([_header("cli_line", harness_version="9.9.9"), _line(1, 1), _end(1, 1)], ExemptStub())
    assert trajectory.agent.version == "9.9.9"


@pytest.mark.parametrize(
    ("stub", "outcome"), [(ExemptStub(), Outcome.COMPLETED), (Stub(), Outcome.CRASHED)], ids=["exempt", "not-exempt"]
)
def test_the_empty_turn_rule_is_the_contract_s(stub: Stub, outcome: AttemptOutcome) -> None:
    """A turn whose one line decoded to no fact ends as the harness's contract says, not as a caller says."""
    entries = views.turn_entries(replay(_cli_stream(), stub))
    assert [entry.outcome for entry in entries] == [outcome]


def _header(raw_kind: str, **payload: object) -> str:
    base: dict[str, object] = {
        "t": "2026-01-15T09:00:00",
        "turn": 0,
        "attempt": 0,
        "src": "runner",
        "event": "stream_opened",
        "raw_kind": raw_kind,
        "harness_kind": "pi",
    }
    return json.dumps(base | payload)


def _line(turn: int, attempt: int, at: str = "09:00:01") -> str:
    return json.dumps({"t": f"2026-01-15T{at}", "turn": turn, "attempt": attempt, "src": "stdout", "line": "{}"})


def _attempt(turn: int, attempt: int, at: str) -> str:
    return json.dumps(
        {"t": f"2026-01-15T{at}", "turn": turn, "attempt": attempt, "src": "runner", "event": "attempt_started"}
    )


def _end(turn: int, attempt: int, outcome: AttemptOutcome = Outcome.COMPLETED, at: str = "09:00:02") -> str:
    return json.dumps(
        {
            "t": f"2026-01-15T{at}",
            "turn": turn,
            "attempt": attempt,
            "src": "runner",
            "event": "attempt_ended",
            "outcome": outcome,
        }
    )


def _cli_stream() -> list[str]:
    return [_header("cli_line"), _line(1, 1), _end(1, 1)]


def _sdk_stream(package: str, version: str) -> list[str]:
    return [_header("sdk_message", sdk_package=package, sdk_version=version), _line(1, 1), _end(1, 1)]


class TestTheTurnBracket:
    """Which turn a line belongs to, and what the replay does when the stream disagrees."""

    def test_the_turn_opens_where_attempt_started_says_it_did(self) -> None:
        """Not at the first harness line: the head is the interval before the harness spoke."""
        lines = [_header("cli_line"), _attempt(1, 1, "09:00:00"), _line(1, 1, "09:00:00.300"), _end(1, 1)]
        entry = views.turn_entries(replay(lines, ExemptStub()))[0]
        assert entry.duration_ms == pytest.approx(2000.0)

    def test_a_retry_of_one_turn_gets_its_own_entry(self) -> None:
        lines = [
            _header("cli_line"),
            _attempt(1, 1, "09:00:00"),
            _line(1, 1, "09:00:00.100"),
            _end(1, 1, outcome=Outcome.CRASHED),
            _attempt(1, 2, "09:00:01"),
            _line(1, 2, "09:00:01.100"),
            _end(1, 2),
        ]
        entries = views.turn_entries(replay(lines, ExemptStub()))
        assert [(entry.turn, entry.attempt, entry.outcome) for entry in entries] == [
            (1, 1, Outcome.CRASHED),
            (1, 2, Outcome.COMPLETED),
        ]

    def test_a_line_after_its_own_turn_closed_is_dropped(self) -> None:
        """A runner draining a pipe after attempt_ended would otherwise file a second empty entry."""
        stub = ExemptStub()
        lines = [_header("cli_line"), _line(1, 1), _end(1, 1), _line(1, 1, "09:00:03")]
        entries = views.turn_entries(replay(lines, stub))
        assert len(entries) == 1
        assert stub.seen == 1

    def test_a_repeated_attempt_ended_for_one_attempt_is_dropped(self) -> None:
        """The same drained-pipe case as a late harness line, on the line that closes the turn.

        Re-opening the closed attempt filed a second, empty entry for it, which every turn count
        then read as a real turn.
        """
        lines = [_header("cli_line"), _line(1, 1), _end(1, 1), _end(1, 1, at="09:00:03")]
        entries = views.turn_entries(replay(lines, ExemptStub()))
        assert [(entry.turn, entry.attempt, entry.outcome) for entry in entries] == [(1, 1, Outcome.COMPLETED)]

    def test_an_attempt_ended_naming_another_turn_is_refused(self) -> None:
        lines = [_header("cli_line"), _attempt(1, 1, "09:00:00"), _line(1, 1), _end(2, 1)]
        with pytest.raises(ReplayError, match="attempt_ended names turn"):
            replay(lines, Stub())

    def test_a_turn_preempted_by_the_next_one_says_so(self) -> None:
        lines = [_header("cli_line"), _attempt(1, 1, "09:00:00"), _attempt(2, 1, "09:00:01"), _end(2, 1)]
        entries = views.turn_entries(replay(lines, ExemptStub()))
        assert entries[0].error == "another turn began before this one ended"

    def test_a_line_outside_a_turn_reaches_no_decoder(self) -> None:
        stub = ExemptStub()
        lines = [_header("cli_line"), _line(0, 0), _line(1, 1), _end(1, 1)]
        replay(lines, stub)
        assert stub.seen == 1

    def test_a_recorder_line_is_not_the_harness_speaking(self) -> None:
        """It is the CLI recorder shim's; grading reads those."""
        stub = ExemptStub()
        recorded = json.dumps(
            {
                "t": "2026-01-15T09:00:01",
                "turn": 1,
                "attempt": 1,
                "src": "recorder",
                "line": "{}",
                "recorded_at": "2026-01-15T09:00:00.900",
            }
        )
        replay([_header("cli_line"), recorded, _line(1, 1), _end(1, 1)], stub)
        assert stub.seen == 1


def test_an_sdk_stream_whose_version_matches_replays() -> None:
    """The check passes as well as fails; a version that matches imports nothing further."""
    from importlib.metadata import version

    lines = _sdk_stream("pydantic", version("pydantic"))
    assert len(views.turn_entries(replay(lines, ExemptStub()))) == 1


def test_the_finish_hook_supplies_what_no_line_carries() -> None:
    """A CLI reports its turn counts and its label at exit, so a line-to-facts function cannot."""
    from coder_eval.kernel.facts import TurnEnded

    entry = views.turn_entries(
        replay(
            _cli_stream(),
            ExemptStub(
                finish=lambda outcome: [
                    TurnEnded(harness_reported_turns=4, result_subtype=outcome.value.lower(), is_error=False)
                ]
            ),
        )
    )[0]
    assert (entry.harness_reported_turns, entry.result_subtype, entry.is_error) == (4, "completed", False)


def test_a_turn_the_cap_ended_is_marked_on_the_entry() -> None:
    """The runner's latch says a structural cap ended the turn; the harness's word is its own."""
    end = json.dumps(
        {
            "t": "2026-01-15T09:00:02",
            "turn": 1,
            "attempt": 1,
            "src": "runner",
            "event": "attempt_ended",
            "outcome": "TOOL_CALL_CAP",
        }
    )
    entry = views.turn_entries(replay([_header("cli_line"), _line(1, 1), end], ExemptStub()))[0]
    assert entry.outcome is Outcome.TOOL_CALL_CAP
    assert entry.hit_tool_call_cap


def test_a_turn_stopped_for_another_reason_is_not_marked() -> None:
    end = json.dumps(
        {
            "t": "2026-01-15T09:00:02",
            "turn": 1,
            "attempt": 1,
            "src": "runner",
            "event": "attempt_ended",
            "outcome": "COST_BUDGET",
        }
    )
    entry = views.turn_entries(replay([_header("cli_line"), _line(1, 1), end], ExemptStub()))[0]
    assert not entry.hit_tool_call_cap


def _stop(turn: int, attempt: int, outcome: StopOutcome = Outcome.TOOL_CALL_CAP, at: str = "09:00:01") -> str:
    return json.dumps(
        {
            "t": f"2026-01-15T{at}",
            "turn": turn,
            "attempt": attempt,
            "src": "runner",
            "event": "stop_requested",
            "outcome": outcome,
        }
    )


class TestTheCapTheAttemptEndedLineCannotCarry:
    """A deadline, an unenforceable cost cap or the harness's own end outranks a latched stop.

    ``attempt_ended`` then names another outcome, so the latch is in the stream on the
    ``stop_requested`` line and nowhere else (arch#turn-runner).
    """

    def test_the_stop_line_marks_a_turn_the_deadline_ended(self) -> None:
        entry = views.turn_entries(
            replay(
                [
                    _header("cli_line"),
                    _attempt(1, 1, "09:00:00"),
                    _line(1, 1),
                    _stop(1, 1),
                    _end(1, 1, Outcome.TIMEOUT),
                ],
                ExemptStub(),
            )
        )[0]
        assert (entry.outcome, entry.hit_tool_call_cap) == (Outcome.TIMEOUT, True)

    def test_a_stop_line_naming_another_attempt_leaves_the_open_turn_alone(self) -> None:
        entry = views.turn_entries(
            replay(
                [
                    _header("cli_line"),
                    _attempt(1, 1, "09:00:00"),
                    _stop(2, 1),
                    _line(1, 1),
                    _end(1, 1, Outcome.TIMEOUT),
                ],
                ExemptStub(),
            )
        )[0]
        assert not entry.hit_tool_call_cap

    def test_the_latch_does_not_reach_the_turn_after_it(self) -> None:
        entries = views.turn_entries(
            replay(
                [
                    _header("cli_line"),
                    _attempt(1, 1, "09:00:00"),
                    _line(1, 1),
                    _stop(1, 1),
                    _end(1, 1, Outcome.TIMEOUT),
                    _attempt(2, 1, "09:00:03"),
                    _line(2, 1, at="09:00:04"),
                    _end(2, 1, at="09:00:05"),
                ],
                ExemptStub(),
            )
        )
        assert [entry.hit_tool_call_cap for entry in entries] == [True, False]


def test_a_replay_records_the_contract_it_was_given() -> None:
    """The run recorded the contract it ran under, so the fold and the record read it, not the class's."""
    given = ExemptStub.contract
    trajectory = replay(_cli_stream(), Stub(), contract=given)
    recorded = extension_of(trajectory.extra, TrajectoryExtension)
    assert recorded is not None
    assert recorded.harness.contract == given != Stub.contract
    assert [entry.outcome for entry in views.turn_entries(trajectory)] == [Outcome.COMPLETED]


def test_a_replay_with_no_contract_records_the_class_constant() -> None:
    """A stream replayed with no plan, as a decoder test replays one, folds under the class constant."""
    trajectory = replay(_cli_stream(), Stub())
    recorded = extension_of(trajectory.extra, TrajectoryExtension)
    assert recorded is not None
    assert recorded.harness.contract == Stub.contract
    assert [entry.outcome for entry in views.turn_entries(trajectory)] == [Outcome.CRASHED]


async def test_a_stream_with_follow_lines_replays_to_the_trajectory_the_run_folded(tmp_path: Path) -> None:
    """The usage of this turn is in its followed file only, so a replay that skipped `follow` lines differs."""
    fake_dir = tmp_path / "fake-bin"
    fake_dir.mkdir()
    install_fake(fake_dir, "follow_usage")
    env = local_environment(tmp_path)
    lines: list[HarnessLine | RunnerLine] = []
    await env.start()
    try:
        runner = runner_for(FollowingHarness(), env, fake_dir, lines=lines, retries=False)
        await runner.open()
        await runner.run_turn(spec_for(env, fake_dir))
    finally:
        await env.stop()
    assert [line.src for line in lines if isinstance(line, HarnessLine) and line.src == "follow"] == ["follow"]
    replayed = replay(
        [line.model_dump_json() for line in lines],
        FollowingHarness(),
        contract=FollowingHarness.contract,
        requested=Requested(model="fake/model"),
    )
    assert replayed == runner.reducer.snapshot()
