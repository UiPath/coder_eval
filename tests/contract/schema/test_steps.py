"""The shared ATIF step builders: what the migration and the reducer both build.

``tests/contract/schema/test_task_json_view_parity.py`` over the 22 replicates is the sensor
that lifting these out of ``pipeline/legacy/steps.py`` changed nothing; this pins each builder on its own.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from coder_eval.schema.records import steps as build
from coder_eval.schema.records.atif import AtifAgent, Trajectory
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    Block,
    ObservationExtension,
    SimulatorInfo,
    SystemStepExtension,
    ToolCallExtension,
    UserStepExtension,
    extension_of,
)


T0 = datetime(2026, 2, 27, 12, 0, 0)  # noqa: DTZ001 — naive UTC, the one stamp basis


class TestUserStep:
    def test_a_turn_prompt_carries_no_simulator(self) -> None:
        step = build.user_step(turn=1, attempt=1, message="do the thing", at=T0)
        extension = extension_of(step.extra, UserStepExtension)
        assert step.source == "user"
        assert step.message == "do the thing"
        assert extension is not None
        assert extension.simulator is None
        assert step.timestamp == "2026-02-27T12:00:00Z"

    def test_a_simulated_utterance_carries_its_simulator(self) -> None:
        step = build.user_step(
            turn=2,
            attempt=1,
            message="and now this",
            raw_text="and now this<<<END>>>",
            simulator=SimulatorInfo(model="haiku", input_tokens=5, output_tokens=2),
            started_at=T0,
            generation_ms=30.0,
        )
        extension = extension_of(step.extra, UserStepExtension)
        assert extension is not None
        assert extension.simulator is not None
        assert extension.simulator.model == "haiku"
        assert extension.raw_text == "and now this<<<END>>>"
        assert extension.generation_ms == pytest.approx(30.0)


class TestAgentStep:
    def test_a_text_block_becomes_a_content_part(self) -> None:
        step = build.agent_step(turn=1, attempt=1, blocks=[(Block(kind="text", sequence=0), "hello")])
        assert [part.text for part in step.message] == ["hello"]

    def test_a_thinking_block_becomes_reasoning_and_keeps_its_own_text(self) -> None:
        block = Block(kind="thinking", sequence=0, signature="sig")
        step = build.agent_step(turn=1, attempt=1, blocks=[(block, "let me see")])
        extension = extension_of(step.extra, AgentStepExtension)
        assert step.reasoning_content == "let me see"
        assert extension is not None
        assert extension.blocks[0].content == "let me see"
        assert extension.blocks[0].signature == "sig"

    def test_a_text_blocks_text_is_not_copied_onto_the_block(self) -> None:
        """One fact, one home: the ``ContentPart`` is where a text block's text lives."""
        step = build.agent_step(turn=1, attempt=1, blocks=[(Block(kind="text", sequence=0), "hello")])
        extension = extension_of(step.extra, AgentStepExtension)
        assert extension is not None
        assert extension.blocks[0].content is None

    def test_a_tool_result_keeps_its_text_on_the_block(self) -> None:
        block = Block(kind="tool_result", sequence=0, tool_use_id="c1", is_error=True)
        step = build.agent_step(turn=1, attempt=1, blocks=[(block, "it failed")])
        extension = extension_of(step.extra, AgentStepExtension)
        assert extension is not None
        assert extension.blocks[0].content == "it failed"
        assert extension.blocks[0].is_error is True

    def test_the_thread_and_the_parent_call_reach_the_extension(self) -> None:
        step = build.agent_step(turn=1, attempt=1, thread_id="t1", parent_tool_call_id="agent-1")
        extension = extension_of(step.extra, AgentStepExtension)
        assert extension is not None
        assert (extension.thread_id, extension.parent_tool_call_id) == ("t1", "agent-1")

    def test_the_metrics_are_the_whole_prompt(self) -> None:
        usage = Usage(uncached_input=10, cache_creation=2, cache_read=8, output=5)
        step = build.agent_step(turn=1, attempt=1, usage=usage)
        assert step.metrics is not None
        assert step.metrics.prompt_tokens == 20
        assert step.metrics.completion_tokens == 5
        assert step.metrics.cached_tokens == 8

    def test_a_harness_that_reported_nothing_gets_no_metrics(self) -> None:
        assert build.agent_step(turn=1, attempt=1, usage=Usage()).metrics is None

    def test_a_measured_zero_still_produces_metrics(self) -> None:
        metrics = build.agent_step(turn=1, attempt=1, usage=Usage(output=0)).metrics
        assert metrics is not None
        assert metrics.completion_tokens == 0


class TestSyntheticAgentStep:
    def test_it_has_no_stamp_and_no_blocks(self) -> None:
        """Which is what tells the projection it was never a delivered message."""
        step = build.synthetic_agent_step(turn=1, attempt=1)
        extension = extension_of(step.extra, AgentStepExtension)
        assert step.message == []
        assert extension is not None
        assert extension.started_at is None
        assert extension.blocks == []


class TestCompactionStep:
    def test_it_round_trips_as_a_system_step_with_its_marker_and_its_extension(self) -> None:
        """The RFC's context-management convention on ``extra``, beside the typed extension."""
        extension = SystemStepExtension(turn=2, thread_id="t1", trigger="manual", pre_tokens=42170, post_tokens=3798)
        step = build.compaction_step(extension, at=T0)
        trajectory = Trajectory(agent=AtifAgent(name="claude-code", version="1"), steps=[step])
        stored = Trajectory.model_validate_json(trajectory.model_dump_json()).steps[0]
        assert stored.source == "system"
        assert stored.timestamp == "2026-02-27T12:00:00Z"
        assert stored.observation is None, "neither CLI reports the summary on its boundary line"
        assert stored.extra is not None
        assert stored.extra[build.CONTEXT_MANAGEMENT_KEY] == build.COMPACTION_MARKER
        assert extension_of(stored.extra, SystemStepExtension) == extension

    def test_an_unreported_count_stays_unmeasured(self) -> None:
        step = build.compaction_step(SystemStepExtension(turn=1), at=None)
        extension = extension_of(step.extra, SystemStepExtension)
        assert extension is not None
        assert (extension.trigger, extension.pre_tokens, extension.post_tokens) == (None, None, None)
        assert step.timestamp is None


class TestToolCallAndResult:
    def test_the_call_carries_both_names_and_its_stamps(self) -> None:
        call = build.tool_call(
            call_id="c1",
            canonical="Bash",
            native="shell",
            arguments={"command": "ls"},
            sequence=3,
            assistant_turn_index=1,
            issued_at=T0,
        )
        extension = extension_of(call.extra, ToolCallExtension)
        assert call.function_name == "Bash", "ATIF's own field carries the canonical name"
        assert extension is not None
        assert (extension.canonical_name, extension.native_name) == ("Bash", "shell")
        assert (extension.sequence, extension.assistant_turn_index) == (3, 1)
        assert extension.issued_at == T0

    def test_a_call_with_no_name_at_all_is_unknown(self) -> None:
        assert build.tool_call(call_id="c1", canonical=None, native=None, arguments={}).function_name == "unknown"

    def test_the_result_carries_its_status_and_its_stamps(self) -> None:
        result = build.observation_result(
            call_id="c1", content="ok", status="error", duration_ms=12.0, error_message="boom"
        )
        extension = extension_of(result.extra, ObservationExtension)
        assert result.source_call_id == "c1"
        assert extension is not None
        assert (extension.status, extension.error_message) == ("error", "boom")
        assert extension.duration_ms == pytest.approx(12.0)


def test_attach_puts_a_call_and_its_result_on_one_step() -> None:
    step = build.attach(
        build.agent_step(turn=1, attempt=1),
        [build.tool_call(call_id="c1", canonical="Bash", native="Bash", arguments={})],
        [build.observation_result(call_id="c1", status="success")],
    )
    assert step.tool_calls is not None
    assert step.observation is not None
    assert step.tool_calls[0].tool_call_id == step.observation.results[0].source_call_id


def test_every_builder_leaves_the_step_id_for_its_caller() -> None:
    """ATIF numbers steps over the whole trajectory, which only the assembler knows."""
    for step in (
        build.user_step(turn=1, attempt=1, message="go"),
        build.agent_step(turn=1, attempt=1),
        build.synthetic_agent_step(turn=1, attempt=1),
        build.compaction_step(SystemStepExtension(turn=1), at=None),
    ):
        assert step.step_id == build.PLACEHOLDER_STEP_ID
