"""What a turn of Antigravity steps folds to, and the decoder state a decode case cannot reach.

Every case that is lines in and facts out is a row of ``decode_cases.yaml``. What stays here is
what a row cannot say: the pure ``breakdown`` mapping and the tool-name map, the
``has_orphaned_tool_call`` and ``ended_on_a_reply`` state the host's close reads, a decoder used
again after ``finish``, a turn stored as turn 2, and a replay of the lines a turn stored (the
mapped calls, the windows, the folded usage).

Pricing and the tool-time union are the kernel's, and the runner owns the turn clock
(arch#turn-runner), so no case here tests them.
"""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path
from typing import Any

import pytest
from antigravity_steps import (
    agent_steps,
    call,
    extension,
    metered,
    replayed,
    step,
    step_line,
    steps_of,
    stored,
    usage,
    usage_payload,
)

from coder_eval.spi import (
    CANONICAL_TOOL_NAMES,
    Fact,
    GenerationEnded,
    GenerationStarted,
    ModelTurnStarted,
    Outcome,
    Usage,
    price_turn,
)
from coder_eval.testing import ReducerError, assert_identities
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_antigravity.contract import DEFAULT_MODEL, NATIVE_TO_CANONICAL, TOOL_NAMES
from coder_eval_antigravity.decode import AntigravityDecoder, breakdown


CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), AntigravityDecoder)


def _facts(decoder: AntigravityDecoder, *items: dict[str, Any], turn: int = 1) -> list[Fact]:
    """What one turn's stored lines decode to: `metered` over steps and the `usage` the SDK billed."""
    return [fact for payload in metered(*items) for fact in decoder.decode(stored(payload, turn=turn))]


def _of(facts: list[Fact], kind: type) -> list[Any]:
    return [fact for fact in facts if isinstance(fact, kind)]


def _bash(cid: str | None, command: str, **result: Any) -> dict[str, Any]:
    return call("run_command", cid, {"command_line": command, **result})


def _commands(trajectory: Any) -> dict[str, dict[str, Any]]:
    """Every call the replay folded, by id: its canonical name, arguments and observed result."""
    found: dict[str, dict[str, Any]] = {}
    for agent in agent_steps(trajectory):
        results = {result.source_call_id: result for result in (agent.observation.results if agent.observation else [])}
        for tool in agent.tool_calls or []:
            observed = results.get(tool.tool_call_id)
            found[tool.tool_call_id] = {
                "name": tool.function_name,
                "arguments": tool.arguments,
                "status": extension(observed).get("status") if observed is not None else None,
                "content": observed.content if observed is not None else None,
                "error": extension(observed).get("error_message") if observed is not None else None,
                "completed": extension(observed).get("execution_completed_at") if observed is not None else None,
            }
    return found


def _entry(trajectory: Any) -> dict[str, Any]:
    (turn,) = extension(trajectory)["turns"]
    return dict(turn)


def _blocks(agent: Any) -> list[tuple[str, str | None]]:
    return [(block["kind"], block.get("content") or block.get("tool_use_id")) for block in extension(agent)["blocks"]]


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, AntigravityDecoder())


class TestTheTokenMapping:
    def test_to_token_usage_maps_gemini_buckets(self) -> None:
        """uncached = prompt - cached, cache_read = cached, output = candidates + thoughts
        (ADR 0018#antigravity-fresh-input-excludes-cache)."""
        mapped = breakdown(usage(1000, 200, 50, 30))
        assert mapped == Usage(uncached_input=800, output=80, cache_read=200, reasoning=30)

    def test_cache_creation_is_absent_never_zero(self) -> None:
        """Gemini bills no cache-write fee, so the bucket is unmeasured on every report (R04)."""
        assert breakdown(usage(1000, 200, 50, 30)).cache_creation is None

    def test_to_token_usage_handles_missing_fields(self) -> None:
        """A report that names no count is unmeasured throughout, never a fabricated zero."""
        assert breakdown({}) == Usage()

    def test_a_bucket_the_report_leaves_out_is_unmeasured_rather_than_zero(self) -> None:
        """The SDK spells every count it reports, zeros included, so an absent one is nobody's count."""
        partial = {"prompt_token_count": 100, "cached_content_token_count": 0, "candidates_token_count": 5}
        assert breakdown(partial) == Usage(uncached_input=100, output=None, cache_read=0, reasoning=None)

    def test_a_cache_larger_than_the_prompt_leaves_the_fresh_input_unmeasured(self) -> None:
        """The prompt holds the cached tokens, so a larger cache means the SDK counts otherwise: neither
        a negative count nor 0 (R04)."""
        mapped = breakdown(usage(10, 20, 1, 0))
        assert (mapped.uncached_input, mapped.cache_read) == (None, 20)

    def test_a_cache_equal_to_the_prompt_is_a_measured_zero_fresh_input(self) -> None:
        mapped = breakdown(usage(20, 20, 1, 0))
        assert (mapped.uncached_input, mapped.cache_read) == (0, 20)

    @pytest.mark.parametrize("value", [math.nan, math.inf, -5, True, "12", None])
    def test_a_count_no_bucket_can_hold_is_unmeasured_rather_than_a_crash(self, value: Any) -> None:
        """``json.loads`` reads a bare ``NaN``; a bucket cannot be negative, and a bool is not a count."""
        mapped = breakdown({**usage(1000, 200, 50, 30), "thoughts_token_count": value})
        assert mapped == Usage(uncached_input=800, output=None, cache_read=200, reasoning=None)

    def test_a_bad_input_count_leaves_only_its_own_bucket_unmeasured(self) -> None:
        mapped = breakdown({**usage(1000, 200, 50, 30), "prompt_token_count": math.nan})
        assert mapped == Usage(uncached_input=None, output=80, cache_read=200, reasoning=30)

    def test_a_bad_cached_count_leaves_the_fresh_input_unmeasured_too(self) -> None:
        """The fresh input is the prompt less the cache, so an unmeasured cache is never read as 0."""
        mapped = breakdown({**usage(1000, 200, 50, 30), "cached_content_token_count": math.nan})
        assert mapped == Usage(uncached_input=None, output=80, cache_read=None, reasoning=30)

    @pytest.mark.parametrize(
        "model",
        [
            "gemini-3.1-pro-preview",
            "gemini-3.1-pro-preview-customtools",
            "gemini-3-pro-preview",
            "gemini-3.8-flash",
            "gemini-3.7-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.1-flash-lite-preview",
            "gemini-3-flash-preview",
            DEFAULT_MODEL,
        ],
    )
    def test_gemini_models_are_priced(self, model: str) -> None:
        """The harness reports no cost, so ``max_usd`` needs the rate card to price every model it runs."""
        cost = price_turn(Usage(uncached_input=1000, output=1000, cache_read=0), reported_usd=None, models=(model,))
        assert cost.usd is not None
        assert cost.usd > 0


class TestTheToolNames:
    def test_tool_name_map_covers_core_builtins(self) -> None:
        assert NATIVE_TO_CANONICAL["run_command"] == "Bash"
        assert NATIVE_TO_CANONICAL["create_file"] == "Write"
        assert NATIVE_TO_CANONICAL["edit_file"] == "Edit"
        assert NATIVE_TO_CANONICAL["view_file"] == "Read"

    def test_tool_names_cover_the_canonical_vocabulary(self) -> None:
        assert set(TOOL_NAMES.names) == CANONICAL_TOOL_NAMES
        assert "Finish" not in TOOL_NAMES.names
        assert TOOL_NAMES.names["Bash"] == ("run_command",)
        assert TOOL_NAMES.names["AskUserQuestion"] == ("ask_question",)


class TestTheSteps:
    def test_communicate_maps_steps_to_turn_record(self) -> None:
        """A think, edit, run, respond stream: mapped calls, summed tokens and the final reply."""
        trajectory = replayed(
            metered(
                step("THINKING", "DONE", thinking="planning"),
                usage(1000, 0, 10, 20),
                step(
                    "TOOL_CALL",
                    "ACTIVE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[call("edit_file", "t1", {"file_path": "hello.py"})],
                    content="Create hello.py",
                ),
                step(
                    "TOOL_CALL",
                    "DONE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[call("edit_file", "t1", {"file_path": "hello.py", "diff_block": "+print('hi')"})],
                ),
                step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t2", "python hello.py")]),
                step(
                    "TOOL_CALL",
                    "DONE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[_bash("t2", "python hello.py", exit_code=0, combined_output="hi")],
                ),
                usage(1200, 0, 15, 5),
                step("TEXT_RESPONSE", "DONE", content="All done.", content_delta="All done."),
                usage(1300, 0, 30, 0),
            )
        )
        entry = _entry(trajectory)
        commands = _commands(trajectory)
        assert entry["outcome"] == "COMPLETED"
        assert entry["agent_output"] == "All done."
        assert [found["name"] for found in commands.values()] == ["Edit", "Bash"]
        assert commands["t2"]["status"] == "success"
        assert commands["t2"]["arguments"] == {"command": "python hello.py"}
        assert commands["t1"]["arguments"] == {"file_path": "hello.py"}
        assert entry["usage"]["output"] == (10 + 20) + (15 + 5) + (30 + 0)
        assert entry["usage"]["uncached_input"] == 1000 + 1200 + 1300
        assert entry["assistant_turns"] == 3
        assert [extension(agent)["message_id"] for agent in agent_steps(trajectory)] == [
            "antigravity-1-msg-0",
            "antigravity-1-msg-1",
            "antigravity-1-msg-2",
        ]
        assert_identities(trajectory)


class TestTheOrphanTest:
    def test_has_orphaned_tool_call_detects_active_vs_other_statuses(self) -> None:
        """An allowlist on ACTIVE: a call stuck WAITING_FOR_USER, CANCELED or UNKNOWN never finishes alone."""

        def last_seen(status: str) -> AntigravityDecoder:
            decoder = AntigravityDecoder()
            decoder.decode(
                step_line(step("TOOL_CALL", status, target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "x")]))
            )
            return decoder

        assert AntigravityDecoder().has_orphaned_tool_call is False
        assert last_seen("ACTIVE").has_orphaned_tool_call is True
        assert last_seen("DONE").has_orphaned_tool_call is False
        for stuck in ("WAITING_FOR_USER", "CANCELED", "UNKNOWN"):
            assert last_seen(stuck).has_orphaned_tool_call is False, stuck
        both = last_seen("DONE")
        both.decode(step_line(step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t2", "y")])))
        assert both.has_orphaned_tool_call is True

    @pytest.mark.parametrize(
        ("native", "args", "orphaned"),
        [
            ("run_command", {"command_line": "sleep 617"}, True),
            ("view_file", {"absolute_path": "/w/big.log"}, False),
            ("invoke_subagent", {"prompt": "write it"}, False),
            ("create_file", {"path": "/w/a.txt"}, False),
        ],
        ids=["run_command", "view_file", "invoke_subagent", "create_file"],
    )
    def test_only_a_run_command_is_a_backgrounded_job(
        self, decoder: AntigravityDecoder, native: str, args: dict[str, Any], orphaned: bool
    ) -> None:
        """Only a command can be put in the background; another call left ACTIVE is no job to wait on."""
        _facts(decoder, step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[call(native, "t1", args)]))
        assert decoder.has_orphaned_tool_call is orphaned

    def test_a_closed_call_seen_active_again_is_no_orphan(self, decoder: AntigravityDecoder) -> None:
        """Closure is authoritative over the last-seen status, so a stale re-yield cannot re-arm the poll."""
        _facts(
            decoder,
            step("TOOL_CALL", "DONE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "x", exit_code=0)]),
            step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "x")]),
        )
        assert decoder.has_orphaned_tool_call is False

    def test_an_orphan_is_swept_unresolved_with_no_completion(self) -> None:
        """A call still ACTIVE at the end keeps its start and gains no end and no error."""
        trajectory = replayed(
            metered(
                step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("bg1", "sleep 999")]),
                step(
                    "TEXT_RESPONSE",
                    "DONE",
                    content="backgrounded",
                    content_delta="backgrounded",
                ),
                usage(90, 0, 10, 0),
            )
        )
        orphan = _commands(trajectory)["bg1"]
        assert (orphan["status"], orphan["completed"], orphan["error"]) == ("unknown", None, None)
        (agent,) = agent_steps(trajectory)
        assert _blocks(agent) == [("tool_use", "bg1"), ("text", None)]
        assert [found.tool_call_id for found in agent.tool_calls or []] == ["bg1"]
        assert_identities(trajectory)


class TestTheLastStep:
    """Whether the model's turn ended on a finished reply: the host's close reads it (arch#antigravity)."""

    def test_a_finished_reply_after_a_backgrounded_call_is_the_end(self, decoder: AntigravityDecoder) -> None:
        _facts(decoder, _active_bash("bg1"), *_finished_reply())
        assert (decoder.has_orphaned_tool_call, decoder.ended_on_a_reply) == (True, True)

    @pytest.mark.parametrize(
        "last",
        [
            step("TEXT_RESPONSE", "ACTIVE", content_delta="still wri"),
            step("THINKING", "ACTIVE", thinking="hm"),
            step("TEXT_RESPONSE", "DONE", source="SYSTEM", content="note"),
            step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t2", "ls")]),
        ],
        ids=["reply-streaming", "thinking", "system-step", "new-call"],
    )
    def test_any_later_step_is_not_the_end(self, decoder: AntigravityDecoder, last: dict[str, Any]) -> None:
        _facts(decoder, _active_bash("bg1"), *_finished_reply(), last)
        assert decoder.ended_on_a_reply is False

    def test_a_re_sent_running_call_keeps_the_end_and_adds_no_fact(self, decoder: AntigravityDecoder) -> None:
        """The SDK re-sends a running call's step while its job runs; the model's turn is still over."""
        _facts(decoder, _active_bash("bg1"), *_finished_reply())
        assert _facts(decoder, _active_bash("bg1"), _active_bash("bg1")) == []
        assert (decoder.has_orphaned_tool_call, decoder.ended_on_a_reply) == (True, True)

    def test_no_step_is_no_reply(self) -> None:
        assert AntigravityDecoder().ended_on_a_reply is False

    def test_finish_resets_it(self, decoder: AntigravityDecoder) -> None:
        _facts(decoder, *_finished_reply())
        decoder.finish(Outcome.COMPLETED)
        assert decoder.ended_on_a_reply is False


def _active_bash(cid: str) -> dict[str, Any]:
    return step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash(cid, "sleep 999")])


def _finished_reply() -> list[dict[str, Any]]:
    return [step("TEXT_RESPONSE", "DONE", content="started", content_delta="started"), usage(10, 0, 1, 0)]


class TestTheGenerations:
    def test_a_generation_billed_before_its_call_finishes_still_names_the_call(self) -> None:
        """The SDK reports a tool generation's usage on an ACTIVE step, before the call's own DONE.

        Measured on the pinned SDK against ``gemini-3.5-flash-lite``. The call belongs to the
        generation the model emitted it in, so its ``tool_use`` block is recorded where the call is
        first seen; 0.12.7 records it at DONE, which puts it on the NEXT generation.
        """
        trajectory = replayed(
            metered(
                step(
                    "TOOL_CALL",
                    "ACTIVE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[_bash("s1", "echo hi")],
                    step_index=1,
                ),
                step(
                    "TOOL_CALL",
                    "ACTIVE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[_bash("s1", "echo hi")],
                    step_index=1,
                ),
                usage(13386, 0, 142, 0),
                step(
                    "TOOL_CALL",
                    "DONE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[_bash("s1", "echo hi", exit_code=0, combined_output="hi")],
                    step_index=1,
                ),
                step(
                    "TEXT_RESPONSE",
                    "DONE",
                    content="DONE",
                    content_delta="DONE",
                    step_index=2,
                ),
                usage(13561, 0, 1, 0),
            )
        )
        first, second = agent_steps(trajectory)
        assert _blocks(first) == [("tool_use", "s1")]
        assert _blocks(second) == [("text", None)]
        assert (first.tool_calls or [])[0].tool_call_id == "s1"
        assert_identities(trajectory)

    def test_a_user_source_text_step_is_not_assistant_text(self) -> None:
        """The prompt echo adds no text block and no streamed text; the reply after it does."""
        trajectory = replayed(
            metered(
                step("TEXT_RESPONSE", "DONE", source="USER", target="UNKNOWN", content="do it", content_delta="do it"),
                step("TEXT_RESPONSE", "DONE", content="DONE.", content_delta="DONE."),
                usage(100, 0, 5, 0),
            )
        )
        (agent,) = agent_steps(trajectory)
        assert _blocks(agent) == [("text", None)]
        assert [part.text for part in agent.message] == ["DONE."]
        assert _entry(trajectory)["agent_output"] == "DONE."

    def test_a_no_op_flush_does_not_move_the_mark(self) -> None:
        """A usage report that moved no token and closes no block leaves the open generation alone."""
        empty = step("THINKING", "DONE")
        opening = step("THINKING", "ACTIVE", thinking="...")
        real = step("THINKING", "DONE", thinking="real")
        without = replayed(metered(opening, real, usage(100, 0, 5, 5)), at_ms=[100, 1000])
        with_empty = replayed(
            metered(opening, empty, usage(0, 0, 0, 0), real, usage(100, 0, 5, 5)), at_ms=[100, 500, 1000]
        )
        (alone,) = agent_steps(without)
        (kept,) = agent_steps(with_empty)
        assert extension(kept)["started_at"] == extension(alone)["started_at"]
        assert extension(kept)["generation_ms"] == extension(alone)["generation_ms"] == 900.0


class TestCumulativeReadings:
    """A ``coder_eval/usage`` reading is the conversation's running total; each rise is one report
    (arch#antigravity)."""

    def test_after_finish_a_turn_s_first_reading_is_its_baseline(self, decoder: AntigravityDecoder) -> None:
        _facts(decoder, usage(100, 0, 10, 0))
        decoder.finish(Outcome.COMPLETED)
        assert decoder.decode(stored(usage_payload(usage(900, 0, 90, 0)))) == []

    def test_a_replayed_turn_totals_the_sum_of_its_rises(self) -> None:
        trajectory = replayed(
            metered(
                step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("s1", "echo hi")]),
                usage(1000, 200, 40, 10),
                step(
                    "TOOL_CALL",
                    "DONE",
                    target="TARGET_ENVIRONMENT",
                    tool_calls=[_bash("s1", "echo hi", exit_code=0, combined_output="hi")],
                ),
                step("TEXT_RESPONSE", "DONE", content="DONE", content_delta="DONE"),
                usage(1100, 1000, 5, 0),
            )
        )
        assert _entry(trajectory)["usage"] == {
            "uncached_input": 900,
            "output": 55,
            "cache_read": 1200,
            "reasoning": 10,
        }
        assert [_blocks(agent) for agent in agent_steps(trajectory)] == [[("tool_use", "s1")], [("text", None)]]
        assert_identities(trajectory)

    def test_a_rise_whose_cache_exceeds_its_prompt_crashes_the_turn(self) -> None:
        """The contract reports usage per generation, so the reducer refuses a fresh input the decoder
        could not measure rather than book a made-up one (ADR 0018#antigravity-fresh-input-excludes-cache)."""
        stream = metered(step("TEXT_RESPONSE", "DONE", content="DONE", content_delta="DONE"), usage(100, 200, 5, 0))
        with pytest.raises(ReducerError, match="uncached_input=None"):
            replayed(stream)


class TestTheWindows:
    def test_generation_window_is_measured_not_zero(self) -> None:
        trajectory = replayed(
            metered(
                step("THINKING", "ACTIVE", thinking="first"),
                step("THINKING", "DONE", thinking="first"),
                usage(100, 0, 5, 5),
                step("THINKING", "DONE", thinking="second"),
                usage(120, 0, 6, 4),
            )
        )
        windows = [extension(agent) for agent in agent_steps(trajectory)]
        assert all(found["generation_ms"] is not None and found["generation_ms"] > 0 for found in windows)

    def test_consecutive_windows_chain_end_to_start(self) -> None:
        """Generation n+1 opens where generation n closed: its mark is the previous cut."""
        trajectory = replayed(
            metered(
                step("THINKING", "ACTIVE", thinking="a"),
                step("THINKING", "DONE", thinking="a"),
                usage(100, 0, 5, 5),
                step("THINKING", "DONE", thinking="b"),
                usage(100, 0, 5, 5),
                step("TEXT_RESPONSE", "DONE", content="c", content_delta="c"),
                usage(100, 0, 5, 0),
            )
        )
        windows = [
            (extension(agent)["started_at"], extension(agent)["completed_at"]) for agent in agent_steps(trajectory)
        ]
        assert len(windows) == 3
        for earlier, later in itertools.pairwise(windows):
            assert later[0] == earlier[1]

    def test_tool_execution_is_subtracted_from_the_window(self) -> None:
        """A tool that runs inside a generation is not model time; this harness interleaves the two."""
        trajectory = replayed(
            metered(
                step("THINKING", "ACTIVE", thinking="..."),
                step("THINKING", "DONE", thinking="plan"),
                usage(100, 0, 5, 5),
                step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "t1")]),
                step("TOOL_CALL", "DONE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "t1", exit_code=0)]),
                step("TEXT_RESPONSE", "DONE", content="done", content_delta="done"),
                usage(200, 0, 10, 0),
            ),
            at_ms=[50, 100, 300, 400, 1000],
        )
        _, second = agent_steps(trajectory)
        assert extension(second)["generation_ms"] == pytest.approx(900.0 - 100.0)

    def test_generation_and_tool_time_account_for_the_turn(self) -> None:
        """Head, generation, tool and tail tile the turn's own bracket, the identities the kernel checks."""
        trajectory = replayed(
            metered(
                step("THINKING", "DONE", thinking="plan"),
                usage(100, 0, 5, 5),
                step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "ls")]),
                step("TOOL_CALL", "DONE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "ls", exit_code=0)]),
                step("TEXT_RESPONSE", "DONE", content="done", content_delta="done"),
                usage(200, 0, 10, 0),
            )
        )
        assert _entry(trajectory)["timing"]["generation_ms"] > 0
        assert_identities(trajectory)

    def test_the_first_step_moves_the_mark_off_the_turn_entry_stamp(self) -> None:
        """The dispatch before the first model step is head, not the first generation."""
        trajectory = replayed(
            metered(
                step("THINKING", "ACTIVE", thinking="..."),
                step("THINKING", "DONE", thinking="plan"),
                usage(1, 0, 1, 0),
            ),
            at_ms=[900, 2000],
        )
        (agent,) = agent_steps(trajectory)
        assert extension(agent)["generation_ms"] == pytest.approx(1100.0)
        assert _entry(trajectory)["timing"]["head_ms"] == pytest.approx(900.0)

    def test_a_later_step_does_not_move_it(self) -> None:
        trajectory = replayed(
            metered(
                step("THINKING", "ACTIVE", thinking="..."),
                step("THINKING", "ACTIVE", thinking="more"),
                step("THINKING", "DONE", thinking="plan"),
                usage(1, 0, 1, 0),
            ),
            at_ms=[900, 5000, 6000],
        )
        (agent,) = agent_steps(trajectory)
        assert extension(agent)["generation_ms"] == pytest.approx(6000.0 - 900.0)

    def test_a_non_model_step_does_not_seed_the_window(self) -> None:
        """A SYSTEM or USER step before the model spoke opens no window."""
        trajectory = replayed(
            metered(
                step("SYSTEM_MESSAGE", "DONE", source="SYSTEM", content="compacting"),
                step("THINKING", "ACTIVE", thinking="..."),
                step("THINKING", "DONE", thinking="plan"),
                usage(1, 0, 1, 0),
            ),
            at_ms=[400, 900, 2000],
        )
        (agent,) = agent_steps(trajectory)
        assert extension(agent)["generation_ms"] == pytest.approx(1100.0)


class TestTheEndOfTheTurn:
    def test_finish_resets_every_per_turn_buffer(self, decoder: AntigravityDecoder) -> None:
        _facts(decoder, step("TOOL_CALL", "ACTIVE", target="TARGET_ENVIRONMENT", tool_calls=[_bash("t1", "sleep 9")]))
        assert decoder.has_orphaned_tool_call
        decoder.finish(Outcome.COMPLETED)
        assert not decoder.has_orphaned_tool_call
        again = _facts(decoder, step("TEXT_RESPONSE", "DONE", content="x"), usage(1, 0, 1, 0))
        assert _of(again, ModelTurnStarted)[0].turn_id == "antigravity-1-msg-0"

    def test_an_unbilled_flush_folds_as_unmeasured_through_the_replay(self) -> None:
        trajectory = replayed(steps_of(step("THINKING", "DONE", thinking="unbilled")))
        (agent,) = agent_steps(trajectory)
        assert extension(agent)["usage"] == {}, "no reading at all: every token count is unmeasured, never 0"
        assert _entry(trajectory)["outcome"] == "COMPLETED"

    def test_the_message_ids_follow_the_turn_the_line_was_stored_on(self, decoder: AntigravityDecoder) -> None:
        facts = _facts(decoder, step("TEXT_RESPONSE", "DONE", content="x"), usage(1, 0, 1, 0), turn=2)
        assert [fact.message_id for fact in _of(facts, GenerationEnded)] == ["antigravity-2-msg-0"]
        assert _of(facts, GenerationStarted) == [GenerationStarted()]

    def test_the_serialised_step_is_what_a_replay_reads(self) -> None:
        """The line is JSON the SDK's own dump produced, so the stored bytes round-trip unchanged.

        Each SDK enum is stored as its value, so a decoder (and a decode case) reads a plain string.
        """
        dumped = step("TOOL_CALL", "DONE", target="TARGET_ENVIRONMENT", content="x")
        assert json.loads(json.dumps(dumped)) == dumped
        assert (dumped["type"], dumped["status"], dumped["target"]) == ("TOOL_CALL", "DONE", "TARGET_ENVIRONMENT")
