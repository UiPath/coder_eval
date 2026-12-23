"""The Delegate decoder on the line order a live host writes, and its usage arithmetic.

Every case that is lines in and facts out is a row of ``decode_cases.yaml``. What stays here is
what a row cannot say: a ``finish`` that must reset the turn count, a replay that must close both
identities, the pure ``usage_of`` and ``tool_ended`` helpers, and the contract's catalogues.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from delegate_lines import S16_USAGE, replayed, tool_call, tool_result, usage

from coder_eval.spi import CANONICAL_TOOL_NAMES, HarnessLine, ModelTurnStarted, Outcome, ToolEnded, Usage
from coder_eval.testing import assert_identities, harness_line
from coder_eval.testing.conformance import enforced_rows
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_uipath.delegate.contract import CONTRACT, NATIVE_TOOL_NAMES
from coder_eval_uipath.delegate.decode import TOOL_FAILED, DelegateDecoder, tool_ended, usage_of


CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), DelegateDecoder)

S16 = "the S16 sequence is five generations, each with its own usage line and the call its model made"
SERIALIZED = "a call announced after the previous result joins its generation"

_USAGE_KEYS = ("promptTokens", "promptTokensCached", "cacheCreationTokens", "completionTokens")


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, DelegateDecoder())


def _lines(case_id: str) -> list[HarnessLine]:
    """The stored lines of the case named ``case_id``."""
    [case] = [case for case in CASES if case.id == case_id]
    return [harness_line(json.dumps(line)) for line in case.lines]


def _turn_entry(trajectory: Any) -> dict[str, Any]:
    turns = (trajectory.extra or {}).get("coder_eval", {}).get("turns") or []
    assert len(turns) == 1, f"the scenario is one turn, not {len(turns)}"
    return dict(turns[0])


@pytest.mark.parametrize(("case_id", "inner_turns"), [(S16, 5), (SERIALIZED, 2)], ids=["S16", "serialized calls"])
def test_the_replay_holds_both_identities(case_id: str, inner_turns: int) -> None:
    trajectory = replayed(_lines(case_id))
    assert_identities(trajectory)
    entry = _turn_entry(trajectory)
    assert (entry["outcome"], entry["assistant_turns"]) == ("COMPLETED", inner_turns)


def test_the_last_result_ends_inside_the_armed_generation_and_adds_no_inner_turn() -> None:
    trajectory = replayed([usage(*S16_USAGE), tool_call("call-1"), tool_result("call-1")])
    assert_identities(trajectory)
    assert _turn_entry(trajectory)["assistant_turns"] == 1


def test_finish_resets_so_the_next_turn_counts_from_zero() -> None:
    decoder = DelegateDecoder()
    decoder.decode(usage(*S16_USAGE))
    decoder.finish(Outcome.COMPLETED)
    started = [
        fact
        for fact in decoder.decode(usage(*S16_USAGE).model_copy(update={"turn": 2}))
        if isinstance(fact, ModelTurnStarted)
    ]
    assert [fact.turn_id for fact in started] == ["delegate-2-msg-0"]


def _usage_line(**counts: int) -> dict[str, int]:
    return dict(zip(_USAGE_KEYS, S16_USAGE, strict=True)) | counts


class TestUsage:
    def test_usage_splits_the_prompt_into_its_three_buckets(self) -> None:
        reported = dict(zip(_USAGE_KEYS, (13369, 11737, 90, 168), strict=True))
        assert usage_of(reported) == Usage(
            uncached_input=1542, cache_read=11737, cache_creation=90, output=168, reasoning=None
        )

    def test_a_missing_cached_count_leaves_the_uncached_input_unmeasured(self) -> None:
        reported = _usage_line()
        del reported["promptTokensCached"]
        found = usage_of(reported)
        assert (found.uncached_input, found.cache_read) == (None, None)

    def test_a_negative_difference_is_unmeasured(self) -> None:
        assert (
            usage_of(_usage_line(promptTokens=10, promptTokensCached=8, cacheCreationTokens=5)).uncached_input is None
        )


def _ended(**fields: Any) -> ToolEnded:
    return tool_ended("call-1", {"toolId": "call-1", **fields})


class TestToolStatus:
    def test_a_completed_text_result_is_a_success(self) -> None:
        found = _ended(toolStatus="completed", toolResult={"content": "ok", "responseType": "success"})
        assert (found.status, found.output, found.error) == ("success", "ok", None)

    def test_a_failed_step_is_an_error(self) -> None:
        found = _ended(toolStatus="failed", toolResult={"content": "exit 2", "responseType": "text"})
        assert (found.status, found.error) == ("error", "exit 2")

    def test_a_completed_step_with_an_error_response_is_an_error_named_by_its_content(self) -> None:
        found = _ended(toolStatus="completed", toolResult={"content": "no such file", "responseType": "error"})
        assert (found.status, found.error) == ("error", "no such file")

    def test_a_failed_step_with_no_result_names_a_default_error(self) -> None:
        assert _ended(toolStatus="failed").error == TOOL_FAILED

    def test_a_rejected_preview_is_a_permission_denial(self) -> None:
        found = _ended(toolStatus="completed", toolResult={"content": "no", "responseType": "rejected"})
        assert (found.status, found.error) == ("permission_denied", None)

    def test_an_interrupted_step_with_no_result_is_unknown_with_no_output(self) -> None:
        found = _ended(toolStatus="interrupted")
        assert (found.status, found.output) == ("unknown", None)

    def test_an_interrupted_response_is_unknown(self) -> None:
        assert _ended(toolStatus="completed", toolResult={"responseType": "interrupted"}).status == "unknown"

    def test_a_result_with_no_text_content_is_its_json(self) -> None:
        result = {"files": ["a.py"], "responseType": "success"}
        assert _ended(toolStatus="completed", toolResult=result).output == json.dumps(result)


def test_every_native_name_maps_to_a_canonical_name_or_to_the_shared_telemetry_name_ls() -> None:
    """``LS`` is a telemetry-only name that Pi, OpenCode and Antigravity also emit; no filter reads it."""
    assert set(NATIVE_TOOL_NAMES.values()) - CANONICAL_TOOL_NAMES == {"LS"}


def test_the_one_enforced_row_is_the_staged_skills() -> None:
    assert enforced_rows(CONTRACT) == {"plugin_skills"}
