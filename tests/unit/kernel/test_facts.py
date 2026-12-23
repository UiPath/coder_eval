"""The ``Fact`` union: closed, frozen and slotted, so a new fact is a deliberate change."""

from __future__ import annotations

import dataclasses
import typing
from datetime import datetime
from typing import Any

import pytest

from coder_eval.kernel import facts
from coder_eval.kernel.facts import Fact
from coder_eval.schema.records.common import AgentErrorCategory, AttemptOutcome, ErrorCategory, Outcome
from coder_eval.schema.records.extension import Block
from coder_eval.schema.records.stream import HarnessLine, HarnessSource


_MEMBERS = typing.get_args(Fact.__value__)
_NAMES = sorted(member.__name__ for member in _MEMBERS)

EXPECTED = sorted(
    [
        "ContextCompacted",
        "CostReported",
        "GenerationEnded",
        "GenerationStarted",
        "HarnessApplied",
        "HarnessError",
        "ProviderRetried",
        "Refusal",
        "SessionId",
        "SubagentStarted",
        "TextDelta",
        "ToolEnded",
        "ToolStarted",
        "TurnEnded",
        "ModelTurnStarted",
        "UsageTotal",
    ]
)
"""Every fact a harness may produce, written out. Adding one is a change to the SPI."""


def test_the_union_names_exactly_these_facts() -> None:
    assert _NAMES == EXPECTED


def test_the_fact_union_has_sixteen_members() -> None:
    """The closed ``Fact`` union of ``kernel/facts.py`` has sixteen members."""
    assert len(EXPECTED) == 16
    assert {"TextDelta", "ProviderRetried"} <= set(EXPECTED)


@pytest.mark.parametrize("member", _MEMBERS, ids=lambda member: member.__name__)
def test_every_fact_is_a_frozen_slotted_dataclass(member: type) -> None:
    assert dataclasses.is_dataclass(member)
    assert member.__dataclass_params__.frozen, f"{member.__name__} must be frozen: a fact is a value"
    assert hasattr(member, "__slots__"), f"{member.__name__} must be slotted"


@pytest.mark.parametrize("member", _MEMBERS, ids=lambda member: member.__name__)
def test_no_fact_carries_a_clock_a_cost_or_a_handle(member: type) -> None:
    """A fact says what a harness reported, never what the kernel must decide."""
    forbidden = {"clock", "process", "stream", "handle", "workspace", "usd_total", "price"}
    names = {field.name for field in dataclasses.fields(member)}
    assert not names & forbidden, f"{member.__name__} carries {names & forbidden}"


def test_a_fact_block_pairs_a_block_with_its_own_text() -> None:
    assert {field.name for field in dataclasses.fields(facts.FactBlock)} == {"block", "text"}


def test_a_steps_blocks_are_its_joined_text_then_one_tool_use_per_call() -> None:
    assert facts.text_then_tool_blocks(["a", "b"], ["t1"]) == (
        facts.FactBlock(Block(kind="text", sequence=0), "ab"),
        facts.FactBlock(Block(kind="tool_use", sequence=1, tool_use_id="t1"), None),
    )


def test_a_step_without_text_numbers_its_tool_uses_from_zero() -> None:
    assert facts.text_then_tool_blocks(["", ""], ["t1", "t2"]) == (
        facts.FactBlock(Block(kind="tool_use", sequence=0, tool_use_id="t1"), None),
        facts.FactBlock(Block(kind="tool_use", sequence=1, tool_use_id="t2"), None),
    )


def test_a_step_with_no_text_and_no_calls_has_no_blocks() -> None:
    assert facts.text_then_tool_blocks([], []) == ()


@pytest.mark.parametrize("category", [ErrorCategory.AGENT_TIMEOUT, ErrorCategory.UNKNOWN])
def test_a_harness_error_refuses_a_category_no_decoder_names(category: ErrorCategory) -> None:
    """The SPI exports all of `ErrorCategory`; only an `AgentErrorCategory` member has a retry row."""
    with pytest.raises(ValueError, match=category.value):
        facts.HarnessError(kind=category, message="x")  # type: ignore[arg-type]


@pytest.mark.parametrize("category", typing.get_args(AgentErrorCategory))
def test_a_harness_error_takes_every_agent_category(category: AgentErrorCategory) -> None:
    assert facts.HarnessError(kind=category, message="x").kind is category


def test_a_counted_end_that_completed_is_labelled_completed() -> None:
    assert facts.counted_turn_end("stop", 3, completed=True) == facts.TurnEnded(
        stop_reason="stop", harness_reported_turns=3, assistant_turns=3, result_subtype="completed", is_error=False
    )


def test_a_counted_end_that_did_not_complete_carries_no_label() -> None:
    """``None``, never ``is_error=True``: the runner's own outcome says what went wrong."""
    assert facts.counted_turn_end(None, 2, completed=False) == facts.TurnEnded(
        stop_reason=None, harness_reported_turns=2, assistant_turns=2, result_subtype=None, is_error=None
    )


class _Recording(facts.JsonLineDecoder):
    """A frame subclass that records each hook call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        super().__init__()

    def _reset(self) -> None:
        self.calls.append("reset")

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        del line
        self.calls.append(f"event:{event['n']}")
        return [facts.SessionId(str(event["n"]))]

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        self.calls.append(f"flush:{outcome}")
        return [facts.TurnEnded(stop_reason="end_turn")]


class _Following(_Recording):
    """A frame subclass that also reads the records of a followed file."""

    def decode_followed(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        self.calls.append(f"followed:{line.stream}:{event['n']}")
        return [facts.TextDelta(str(event["n"]))]


def _line(text: str, src: HarnessSource = "stdout", stream: str | None = None) -> HarnessLine:
    return HarnessLine(t=datetime(2026, 3, 16), turn=1, attempt=1, src=src, line=text, stream=stream)  # noqa: DTZ001 — naive UTC, as stored


class TestJsonLineDecoder:
    def test_a_stdout_object_reaches_the_hook(self) -> None:
        decoder = _Recording()
        assert decoder.decode(_line('{"n": 1}')) == [facts.SessionId("1")]
        assert decoder.calls == ["reset", "event:1"]

    @pytest.mark.parametrize("text", ["not json", "[1, 2]", ""], ids=["not-json", "array", "empty"])
    def test_a_stdout_non_object_never_calls_the_hook(self, text: str) -> None:
        decoder = _Recording()
        assert decoder.decode(_line(text)) == []
        assert decoder.calls == ["reset"]

    @pytest.mark.parametrize("src", [src for src in typing.get_args(HarnessSource) if src not in ("stdout", "follow")])
    def test_a_line_of_another_source_reaches_neither_hook(self, src: HarnessSource) -> None:
        decoder = _Following()
        assert decoder.decode(_line('{"n": 1}', src)) == []
        assert decoder.calls == ["reset"]

    def test_a_follow_line_reaches_the_followed_hook_and_not_the_stdout_hook(self) -> None:
        decoder = _Following()
        assert decoder.decode(_line('{"n": 2}', "follow", "journal")) == [facts.TextDelta("2")]
        assert decoder.calls == ["reset", "followed:journal:2"]

    @pytest.mark.parametrize("text", ["not json", "[1]"], ids=["not-json", "array"])
    def test_a_followed_non_object_calls_no_hook(self, text: str) -> None:
        decoder = _Following()
        assert decoder.decode(_line(text, "follow", "journal")) == []
        assert decoder.calls == ["reset"]

    def test_a_follow_line_says_nothing_by_default(self) -> None:
        """`_Recording.decode_event` answers every object, so a follow line sent to it shows."""
        decoder = _Recording()
        assert decoder.decode(_line('{"n": 3}', "follow", "journal")) == []
        assert decoder.calls == ["reset"]

    def test_finish_flushes_then_resets(self) -> None:
        decoder = _Recording()
        assert decoder.finish(Outcome.COMPLETED) == [facts.TurnEnded(stop_reason="end_turn")]
        assert decoder.calls == ["reset", f"flush:{Outcome.COMPLETED}", "reset"]

    def test_a_flush_that_raises_still_resets(self) -> None:
        """A failed flush must not leave this turn's buffers for the next one."""

        class Failing(_Recording):
            def flush(self, outcome: AttemptOutcome) -> list[Fact]:
                del outcome
                raise RuntimeError("flush failed")

        decoder = Failing()
        with pytest.raises(RuntimeError, match="flush failed"):
            decoder.finish(Outcome.CRASHED)
        assert decoder.calls == ["reset", "reset"]

    def test_flush_says_nothing_by_default(self) -> None:
        class Quiet(facts.JsonLineDecoder):
            def _reset(self) -> None:
                pass

            def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
                del event, line
                return []

        assert Quiet().finish(Outcome.COMPLETED) == []


class TestSequenced:
    def test_the_blocks_are_renumbered_from_zero_in_order(self) -> None:
        given = [
            facts.FactBlock(Block(kind="text", sequence=7), "a"),
            facts.FactBlock(Block(kind="text", sequence=3), "b"),
        ]
        renumbered = facts.sequenced(given)
        assert [(item.block.sequence, item.text) for item in renumbered] == [(0, "a"), (1, "b")]
        assert facts.sequenced([]) == ()
