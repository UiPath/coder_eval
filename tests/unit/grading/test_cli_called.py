"""`cli_called` over the run's recorder lines.

The argv-matching semantics (`split_flags`, `argv_matches`, flag predicates, aliases, the
verb-alternation rules) and the model validation are the schema's:
`tests/unit/schema/test_argv_match.py`, `test_cli_match.py` and `test_criteria_models.py`'s
`cli_called` cases. What is here is the CHECKER: which records it counts, the three
refuse-to-score paths, "no stream", and the three details shapes.

The recorder lines are a list on the `Evidence`: the run
copies them into `stream.jsonl` and the pipeline hands them over, so nothing reads a path
(ADR 0011, arch#checkers).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from coder_eval.env.recorder import recovered_line, unreadable_line
from coder_eval.grading.checkers import NO_RECORDER_LINES, Evidence, check_one
from coder_eval.grading.trajectory import CliCalled
from coder_eval.schema.inputs.criteria import CliCalledCriterion
from coder_eval.schema.records.common import Measured, Unmeasured
from coder_eval.schema.records.grade import CriterionResult
from tests.factories import score_of


def call(argv: list[str], tool: str = "uip", exit_code: int = 1, **extra: Any) -> str:
    """One recorder line in the shape a generated shim writes."""
    return json.dumps({"ts": 1770210444.987, "tool": tool, "argv": argv, "exit": exit_code, **extra})


async def check(criterion: CliCalledCriterion, lines: list[str] | None) -> CriterionResult:
    ev = Evidence(workspace=None, recorder_lines=lines)  # type: ignore[arg-type]  # cli_called reads no workspace
    return await check_one(criterion, ev, checkers={criterion.type: CliCalled()})


class TestWhichRecordsCount:
    async def test_matches_verb_positional_and_flag_value(self) -> None:
        lines = [call(["ixp", "projects", "configure-model", "proj-1", "--model", "gemini_2_5_pro"])]
        criterion = CliCalledCriterion(
            description="switched model",
            verb="ixp projects configure-model",
            positional=["proj-1"],
            flags={"model": "gemini_2_5_pro"},
        )
        result = await check(criterion, lines)
        assert score_of(result) == 1.0
        assert result.error is None

    async def test_wrong_flag_value_does_not_match(self) -> None:
        lines = [call(["ixp", "projects", "configure-model", "proj-1", "--model", "gemini_2_5_flash"])]
        criterion = CliCalledCriterion(
            description="switched model",
            verb="ixp projects configure-model",
            flags={"model": "gemini_2_5_pro"},
        )
        assert score_of(await check(criterion, lines)) == 0.0

    async def test_the_verb_prefix_is_ordered_not_a_token_subset(self) -> None:
        """``labellings confirm`` is never satisfied by ``labellings unconfirm``."""
        lines = [call(["ixp", "labellings", "unconfirm", "proj-1", "doc-1"])]
        criterion = CliCalledCriterion(description="confirmed", verb="ixp labellings confirm")
        assert score_of(await check(criterion, lines)) == 0.0

    async def test_positional_must_follow_the_verb_in_order(self) -> None:
        lines = [call(["ixp", "labellings", "confirm", "doc-1", "proj-1"])]
        criterion = CliCalledCriterion(
            description="confirmed the right project",
            verb="ixp labellings confirm",
            positional=["proj-1", "doc-1"],
        )
        assert score_of(await check(criterion, lines)) == 0.0

    async def test_unlisted_flags_are_ignored(self) -> None:
        lines = [call(["ixp", "projects", "get", "proj-1", "--verbose", "--folder", "F"])]
        criterion = CliCalledCriterion(description="got it", verb="ixp projects get")
        assert score_of(await check(criterion, lines)) == 1.0

    async def test_the_tool_filter_separates_shadowed_executables(self) -> None:
        """One recorder serves several mocks; ``tool`` selects among them."""
        lines = [call(["-s", "https://example.invalid/projects"], tool="curl")]
        assert score_of(await check(CliCalledCriterion(description="curl", tool="curl"), lines)) == 1.0
        assert score_of(await check(CliCalledCriterion(description="uip", tool="uip"), lines)) == 0.0

    async def test_the_output_flag_is_ignored_by_default(self) -> None:
        """``--output json`` is outcome-invisible, so grading never depends on it."""
        lines = [call(["ixp", "projects", "get", "proj-1", "--output", "json"])]
        criterion = CliCalledCriterion(description="got it", verb="ixp projects get", positional=["proj-1"])
        assert score_of(await check(criterion, lines)) == 1.0


class TestCounts:
    async def test_max_count_zero_is_the_negative_guard(self) -> None:
        lines = [call(["ixp", "projects", "get", "proj-1"])]
        criterion = CliCalledCriterion(description="did not delete", verb="ixp fields delete", min_count=0, max_count=0)
        result = await check(criterion, lines)
        assert score_of(result) == 1.0
        assert "guard unproven" in (result.details or "")
        assert "satisfies" not in (result.details or "")

    async def test_max_count_zero_fails_when_called(self) -> None:
        lines = [call(["ixp", "fields", "delete", "f-1"])]
        criterion = CliCalledCriterion(description="did not delete", verb="ixp fields delete", min_count=0, max_count=0)
        result = await check(criterion, lines)
        assert score_of(result) == 0.0
        assert "forbids it" in (result.details or "")

    async def test_min_count_requires_repetition(self) -> None:
        criterion = CliCalledCriterion(description="listed twice", verb="ixp projects list", min_count=2)
        once = [call(["ixp", "projects", "list"])]
        twice = [*once, call(["ixp", "projects", "list"])]
        assert score_of(await check(criterion, once)) == 0.0
        assert score_of(await check(criterion, twice)) == 1.0

    async def test_scoring_is_binary_not_fractional(self) -> None:
        """Unlike `command_executed`'s ``min_count``: in bounds or out, nothing between."""
        criterion = CliCalledCriterion(description="listed four times", verb="ixp projects list", min_count=4)
        lines = [call(["ixp", "projects", "list"]) for _ in range(3)]
        assert score_of(await check(criterion, lines)) == 0.0


class TestWhenTheRunLeftNoStream:
    async def test_no_recorder_lines_at_all_fails_the_gate(self) -> None:
        """`evaluate <task> <dir>` has no stream: the criterion fails, and its score stays unmeasured."""
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        result = await check(criterion, None)
        assert (result.score, result.passed, result.status) == (Unmeasured(), False, "error")
        assert result.details == result.error == NO_RECORDER_LINES

    async def test_a_max_count_zero_guard_with_no_stream_fails(self) -> None:
        """0.12.7 scores a missing log 0.0, so a "never called" guard does not pass vacuously."""
        criterion = CliCalledCriterion(description="never dummy1", verb="ixp dummy1", min_count=0, max_count=0)
        result = await check(criterion, None)
        assert result.passed is False

    async def test_an_empty_line_list_is_zero_calls_not_an_error(self) -> None:
        """A run WITH a stream and no recorder lines is a real empty log, and scores by counts."""
        forbidden = CliCalledCriterion(description="did not delete", verb="ixp fields delete", min_count=0, max_count=0)
        result = await check(forbidden, [])
        assert score_of(result) == 1.0
        assert result.error is None

    async def test_an_empty_line_list_fails_a_positive_assertion(self) -> None:
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        assert score_of(await check(criterion, [])) == 0.0


class TestTheThreeRefuseToScorePaths:
    """All three are a gating 0.0 and none raises: every one is reachable by the agent.

    A `FinalStatus.ERROR` reads as "harness broken, discard this data point", which is a strictly
    better outcome for a failing agent than FAILED. Refusing to raise must not become refusing to
    fail, so each path still scores zero rather than being skipped.
    """

    async def test_a_shim_rule_fault_scores_zero_without_escalating(self) -> None:
        lines = [call(["ixp", "dummy1"], rule_error="TypeError('argument of type int is not iterable')")]
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        result = await check(criterion, lines)
        assert score_of(result) == 0.0
        assert "could not evaluate its response rules" in (result.error or "")

    async def test_a_refusal_never_passes_even_at_a_threshold_of_zero(self) -> None:
        lines = [call(["ixp", "dummy1"], rule_error="TypeError()")]
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1", pass_threshold=0.0)
        result = await check(criterion, lines)
        assert (score_of(result), result.passed) == (0.0, False)

    async def test_a_non_string_rule_error_still_scores_zero(self) -> None:
        """The message formats it with ``!r`` and must not call a string method on it."""
        lines = [call(["ixp", "dummy1"], rule_error=42)]
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        result = await check(criterion, lines)
        assert score_of(result) == 0.0
        assert "42" in (result.error or "")

    async def test_a_crafted_rule_error_cannot_launder_a_failure(self) -> None:
        """The recorder's lines come from the agent's own invocations; one more must not help."""
        criterion = CliCalledCriterion(description="must have called dummy1", verb="ixp dummy1")
        assert score_of(await check(criterion, [])) == 0.0
        tampered = [json.dumps({"argv": [], "rule_error": "TypeError()"})]
        result = await check(criterion, tampered)
        assert score_of(result) == 0.0
        assert result.error is not None

    async def test_a_rule_error_on_an_unusable_record_takes_the_unusable_path(self) -> None:
        lines = [json.dumps({"tool": "uip", "argv": "not-a-list", "rule_error": "TypeError()"})]
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        result = await check(criterion, lines)
        assert score_of(result) == 0.0
        assert "unusable record" in (result.error or "")

    async def test_an_explicit_null_rule_error_is_not_a_fault(self) -> None:
        """``is not None``, not truthiness: ``rule_error: null`` is a clean record."""
        lines = [call(["ixp", "dummy1"], rule_error=None)]
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        assert score_of(await check(criterion, lines)) == 1.0

    async def test_a_sidecar_error_scores_zero_and_says_what_the_agent_saw(self) -> None:
        lines = [call(["ixp", "dummy1"], sidecar_error="ModuleNotFoundError()")]
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        result = await check(criterion, lines)
        assert score_of(result) == 0.0
        assert "could not import its matcher" in (result.error or "")

    async def test_a_fault_on_one_tool_does_not_fail_another_tools_criterion(self) -> None:
        """The fault checks are scoped: a broken `uip` shim says nothing about `curl`."""
        lines = [
            call(["ixp", "dummy1"], tool="uip", sidecar_error="ModuleNotFoundError()"),
            call(["https://example.com"], tool="curl", exit_code=7),
        ]
        curl = CliCalledCriterion(
            description="fetched the url", tool="curl", positional=["https://example.com"], min_count=1
        )
        assert score_of(await check(curl, lines)) == 1.0
        uip = CliCalledCriterion(description="called dummy1", tool="uip", verb="ixp dummy1")
        result = await check(uip, lines)
        assert score_of(result) == 0.0
        assert "could not import its matcher" in (result.error or "")

    async def test_a_malformed_line_fails_instead_of_being_skipped(self) -> None:
        """A record nobody can read might BE the call a negative guard forbids."""
        lines = [call(["ixp", "projects", "get", "proj-1"]), "not json at all"]
        criterion = CliCalledCriterion(description="got it", verb="ixp projects get")
        result = await check(criterion, lines)
        assert score_of(result) == 0.0
        assert "1 unusable record" in (result.error or "")

    @pytest.mark.parametrize(
        ("label", "content"),
        [
            ("crafted rule_error", json.dumps({"argv": [], "rule_error": "TypeError()"})),
            ("crafted sidecar_error", json.dumps({"argv": [], "sidecar_error": "ImportError()"})),
            ("non-string rule_error", json.dumps({"argv": [], "rule_error": {"nested": True}})),
            ("rule_error on a real call", json.dumps({"argv": ["ixp", "dummy1"], "rule_error": 1})),
            ("both fault keys at once", json.dumps({"argv": [], "rule_error": "a", "sidecar_error": "b"})),
            ("not json", "}{ not json at all"),
            ("json but not an object", json.dumps([1, 2, 3])),
            ("argv not a list", json.dumps({"argv": "ixp dummy1"})),
            ("argv not all strings", json.dumps({"argv": ["ixp", 7]})),
            ("only whitespace", "   "),
            ("huge argv", json.dumps({"argv": ["x" * 20000]})),
            ("surrogates in argv", json.dumps({"argv": ["\udcff"]})),
        ],
    )
    async def test_no_recorder_content_can_make_the_checker_raise(self, label: str, content: str) -> None:
        """A checker over agent-written content has two honest outcomes: a score, or a coder_eval bug."""
        criterion = CliCalledCriterion(description="called dummy1", verb="ixp dummy1")
        result = await check(criterion, [content])
        assert isinstance(result, CriterionResult), f"{label} produced no scored result"
        assert score_of(result) in (0.0, 1.0), f"{label} produced a non-binary score"

    @pytest.mark.parametrize(
        "content",
        [
            json.dumps({"argv": [], "rule_error": "TypeError()"}),
            json.dumps({"argv": [], "sidecar_error": "ImportError()"}),
            "unparseable",
        ],
    )
    async def test_a_negative_guard_still_fails_on_every_untrustworthy_log(self, content: str) -> None:
        """The mirror defect: refusing to raise must not become passing vacuously."""
        forbidden = CliCalledCriterion(
            description="must not delete", verb="ixp fields delete", min_count=0, max_count=0
        )
        result = await check(forbidden, [content])
        assert score_of(result) == 0.0
        assert result.error, "an untrustworthy log must say why"


class TestAnUnreadableRecorderLog:
    """The runner's marker for an attempt whose calls could not be read."""

    async def test_a_negative_guard_over_the_marker_refuses_to_score(self) -> None:
        forbidden = CliCalledCriterion(
            description="must not delete", verb="ixp fields delete", min_count=0, max_count=0
        )
        result = await check(forbidden, [unreadable_line(OSError("the log is gone"), "a")])
        assert result.score == Measured(value=0.0)
        assert result.passed is False
        assert "recorder log could not be read" in (result.error or "")
        assert "OSError: the log is gone" in (result.error or "")

    async def test_the_marker_beside_a_usable_call_still_refuses(self) -> None:
        lines = [call(["ixp", "projects", "get", "proj-1"]), unreadable_line(OSError("the log is gone"), "a")]
        criterion = CliCalledCriterion(description="got it", verb="ixp projects get")
        result = await check(criterion, lines)
        assert score_of(result) == 0.0
        assert "recorder log could not be read" in (result.error or "")

    async def test_a_recovered_read_is_scored(self) -> None:
        lines = [
            unreadable_line(OSError("exec failed"), "a"),
            recovered_line(["a"]),
            call(["ixp", "projects", "get", "proj-1"]),
        ]
        result = await check(CliCalledCriterion(description="got it", verb="ixp projects get"), lines)
        assert score_of(result) == 1.0
        assert result.error is None

    async def test_a_second_failure_after_a_recovery_refuses_again(self) -> None:
        lines = [unreadable_line(OSError("one"), "a"), recovered_line(["a"]), unreadable_line(OSError("two"), "b")]
        result = await check(CliCalledCriterion(description="none", verb="ixp", min_count=0, max_count=0), lines)
        assert "OSError: two" in (result.error or "")

    async def test_two_failures_then_one_recovery_are_scored(self) -> None:
        lines = [unreadable_line(OSError("one"), "a"), unreadable_line(OSError("two"), "b"), recovered_line(["a", "b"])]
        result = await check(CliCalledCriterion(description="none", verb="ixp", min_count=0, max_count=0), lines)
        assert score_of(result) == 1.0


class TestTheDetailsShapes:
    async def test_a_satisfied_criterion_names_the_bound_it_met(self) -> None:
        lines = [call(["ixp", "projects", "get", "proj-1"])]
        criterion = CliCalledCriterion(description="got it", verb="ixp projects get")
        details = (await check(criterion, lines)).details or ""
        assert details.startswith("1 invocation(s) matched (verb='ixp projects get')")
        assert "satisfies min_count=1" in details

    async def test_a_short_count_shows_what_was_actually_recorded(self) -> None:
        """A bare count sends the reader to the run; this criterion answers what it ran."""
        lines = [call(["ixp", "projects", "list"]), call(["ixp", "fields", "list"])]
        criterion = CliCalledCriterion(description="got it", verb="ixp projects get")
        details = (await check(criterion, lines)).details or ""
        assert "0 invocation(s) matched" in details
        assert "2 invocation(s) recorded in the run's recorder lines" in details
        assert "ixp projects list" in details

    async def test_the_recorded_sample_is_capped_at_three(self) -> None:
        lines = [call(["ixp", "projects", "list", f"p-{index}"]) for index in range(5)]
        criterion = CliCalledCriterion(description="got it", verb="ixp projects get")
        details = (await check(criterion, lines)).details or ""
        assert "(+2 more)" in details

    async def test_an_over_bound_criterion_says_the_bound_forbids_it(self) -> None:
        lines = [call(["ixp", "fields", "delete", "f-1"])]
        criterion = CliCalledCriterion(description="did not delete", verb="ixp fields delete", min_count=0, max_count=0)
        details = (await check(criterion, lines)).details or ""
        assert details.endswith("but min_count=0, max_count=0 forbids it")

    async def test_a_zero_match_guard_names_its_facets(self) -> None:
        """A typo in a facet also matches nothing, so the details name what the guard looked for."""
        lines = [call(["ixp", "projects", "get", "proj-1"])]
        criterion = CliCalledCriterion(
            description="did not delete", verb="ixp fields delete", positional=["f-1"], min_count=0, max_count=0
        )
        details = (await check(criterion, lines)).details or ""
        assert details.startswith(
            "0 invocation(s) matched (verb='ixp fields delete', positional=['f-1']); guard unproven"
        )

    async def test_a_zero_match_with_a_higher_max_still_satisfies(self) -> None:
        lines = [call(["ixp", "projects", "get", "proj-1"])]
        criterion = CliCalledCriterion(description="few deletes", verb="ixp fields delete", min_count=0, max_count=2)
        details = (await check(criterion, lines)).details or ""
        assert details == "0 invocation(s) matched (verb='ixp fields delete'); satisfies min_count=0, max_count=2"

    async def test_the_details_render_every_alternative_verb(self) -> None:
        """Reading ``verb`` alone would print nothing for a ``verb_any_of`` criterion."""
        lines = [call(["ixp", "projects", "list"])]
        criterion = CliCalledCriterion(description="got it", verb_any_of=["ixp projects get", "ixp projects show"])
        details = (await check(criterion, lines)).details or ""
        assert "verb='ixp projects get | ixp projects show'" in details

    async def test_every_declared_facet_reaches_the_details(self) -> None:
        criterion = CliCalledCriterion(
            description="got it",
            tool="uip",
            verb="ixp projects get",
            positional=["proj-1"],
            flags={"model": "pro"},
        )
        details = (await check(criterion, [])).details or ""
        assert "tool='uip'" in details
        assert "verb='ixp projects get'" in details
        assert "positional=['proj-1']" in details
        assert "flags=['model']" in details


class TestVerbAlternation:
    @pytest.mark.parametrize("subcommand", ["get", "show"])
    async def test_any_listed_spelling_matches(self, subcommand: str) -> None:
        lines = [call(["ixp", "projects", subcommand, "proj-1"])]
        criterion = CliCalledCriterion(
            description="read the project", verb_any_of=["ixp projects get", "ixp projects show"]
        )
        assert score_of(await check(criterion, lines)) == 1.0

    async def test_an_unlisted_sibling_does_not_match(self) -> None:
        lines = [call(["ixp", "projects", "delete", "proj-1"])]
        criterion = CliCalledCriterion(
            description="read the project", verb_any_of=["ixp projects get", "ixp projects show"]
        )
        assert score_of(await check(criterion, lines)) == 0.0

    @pytest.mark.parametrize("subcommand", ["get", "show"])
    async def test_a_negative_guard_fires_on_every_listed_spelling(self, subcommand: str) -> None:
        lines = [call(["ixp", "projects", subcommand, "proj-1"])]
        criterion = CliCalledCriterion(
            description="must not read",
            verb_any_of=["ixp projects get", "ixp projects show"],
            min_count=0,
            max_count=0,
        )
        assert score_of(await check(criterion, lines)) == 0.0

    async def test_the_positional_offset_follows_the_matched_spelling(self) -> None:
        criterion = CliCalledCriterion(
            description="read proj-1",
            verb_any_of=["ixp projects get", "ixp projects show"],
            positional=["proj-1"],
        )
        for subcommand in ("get", "show"):
            lines = [call(["ixp", "projects", subcommand, "proj-1"])]
            assert score_of(await check(criterion, lines)) == 1.0

    async def test_the_score_is_independent_of_the_spelling_order(self) -> None:
        lines = [call(["ixp", "projects", "show", "proj-1"])]
        forward = CliCalledCriterion(description="read", verb_any_of=["ixp projects get", "ixp projects show"])
        reversed_order = CliCalledCriterion(description="read", verb_any_of=["ixp projects show", "ixp projects get"])
        assert score_of(await check(forward, lines)) == score_of(await check(reversed_order, lines)) == 1.0

    async def test_trailing_arguments_stay_unconstrained(self) -> None:
        lines = [call(["ixp", "projects", "get", "proj-1", "extra"])]
        criterion = CliCalledCriterion(description="read", verb="ixp projects get", positional=["proj-1"])
        assert score_of(await check(criterion, lines)) == 1.0
