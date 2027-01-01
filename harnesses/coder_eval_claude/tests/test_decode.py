"""`ClaudeDecoder` over the line shapes a real Claude Code 2.1.278 turn produced.

Every case that is lines in and facts out is a row of ``decode_cases.yaml``; what the recorded
streams decode and replay to is ``tests/contract/harness/claude/*.expected.json``. What stays here
is what a row cannot say: a ``finish`` that must reset the decoder before more lines (the
refused-credential latch among them), two runs compared, and the pure ``lines`` helpers.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from coder_eval.spi import (
    CostReported,
    ErrorCategory,
    Fact,
    GenerationEnded,
    GenerationStarted,
    HarnessError,
    HarnessLine,
    Outcome,
    ProviderRetried,
    ProviderRetry,
    ToolEnded,
    TurnEnded,
    Usage,
    UsageTotal,
)
from coder_eval.testing import agent_extension, replay, stored_stream
from coder_eval.testing.goldens import DecodeCase, assert_decode_case, decode_cases
from coder_eval_claude import lines
from coder_eval_claude.decode import ClaudeDecoder
from coder_eval_claude.harness import ClaudeHarness
from coder_eval_claude.lines import REFUSED_CREDENTIAL, distribute_output, snapshot


MODEL = "claude-haiku-4-5-20251001"
SESSION = "ad1269b5-dac6-4404-8d02-1c674f48f05c"
MESSAGE = "msg_011CfEmrg6trJiid2MWP7qma"
CASES = decode_cases(Path(__file__).with_name("decode_cases.yaml"), ClaudeDecoder)


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_a_decode_case(case: DecodeCase) -> None:
    assert_decode_case(case, ClaudeDecoder())


def usage(inp: int = 10, creation: int = 10156, read: int = 13689, out: int = 3) -> dict[str, Any]:
    """The four buckets an Anthropic usage object always names, as the CLI writes them."""
    return {
        "input_tokens": inp,
        "cache_creation_input_tokens": creation,
        "cache_read_input_tokens": read,
        "output_tokens": out,
    }


def assistant(*, content: list[dict[str, Any]], message_id: str | None = MESSAGE, **fields: Any) -> dict[str, Any]:
    message: dict[str, Any] = {
        "model": fields.pop("model", MODEL),
        "type": "message",
        "role": "assistant",
        "content": content,
        "stop_reason": fields.pop("stop_reason", None),
        "usage": fields.pop("usage", usage()),
    }
    if message_id is not None:
        message["id"] = message_id
    return {"type": "assistant", "message": message, "parent_tool_use_id": fields.pop("thread", None), **fields}


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def result(**fields: Any) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": fields.pop("subtype", "success"),
        "is_error": fields.pop("is_error", False),
        "num_turns": fields.pop("num_turns", 2),
        "session_id": SESSION,
        "stop_reason": fields.pop("stop_reason", "end_turn"),
        "result": fields.pop("result", "DONE"),
        "duration_ms": 3690,
        "api_error_status": fields.pop("api_error_status", None),
        **fields,
    }


LineFactory = Callable[..., HarnessLine]


def read(decoder: ClaudeDecoder, line: LineFactory, *payloads: dict[str, Any]) -> list[Fact]:
    facts: list[Fact] = []
    for payload in payloads:
        facts += decoder.decode(line(payload))
    return facts


def only(facts: list[Fact], kind: type) -> list[Any]:
    return [fact for fact in facts if isinstance(fact, kind)]


class TestWhenAMessageSettles:
    def test_finish_reads_the_same_whatever_outcome_it_is_given(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        """A live turn and its own replay hand `finish` different outcomes (arch#turn-runner)."""
        read(decoder, line, assistant(content=[text_block("hi")]))
        completed = list(decoder.finish(Outcome.COMPLETED))
        read(decoder, line, assistant(content=[text_block("hi")]))
        assert list(decoder.finish(Outcome.CRASHED)) == completed

    def test_finish_leaves_a_clean_decoder_for_the_next_turn(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        read(decoder, line, assistant(content=[text_block("hi")]), result())
        assert list(decoder.finish(Outcome.COMPLETED)) == []
        ended = only(read(decoder, line, assistant(content=[text_block("again")]), result()), TurnEnded)[0]
        assert ended.assistant_turns == 1, "the line count restarts with the turn"


class TestTheTokenSplit:
    def test_a_negative_thinking_count_is_unmeasured(self) -> None:
        details = {"output_tokens": 4, "output_tokens_details": {"thinking_tokens": -1}}
        assert snapshot(details).reasoning is None

    def test_a_whole_number_written_as_a_float_is_its_count(self) -> None:
        assert snapshot({"input_tokens": 3.0}).uncached_input == 3

    @pytest.mark.parametrize(
        ("total", "weights", "expected"),
        [
            (179, [10, 26], [50, 129]),
            (179, [10, 20, 30], [30, 60, 89]),
            (0, [10, 26], [0, 0]),
            (7, [0, 0], [4, 3]),
            (5, [], []),
            (-1, [3], [0]),
        ],
    )
    def test_the_split_sums_exactly(self, total: int, weights: list[int], expected: list[int]) -> None:
        assert distribute_output(total, weights) == expected


class TestADeepToolResult:
    def test_a_result_that_nests_past_the_parsers_depth_is_text(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        call = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "x"}}
        deep = {"tool_use_id": "toolu_1", "type": "tool_result", "content": "[" * 10000, "is_error": False}
        reply = {"type": "user", "message": {"role": "user", "content": [deep]}, "parent_tool_use_id": None}
        [ended] = only(read(decoder, line, assistant(content=[call]), reply), ToolEnded)
        assert ended.result_data is None


class TestTheErrorTable:
    def test_the_code_does_not_outlive_its_turn(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        read(
            decoder,
            line,
            assistant(content=[text_block("no")], error="billing_error", is_api_error_message=True),
            result(is_error=True, api_error_status=400, result="no"),
        )
        decoder.finish(Outcome.CRASHED)
        facts = read(
            decoder,
            line,
            assistant(content=[text_block("hi")]),
            result(is_error=True, api_error_status=500, result="overloaded"),
        )
        assert only(facts, HarnessError)[0].kind is ErrorCategory.AGENT_CRASH


class TestTheRequestId:
    """The provider's request id of the last API-error line rides on the `HarnessError`."""

    def test_the_id_does_not_outlive_its_attempt(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        read(
            decoder,
            line,
            assistant(content=[text_block("no")], error="billing_error", is_api_error_message=True, request_id="req_1"),
            result(is_error=True, api_error_status=400, result="no"),
        )
        decoder.finish(Outcome.CRASHED)
        facts = decoder.decode(line(result(is_error=True, api_error_status=500, result="overloaded")))
        assert only(facts, HarnessError)[0].request_id is None


def api_retry(error: str = "authentication_failed", attempt: int = 1, error_status: int = 401) -> dict[str, Any]:
    """The CLI's line before it retries a refused request, as 2.1.286 writes it."""
    return {
        "type": "system",
        "subtype": "api_retry",
        "attempt": attempt,
        "max_retries": 10,
        "retry_delay_ms": 607,
        "error_status": error_status,
        "error": error,
    }


def auth_retried(attempt: int) -> ProviderRetried:
    """The fact a refused credential's retry below the limit gives."""
    return ProviderRetried(
        ProviderRetry(
            kind=ErrorCategory.AGENT_AUTH_ERROR,
            code="authentication_failed",
            message=f"retry {attempt}",
            http_status=401,
        )
    )


SIGINT_RESULT = {"type": "result", "subtype": "error_during_execution", "is_error": True}
"""What CLI 2.1.287 wrote after a SIGINT during its retry backoff."""


class TestARefusedCredential:
    """The third ``authentication_failed`` retry of an attempt ends it with agent_auth_error."""

    REFUSED = HarnessError(kind=ErrorCategory.AGENT_AUTH_ERROR, message=REFUSED_CREDENTIAL, end_attempt=True)

    def test_a_new_attempt_ends_again_after_finish(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        read(decoder, line, *(api_retry(attempt=n) for n in (1, 2, 3)))
        decoder.finish(Outcome.CRASHED)
        assert read(decoder, line, api_retry(attempt=1), api_retry(attempt=2)) == [auth_retried(1), auth_retried(2)]
        assert decoder.decode(line(api_retry(attempt=3))) == [self.REFUSED]

    def test_the_latch_starts_again_after_finish(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        read(decoder, line, *(api_retry(attempt=n) for n in (1, 2, 3)))
        decoder.finish(Outcome.CRASHED)
        facts = decoder.decode(line(SIGINT_RESULT))
        assert only(facts, HarnessError)[0].kind is ErrorCategory.AGENT_INVALID_OUTPUT


HAIKU = "eu.anthropic.claude-haiku-5-5"


def _haiku_usage(inp: int, out: int, cache_read: int, cache_write: int, cost: float) -> dict[str, Any]:
    """One ``modelUsage`` entry shaped as CLI 2.1.281 reports it."""
    return {
        HAIKU: {
            "inputTokens": inp,
            "outputTokens": out,
            "cacheReadInputTokens": cache_read,
            "cacheCreationInputTokens": cache_write,
            "webSearchRequests": 0,
            "costUSD": cost,
            "contextWindow": 200000,
            "maxOutputTokens": 32000,
        }
    }


_LIVE_SESSION = [
    (_haiku_usage(6, 468, 24103, 25347, 0.1409396), 0.1409396),
    (_haiku_usage(12, 829, 75727, 26920, 0.1663734), 0.1663734),
    (_haiku_usage(16, 877, 102647, 28016, 0.1782134), 0.1782134),
]
"""Three resumed turns of one session, as captured live on Bedrock (CLI 2.1.281)."""


class TestAResumedSession:
    """A resumed CLI reports its session's running totals; each turn books only its own slice."""

    @staticmethod
    def turn(decoder: ClaudeDecoder, line: LineFactory, *payloads: dict[str, Any]) -> list[Fact]:
        facts = read(decoder, line, *payloads)
        return facts + list(decoder.finish(Outcome.COMPLETED))

    @staticmethod
    def booked(facts: list[Fact]) -> tuple[Usage, float | None]:
        (total,) = only(facts, UsageTotal)
        costs = only(facts, CostReported)
        return total.usage, costs[0].usd if costs else None

    def test_slice_subtracts_previous_totals(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        (first, first_cost), (second, second_cost) = _LIVE_SESSION[:2]
        earlier = lines.SessionTotals(SESSION, first, first_cost)
        own = lines.since(result(modelUsage=second, total_cost_usd=second_cost), earlier)
        assert own is not None
        entry = own["modelUsage"][HAIKU]
        assert (entry["inputTokens"], entry["outputTokens"]) == (6, 361)
        assert (entry["cacheReadInputTokens"], entry["cacheCreationInputTokens"]) == (51624, 1573)
        assert entry["costUSD"] == pytest.approx(0.0254338)
        assert entry["contextWindow"] == 200000
        assert own["total_cost_usd"] == pytest.approx(0.0254338)
        self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        usage, cost = self.booked(self.turn(decoder, line, result(modelUsage=second, total_cost_usd=second_cost)))
        assert (usage.uncached_input, usage.output, usage.cache_read, usage.cache_creation) == (6, 361, 51624, 1573)
        assert cost == pytest.approx(0.0254338)

    @pytest.mark.parametrize("session", [None, "other"], ids=["fresh-session", "other-session"])
    def test_no_slice_without_a_resume_of_the_same_session(
        self, decoder: ClaudeDecoder, line: LineFactory, session: str | None
    ) -> None:
        """No baseline, or a baseline of another session id, books the snapshot whole.

        The same id on a turn that did not resume cannot occur: the decoder
        knows the session only from the `result` line, and a turn that does not resume gets a fresh id.
        """
        (first, first_cost), (second, second_cost) = _LIVE_SESSION[:2]
        if session is not None:
            self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost, session_id=session))
        usage, cost = self.booked(self.turn(decoder, line, result(modelUsage=second, total_cost_usd=second_cost)))
        assert (usage.output, usage.cache_read) == (829, 75727)
        assert cost == pytest.approx(second_cost)

    def test_counter_moving_backwards_books_the_snapshot_whole(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        (first, first_cost), (second, second_cost) = _LIVE_SESSION[:2]
        self.turn(decoder, line, result(modelUsage=second, total_cost_usd=second_cost))
        usage, cost = self.booked(self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost)))
        assert (usage.output, usage.cache_read) == (468, 24103)
        assert cost == pytest.approx(first_cost)

    def test_model_dropped_from_the_snapshot_is_not_a_continuation(self) -> None:
        first, _ = _LIVE_SESSION[0]
        assert lines.model_usage_since({}, first) is None

    def test_model_new_this_turn_is_booked_whole(self) -> None:
        (first, _), (second, _) = _LIVE_SESSION[:2]
        helper = {"claude-sonnet-x": {"inputTokens": 7, "outputTokens": 3, "costUSD": 0.01}}
        sliced = lines.model_usage_since({**second, **helper}, first)
        assert sliced is not None
        assert sliced["claude-sonnet-x"] == helper["claude-sonnet-x"]
        assert sliced[HAIKU]["outputTokens"] == 361

    def test_dialog_books_each_turn_once(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        """Three turns of one session sum to the session total, not to the sum of its totals."""
        turns = [
            self.booked(self.turn(decoder, line, result(modelUsage=usage, total_cost_usd=cost)))
            for usage, cost in _LIVE_SESSION
        ]
        assert [usage.output for usage, _ in turns] == [468, 361, 48]
        assert [usage.cache_read for usage, _ in turns] == [24103, 51624, 26920]
        assert sum(usage.cache_creation or 0 for usage, _ in turns) == 28016
        assert sum(cost or 0.0 for _, cost in turns) == pytest.approx(0.1782134)

    def test_error_turn_still_moves_the_baseline(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        """The CLI saves its totals on every exit, so an error turn's totals are the next turn's baseline."""
        (first, first_cost), (second, second_cost), (third, third_cost) = _LIVE_SESSION
        self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        read(
            decoder,
            line,
            result(modelUsage=second, total_cost_usd=second_cost, is_error=True, subtype="error_during_execution"),
        )
        decoder.finish(Outcome.CRASHED)
        usage, _ = self.booked(self.turn(decoder, line, result(modelUsage=third, total_cost_usd=third_cost)))
        assert (usage.output, usage.cache_read) == (48, 26920)

    def test_finish_keeps_the_baseline(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        (first, first_cost), (second, second_cost) = _LIVE_SESSION[:2]
        read(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        decoder.finish(Outcome.COMPLETED)
        decoder.finish(Outcome.COMPLETED)
        usage, _ = self.booked(self.turn(decoder, line, result(modelUsage=second, total_cost_usd=second_cost)))
        assert usage.output == 361

    def test_an_aborted_message_is_added_after_the_slice(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        """A message no delta settled is outside the CLI's totals, so it is added to the turn's own share."""
        (first, first_cost), (second, second_cost) = _LIVE_SESSION[:2]
        self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        started = {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "msg_aborted", "model": HAIKU, "usage": usage(inp=5)}},
        }
        facts = self.turn(decoder, line, started, result(modelUsage=second, total_cost_usd=second_cost))
        total, cost = self.booked(facts)
        assert (total.uncached_input, total.output) == (6 + 5, 361 + 3)
        assert cost is None, "an aborted message leaves the turn's cost to the rate card"

    def test_the_cost_falls_back_to_the_sliced_top_line(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        unpriced = [
            ({HAIKU: {k: v for k, v in usage[HAIKU].items() if k != "costUSD"}}, cost) for usage, cost in _LIVE_SESSION
        ]
        (first, first_cost), (second, second_cost) = unpriced[:2]
        self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        _, cost = self.booked(self.turn(decoder, line, result(modelUsage=second, total_cost_usd=second_cost)))
        assert cost == pytest.approx(0.0254338)

    def test_a_model_new_this_turn_is_whole_while_the_others_are_sliced(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        (first, first_cost), (second, second_cost) = _LIVE_SESSION[:2]
        helper = {"claude-sonnet-x": {"inputTokens": 7, "outputTokens": 3, "costUSD": 0.01}}
        self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        facts = self.turn(decoder, line, result(modelUsage={**second, **helper}, total_cost_usd=second_cost + 0.01))
        (total,) = only(facts, UsageTotal)
        assert total.by_model is not None
        assert (total.by_model[HAIKU].output, total.by_model["claude-sonnet-x"].output) == (361, 3)
        (cost,) = only(facts, CostReported)
        assert cost.by_model == pytest.approx({HAIKU: 0.0254338, "claude-sonnet-x": 0.01})

    def test_a_cost_either_line_left_unmeasured_is_unmeasured(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        """Neither line prices a model, and the earlier one names no top line: the share has no cost (R04)."""
        unpriced = [{HAIKU: {k: v for k, v in usage[HAIKU].items() if k != "costUSD"}} for usage, _ in _LIVE_SESSION]
        self.turn(decoder, line, result(modelUsage=unpriced[0]))
        usage, cost = self.booked(self.turn(decoder, line, result(modelUsage=unpriced[1], total_cost_usd=0.1663734)))
        assert usage.output == 361
        assert cost is None

    def test_an_empty_model_usage_keeps_the_baseline(self, decoder: ClaudeDecoder, line: LineFactory) -> None:
        """A line with ``modelUsage: {}`` books its own ``usage`` snapshot and leaves the baseline where it was."""
        (first, first_cost), _, (third, third_cost) = _LIVE_SESSION
        self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        empty, _ = self.booked(self.turn(decoder, line, result(modelUsage={}, usage=usage(inp=4, out=9))))
        assert (empty.uncached_input, empty.output) == (4, 9)
        later, cost = self.booked(self.turn(decoder, line, result(modelUsage=third, total_cost_usd=third_cost)))
        assert (later.output, later.cache_read) == (877 - 468, 102647 - 24103)
        assert cost == pytest.approx(third_cost - first_cost)

    def test_an_empty_model_usage_leaves_the_session_cost_to_the_next_line(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        """A resumed line with no ``modelUsage`` reports only the session's running cost, which no
        model splits: its cost is unmeasured, and the next line's slice books that spend once."""
        (first, first_cost), _, (third, third_cost) = _LIVE_SESSION
        self.turn(decoder, line, result(modelUsage=first, total_cost_usd=first_cost))
        _, cost = self.booked(self.turn(decoder, line, result(modelUsage={}, usage=usage(), total_cost_usd=0.15)))
        assert cost is None
        _, later = self.booked(self.turn(decoder, line, result(modelUsage=third, total_cost_usd=third_cost)))
        assert later == pytest.approx(third_cost - first_cost)


REQUESTING = {"type": "system", "subtype": "status", "status": "requesting"}
COMPACTED = {"type": "system", "subtype": "status", "status": None, "compact_result": "success"}


def event(kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": "stream_event", "event": {"type": kind, **fields}}


def announced(message_id: str) -> dict[str, Any]:
    return event("message_start", message={"id": message_id, "model": MODEL, "usage": usage()})


COMPACT_BOUNDARY = {"type": "system", "subtype": "compact_boundary"}
BLOCK = event("content_block_start")
DELTA = event("message_delta", delta={"stop_reason": "end_turn"}, usage=usage(out=500))


def replayed(*turns: Sequence[tuple[float, dict[str, Any]]]) -> list[Any]:
    """The extension of each agent step that these turns replay to."""
    steps = replay(stored_stream("claude-code", *turns), ClaudeHarness()).steps
    return [ext for step in steps if (ext := agent_extension(step)) is not None]


def timed(*turns: Sequence[tuple[float, dict[str, Any]]]) -> list[float | None]:
    return [ext.first_output_latency_ms for ext in replayed(*turns)]


def said(message_id: str, **fields: Any) -> dict[str, Any]:
    return assistant(content=[text_block("hi")], message_id=message_id, **fields)


class TestTheFirstOutputLatency:
    """The wait from ``requesting`` to the first block, over the line orders the CLI writes."""

    def test_each_message_has_its_own_wait(self) -> None:
        assert timed(
            [
                *((0, REQUESTING), (90, announced("m1")), (100, BLOCK), (150, said("m1")), (160, BLOCK), (170, DELTA)),
                *((200, REQUESTING), (240, announced("m2")), (250, BLOCK), (260, said("m2")), (270, DELTA)),
                (280, result()),
            ]
        ) == [100.0, 50.0]

    def test_only_the_first_step_of_a_message_has_the_wait(self) -> None:
        first, second = said("m1"), said("m1")
        lines = [(0, REQUESTING), (90, announced("m1")), (100, BLOCK), (150, first), (160, BLOCK), (170, second)]
        assert timed([*lines, (180, DELTA), (190, result())]) == [100.0, None]

    def test_a_cli_with_no_marker_measures_nothing(self) -> None:
        assert timed([(90, announced("m1")), (100, BLOCK), (150, said("m1")), (170, DELTA), (180, result())]) == [None]

    def test_a_compaction_is_not_part_of_the_wait(self) -> None:
        answer = [(8070, announced("m1")), (8100, BLOCK), (8110, said("m1")), (8120, DELTA), (8130, result())]
        assert timed([(0, REQUESTING), (8000, COMPACTED), *answer]) == [100.0]

    def test_a_manual_compaction_does_not_start_the_next_request(self) -> None:
        answer = [(590, announced("m1")), (600, BLOCK), (610, said("m1")), (620, DELTA), (630, result())]
        assert timed([(0, COMPACTED), (10, COMPACT_BOUNDARY), (500, REQUESTING), *answer]) == [100.0]

    def test_a_message_that_broke_off_closes_at_the_next_request(self) -> None:
        broken = [(0, REQUESTING), (90, announced("m1")), (100, BLOCK), (150, said("m1"))]
        answer = [(920, announced("m2")), (930, BLOCK), (940, said("m2")), (950, DELTA), (960, result())]
        steps = replayed([*broken, (900, REQUESTING), *answer])
        assert [step.first_output_latency_ms for step in steps] == [100.0, 30.0]
        assert [step.generation_ms for step in steps] == [810.0, 50.0]

    def test_a_message_that_broke_off_closes_at_the_next_message_of_its_request(self) -> None:
        broken = [(0, REQUESTING), (90, announced("m1")), (100, BLOCK), (150, said("m1"))]
        answer = [(500, announced("m2")), (600, BLOCK), (650, said("m2")), (660, DELTA), (670, result())]
        assert timed([*broken, *answer]) == [100.0, None]

    @pytest.mark.parametrize("model", [MODEL, "<synthetic>"])
    def test_an_answer_after_a_partial_block_does_not_take_its_first_output(self, model: str) -> None:
        partial = [(0, REQUESTING), (90, announced("m1")), (100, BLOCK)]
        assert timed([*partial, (900, said("m2", model=model)), (950, result())]) == [None]

    @pytest.mark.parametrize(("marker", "expected"), [([], None), ([(300, REQUESTING)], 200.0)])
    def test_a_request_stopped_before_its_output_leaves_nothing_for_the_next_turn(
        self, marker: list[tuple[float, dict[str, Any]]], expected: float | None
    ) -> None:
        answer = [(490, announced("m1")), (500, BLOCK), (520, said("m1")), (530, DELTA), (540, result())]
        assert timed([(0, REQUESTING)], [*marker, *answer]) == [expected]

    def test_a_compaction_keeps_the_output_count_of_the_message_before_it(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        facts = read(decoder, line, announced("m1"), said("m1"), COMPACTED, DELTA)
        [ended] = only(facts, GenerationEnded)
        assert ended.usage_delta.output == 500

    def test_a_main_request_leaves_an_open_sub_agent_message_open(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        start = {**announced("s1"), "parent_tool_use_id": "toolu_1"}
        delta = {**DELTA, "parent_tool_use_id": "toolu_1"}
        facts = read(decoder, line, start, said("s1", thread="toolu_1"), REQUESTING, delta)
        [ended] = only(facts, GenerationEnded)
        assert (ended.thread, ended.usage_delta.output) == ("toolu_1", 500)

    def test_a_broken_sub_agent_message_closes_at_the_next_message_of_its_thread(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        first, second = ({**announced(name), "parent_tool_use_id": "toolu_1"} for name in ("s1", "s2"))
        read(decoder, line, first, said("s1", thread="toolu_1"))
        facts = [fact for fact in read(decoder, line, second) if isinstance(fact, GenerationEnded | GenerationStarted)]
        assert [(type(fact), fact.thread) for fact in facts] == [
            (GenerationEnded, "toolu_1"),
            (GenerationStarted, "toolu_1"),
        ]

    def test_a_repeated_message_start_does_not_close_its_own_message(
        self, decoder: ClaudeDecoder, line: LineFactory
    ) -> None:
        facts = read(decoder, line, announced("m1"), said("m1"), announced("m1"), DELTA)
        [ended] = only(facts, GenerationEnded)
        assert ended.usage_delta.output == 500
