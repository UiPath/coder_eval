"""Round trips the 22 captured replicates cannot exercise.

The fixture set holds no ``tool_result`` block, no sub-agent message and no message whose text
blocks are split by a tool call, so the fixture comparison says nothing about them. These are built by
hand from the 0.12.7 shapes and must survive ``records_from_legacy`` -> ``task_json_view``.
"""

from __future__ import annotations

from typing import Any

import pytest

from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.compat_turns import _blocks
from coder_eval.pipeline.legacy.reader import records_from_legacy
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import ContentPart, Step
from coder_eval.schema.records.common import Outcome, ReplicateKey
from coder_eval.schema.records.extension import Block
from coder_eval.schema.records.replicate import Replicate
from tests import factories


def _block_of(kind: str, sequence: int, **overrides: Any) -> dict[str, Any]:
    return {
        "block_type": kind,
        "sequence": sequence,
        "text": None,
        "thinking": None,
        "signature": None,
        "tool_use_id": None,
        "is_error": False,
    } | overrides


def _assistant(blocks: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return {
        "role": "assistant",
        "started_at": "2026-03-01T10:00:01",
        "completed_at": "2026-03-01T10:00:02",
        "generation_duration_ms": 1000.0,
        "input_tokens": 1,
        "output_tokens": 2,
        "cache_creation_tokens": 0,
        "cache_read_tokens": 0,
        "reasoning_tokens": 0,
        "stop_reason": None,
        "model": "m",
        "message_id": "m1",
        "parent_tool_use_id": None,
        "tool_use_ids": [block["tool_use_id"] for block in blocks if block["block_type"] == "tool_use"],
        "content_blocks": blocks,
    } | overrides


def _old(messages: list[dict[str, Any]], **turn_overrides: Any) -> dict[str, Any]:
    turn = {
        "iteration": 1,
        "user_input": "go",
        "agent_output": "out",
        "commands": [],
        "timestamp": "2026-03-01T10:00:00",
        "duration_seconds": 60.0,
        "harness_startup_ms": None,
        "harness_teardown_ms": None,
        "tool_union_ms": None,
        "token_usage": None,
        "model_used": "m",
        "assistant_turn_count": len(messages),
        "num_turns": 1,
        "tool_calls_exhausted": False,
        "result_summary": None,
        "provider_call_costs": [],
        "crashed": False,
        "crash_reason": None,
        "messages": messages,
    } | turn_overrides
    return {
        "task_id": "t",
        "variant_id": "default",
        "agent_type": "claude-code",
        "model_used": "m",
        "task_description": "d",
        "started_at": "2026-03-01T10:00:00",
        "completed_at": "2026-03-01T10:01:00",
        "duration_seconds": 60.0,
        "final_status": "SUCCESS",
        "weighted_score": 1.0,
        "iteration_count": 1,
        "success_criteria_results": [],
        "post_failure_criteria_results": [],
        "error_message": None,
        "error_details": None,
        "error_log_tail": None,
        "environment_info": {},
        "agent_config": None,
        "sdk_options": None,
        "sandbox_path": "/w",
        "task_config": None,
        "command_stats": None,
        "actual_commands": 0,
        "total_assistant_turns": len(messages),
        "commands_efficiency": None,
        "expected_commands": None,
        "total_token_usage": None,
        "pre_run_results": [],
        "post_run_results": [],
        "simulation": None,
        "early_stop": None,
        "iterations": [turn],
    }


NOT_IN_THE_STATUS_TABLE: frozenset[Outcome] = frozenset(
    {Outcome.COMPLETED, Outcome.STOPPED_EARLY, Outcome.ENDED_BEFORE_FIRST_TURN, Outcome.REFUSED}
)
"""The outcomes the legacy status table leaves out on purpose.

A FAIL-graded ``COMPLETED`` run is ``FAILURE``, which the reader's fallback reads back.
``STOPPED_EARLY`` is read from the ``early_stop`` block, not from the status.
``ENDED_BEFORE_FIRST_TURN`` is ``NOT_GRADED``, which an old record also wrote for a run nobody graded.
``REFUSED`` is ``ERROR``, which the reader reads back as ``CRASHED``.
"""


def _key(old: dict[str, Any]) -> ReplicateKey:
    return ReplicateKey(variant_id=old.get("variant_id") or "default", task_id=old["task_id"], replicate=0)


def _round_trip(old: dict[str, Any]) -> dict[str, Any]:
    records = records_from_legacy(old, row=None, run_id="r", key=_key(old))
    return task_json_view(records)


def _messages(view: dict[str, Any]) -> list[dict[str, Any]]:
    return view["iterations"][0]["messages"]


@pytest.mark.parametrize(
    "block",
    [
        _block_of("text", 0, text="hello"),
        _block_of("thinking", 0, thinking="pondering", signature="sig"),
        _block_of("tool_use", 0, tool_use_id="toolu_1"),
        _block_of("tool_result", 0, text="the result", tool_use_id="toolu_1", is_error=True),
    ],
    ids=["text", "thinking", "tool_use", "tool_result"],
)
def test_every_block_kind_round_trips(block: dict[str, Any]) -> None:
    view = _round_trip(_old([_assistant([block])]))
    assert _messages(view)[0]["content_blocks"] == [block]


def test_text_blocks_split_by_a_tool_call_keep_their_own_text() -> None:
    """The fixture set has no such message, and indexing the parts by block sequence loses one."""
    blocks = [
        _block_of("text", 0, text="first"),
        _block_of("tool_use", 1, tool_use_id="toolu_1"),
        _block_of("text", 2, text="second"),
    ]
    view = _round_trip(_old([_assistant(blocks)]))
    assert _messages(view)[0]["content_blocks"] == blocks


def test_a_text_block_reads_its_part_when_the_block_carries_no_copy() -> None:
    """A reducer follows arch#records and puts a text block's text in the step's content parts only."""
    step = Step(
        step_id=1,
        source="agent",
        message=[ContentPart(type="text", text="first"), ContentPart(type="text", text="second")],
    )
    blocks = [Block(kind="text", sequence=0), Block(kind="tool_use", sequence=1), Block(kind="text", sequence=2)]
    assert [block["text"] for block in _blocks(blocks, step)] == ["first", None, "second"]


def test_a_sub_agent_message_keeps_its_parent_call() -> None:
    view = _round_trip(_old([_assistant([_block_of("text", 0, text="child")], parent_tool_use_id="toolu_parent")]))
    assert _messages(view)[0]["parent_tool_use_id"] == "toolu_parent"


def test_several_thinking_blocks_each_keep_their_own_text() -> None:
    blocks = [
        _block_of("thinking", 0, thinking="one", signature="s1"),
        _block_of("thinking", 1, thinking="two", signature="s2"),
    ]
    view = _round_trip(_old([_assistant(blocks)]))
    assert _messages(view)[0]["content_blocks"] == blocks


def test_a_turn_with_no_blocks_at_all_round_trips() -> None:
    view = _round_trip(_old([_assistant([])]))
    assert _messages(view)[0]["content_blocks"] == []
    assert _messages(view)[0]["tool_use_ids"] == []


@pytest.mark.parametrize(
    ("outcome", "final_status", "tool_calls", "max_turns"),
    [
        ("TOOL_CALL_CAP", "TOOL_CALLS_EXHAUSTED", True, False),
        ("MODEL_TURN_CAP", "MAX_TURNS_EXHAUSTED", False, True),
    ],
)
def test_each_cap_projects_under_its_own_name(
    outcome: str, final_status: str, tool_calls: bool, max_turns: bool
) -> None:
    """Each cap keeps the 0.12.7 CLI's name and flag."""
    view = task_json_view(
        Replicate(
            factories.task_plan(),
            factories.execution(outcome=Outcome(outcome)),
            None,
            (factories.grade(verdict="FAIL"),),
        ),
    )
    assert view["final_status"] == final_status
    assert (view["tool_calls_exhausted"], view["max_turns_exhausted"]) == (tool_calls, max_turns)


@pytest.mark.parametrize("outcome", sorted(set(Outcome) - NOT_IN_THE_STATUS_TABLE), ids=str)
def test_every_legacy_status_round_trips_to_its_outcome(outcome: Outcome) -> None:
    """Only ``final_status`` speaks: the cap flags and the early stop are cleared before the read."""
    view = task_json_view(
        Replicate(
            factories.task_plan(),
            factories.execution(outcome=outcome, started_at=factories.T0),
            None,
            (factories.grade(verdict="FAIL"),),
        ),
    )
    status_only = view | dict.fromkeys(views.CAP_FLAGS.values(), False) | {"early_stop": None}
    replicate = records_from_legacy(status_only, row=None, run_id="r", key=_key(status_only))
    assert replicate.execution.outcome is outcome
