"""The goldens kit: a fact dump that round-trips, and a decode case that fails with a diff."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.kernel import facts
from coder_eval.schema.records.common import AttemptOutcome, ErrorCategory, Outcome, Usage
from coder_eval.schema.records.extension import Applied, ProviderRetry, Requested
from coder_eval.schema.records.stream import HarnessLine
from coder_eval.testing.goldens import (
    REGENERATE,
    DecodeCase,
    _dump_fact,
    _load_fact,
    assert_decode_case,
    assert_stream_golden,
    decode_cases,
)
from coder_eval_pi.harness import PiHarness


STREAMS = Path(__file__).resolve().parents[3] / "tests" / "contract" / "harness"

EVERY_FACT = [
    facts.ModelTurnStarted(turn_id="t1", model="m"),
    facts.GenerationStarted(mark=datetime(2026, 1, 15, 9, 0, tzinfo=UTC)),
    facts.GenerationEnded(blocks=facts.text_then_tool_blocks(["hi"], ["c1"]), usage_delta=Usage(output=3)),
    facts.ToolStarted("c1", "Bash", "bash", {"command": "ls"}, started_at=datetime(2026, 1, 15)),  # noqa: DTZ001
    facts.ToolEnded("c1", "success", output="ok", result_data=[1], reported_duration_ms=2.5),
    facts.UsageTotal(Usage(uncached_input=1), by_model={"m": Usage(uncached_input=1)}),
    facts.CostReported(0.25, by_model={"m": 0.25}),
    facts.SubagentStarted("child", "c1"),
    facts.HarnessApplied(Applied(model="m")),
    facts.SessionId("s"),
    facts.HarnessError(ErrorCategory.AGENT_RATE_LIMIT, "slow down", request_id="r", end_attempt=True),
    facts.Refusal("no"),
    facts.ProviderRetried(ProviderRetry(kind=ErrorCategory.AGENT_CRASH, message="again", http_status=504)),
    facts.TextDelta("hi", thread="child"),
    facts.TurnEnded(stop_reason="stop", harness_reported_turns=1, is_error=False),
    facts.ContextCompacted(trigger="auto", pre_tokens=900, post_tokens=40, thread="child"),
    facts.RequestStarted(mark=datetime(2026, 1, 15, 9, 0, tzinfo=UTC)),
    facts.FirstOutputSeen(mark=datetime(2026, 1, 15, 9, 0, tzinfo=UTC)),
]


class _Echo:
    """A decoder that says one `TextDelta` per stdout line, and a `TurnEnded` at finish."""

    def decode(self, line: HarnessLine) -> list[facts.Fact]:
        return [facts.TextDelta(line.line)] if line.src == "stdout" else []

    def finish(self, outcome: object) -> list[facts.Fact]:
        return [facts.TurnEnded(stop_reason=str(outcome))]


def test_every_fact_type_is_covered() -> None:
    assert {type(fact) for fact in EVERY_FACT} == set(facts.Fact.__value__.__args__)


@pytest.mark.parametrize("fact", EVERY_FACT, ids=lambda fact: type(fact).__name__)
def test_a_fact_round_trips_through_its_dump(fact: facts.Fact) -> None:
    assert _load_fact(_dump_fact(fact)) == fact


def test_a_dump_names_the_class_and_leaves_defaults_out() -> None:
    assert _dump_fact(facts.GenerationEnded(usage_delta=Usage(output=3))) == {
        "fact": "GenerationEnded",
        "usage_delta": {"output": 3},
    }
    assert _dump_fact(EVERY_FACT[1]) == {"fact": "GenerationStarted", "mark": "2026-01-15T09:00:00Z"}
    assert _dump_fact(EVERY_FACT[10])["kind"] == "agent_rate_limit"


@pytest.mark.parametrize(
    ("data", "match"), [({"fact": "Nope"}, "is no fact"), ({"fact": "SessionId", "id": "s", "x": 1}, "no field")]
)
def test_an_unknown_name_is_refused(data: dict[str, object], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        _load_fact(data)


def test_a_mismatch_fails_with_a_diff_that_names_the_case() -> None:
    case = DecodeCase(id="echo says the line", lines=("a",), facts=({"fact": "TextDelta", "text": "b"},))
    with pytest.raises(AssertionError) as raised:
        assert_decode_case(case, _Echo())
    assert "echo says the line" in str(raised.value)
    assert "-  - {fact: TextDelta, text: b}" in str(raised.value)
    assert "+  - {fact: TextDelta, text: a}" in str(raised.value)


def test_a_fact_names_the_line_that_said_it_after_the_first() -> None:
    first, second = {"fact": "TextDelta", "text": "a"}, {"fact": "TextDelta", "text": "b"}
    assert_decode_case(DecodeCase(id="by line", lines=("a", "b"), facts=(first, {**second, "line": 2})), _Echo())
    with pytest.raises(AssertionError) as raised:
        assert_decode_case(DecodeCase(id="one line", lines=("a", "b"), facts=(first, second)), _Echo())
    assert "+  - {fact: TextDelta, line: 2, text: b}" in str(raised.value)


class _Sources:
    """A decoder that names each line it is given by its source and stream."""

    def decode(self, line: HarnessLine) -> list[facts.Fact]:
        return [facts.TextDelta(f"{line.src}:{line.stream}:{line.line}")]

    def finish(self, outcome: object) -> list[facts.Fact]:
        del outcome
        return []


def test_a_follow_item_is_stored_as_a_follow_line_of_its_stream() -> None:
    case = DecodeCase(
        id="two sources",
        lines=(
            {"type": "x"},
            {"follow": "journal", "line": {"kind": "model_call"}},
            {"follow": "journal", "line": "raw"},
        ),
        facts=(
            {"fact": "TextDelta", "text": 'stdout:None:{"type": "x"}'},
            {"fact": "TextDelta", "line": 2, "text": 'follow:journal:{"kind": "model_call"}'},
            {"fact": "TextDelta", "line": 3, "text": "follow:journal:raw"},
        ),
    )
    assert_decode_case(case, _Sources())


def test_a_case_with_no_expected_facts_says_how_to_make_them() -> None:
    with pytest.raises(AssertionError, match=REGENERATE):
        assert_decode_case(DecodeCase(id="new", lines=({"x": 1},), finish=Outcome.COMPLETED, facts=()), _Echo())


def test_regeneration_writes_what_the_decoder_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text("- id: one\n  src: stderr\n  lines: [quiet]\n- id: two\n  lines: [{a: 1}]\n  finish: CRASHED\n")
    monkeypatch.setenv(REGENERATE, "1")
    decode_cases(path, _Echo)
    monkeypatch.delenv(REGENERATE)
    for case in decode_cases(path, _Echo):
        assert_decode_case(case, _Echo())
    assert "{fact: TextDelta, text: '{\"a\": 1}'}" in path.read_text()
    assert [p.name for p in tmp_path.iterdir()] == ["cases.yaml"]


def test_two_cases_with_one_id_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text("- {id: same, lines: []}\n- {id: same, lines: []}\n")
    with pytest.raises(ValueError, match="two cases"):
        decode_cases(path, _Echo)


def test_a_line_with_a_break_or_of_any_length_stays_one_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text(f"- id: one\n  lines: ['{'x' * 5000}', {{out: \"hi\\n\"}}]\n")
    monkeypatch.setenv(REGENERATE, "1")
    decode_cases(path, _Echo)
    monkeypatch.delenv(REGENERATE)
    rows = path.read_text().splitlines()
    assert len(rows) == 7, rows
    assert '  - {out: "hi\\n"}' in rows
    for case in decode_cases(path, _Echo):
        assert_decode_case(case, _Echo())


class _SilentOnFirstSight:
    """Pi's decoder, except that the first sight of each stored line says nothing."""

    kind = PiHarness.kind
    contract = PiHarness.contract

    def __init__(self) -> None:
        self._pi = PiHarness()
        self._seen: set[str] = set()

    def prepare_decoding(self, requested: Requested) -> None:
        self._pi.prepare_decoding(requested)

    def decode(self, line: HarnessLine) -> list[facts.Fact]:
        if line.line in self._seen:
            return list(self._pi.decode(line))
        self._seen.add(line.line)
        return []

    def finish(self, outcome: AttemptOutcome) -> list[facts.Fact]:
        return list(self._pi.finish(outcome))


def test_a_golden_numbers_the_identical_line_that_spoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = (STREAMS / "pi" / "a_single_text_turn.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    spoken = next(index for index, row in enumerate(rows) if "text_delta" in row)
    stream = tmp_path / "twice.jsonl"
    stream.write_text("".join([*rows[: spoken + 1], rows[spoken], *rows[spoken + 1 :]]), encoding="utf-8")
    monkeypatch.setenv(REGENERATE, "1")
    assert_stream_golden(stream, _SilentOnFirstSight())
    said = json.loads(stream.with_name("twice.expected.json").read_text(encoding="utf-8"))["facts"]
    deltas = [row["line"] for row in said if any(fact["fact"] == "TextDelta" for fact in row["facts"])]
    assert deltas == [spoken + 2]


def test_a_regeneration_that_would_change_a_line_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cases.yaml"
    written = "- id: one\n  lines: [{a: .nan}]\n"
    path.write_text(written)
    monkeypatch.setenv(REGENERATE, "1")
    with pytest.raises(ValueError, match="'one' would not keep its lines"):
        decode_cases(path, _Echo)
    assert path.read_text() == written
