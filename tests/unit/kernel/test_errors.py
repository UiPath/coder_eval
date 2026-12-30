"""``kernel/errors.py`` — the three total maps, the tips, the truncations and the one builder.

The pinned ``ErrorCategory`` value set, the category of each vendor exception class (as kind
inputs, never as message strings), and ``TestTruncateLog``. There is no message classifier
(ADR 0006).
"""

from __future__ import annotations

from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import get_args

import pytest

from coder_eval.kernel.errors import (
    BOUNDARY_FOR_CATEGORY,
    CATEGORY_FOR_OUTCOME,
    CRASH_REASON_MAX_CHARS,
    ERROR_TIPS,
    boundary_of,
    cut_head,
    cut_tail,
    error_tip,
    execution_error,
    failure_text,
    format_timeout_reason,
    kind_for_http_status,
    truncate_crash_message,
    truncate_log,
)
from coder_eval.pipeline.redact import Redactor
from coder_eval.schema.records.common import (
    INFRA_BOUNDARIES,
    AgentErrorCategory,
    ErrorCategory,
    FailureBoundary,
    Outcome,
)
from coder_eval.schema.status import EXECUTION_FACT_OUTCOMES


class TestThePinnedTaxonomy:
    """``ErrorCategory.value`` strings are persisted into a record and read by the evalboard.

    Adding, renaming or removing a member is a deliberate, reviewed act: the set below is the
    cross-repo contract, and a change to it needs a label downstream.
    """

    def test_error_category_values_are_a_pinned_contract(self) -> None:
        expected = {
            "agent_timeout",
            "agent_api_error",
            "agent_rate_limit",
            "agent_auth_error",
            "agent_billing_error",
            "agent_crash",
            "agent_invalid_output",
            "agent_config_error",
            "agent_context_limit",
            "sandbox_setup_error",
            "venv_creation_error",
            "package_install_error",
            "template_copy_error",
            "git_clone_error",
            "criterion_check_error",
            "task_not_found",
            "task_invalid",
            "disk_full",
            "out_of_memory",
            "budget_exceeded",
            "unknown",
        }
        assert {category.value for category in ErrorCategory} == expected


class TestTheMaps:
    @pytest.mark.parametrize("kind", get_args(AgentErrorCategory), ids=lambda kind: kind.value)
    def test_a_decoder_s_category_is_the_record_s_category(self, kind: AgentErrorCategory) -> None:
        """The decoder names the persisted category itself; no table translates it."""
        error = execution_error(outcome=Outcome.CRASHED, message="x", kind=kind)
        assert (error.category, error.boundary, error.error_tip) == (
            kind,
            BOUNDARY_FOR_CATEGORY[kind],
            error_tip(kind),
        )
        assert "kind" not in error.model_dump()

    @pytest.mark.parametrize(
        ("outcome", "category"),
        [
            (Outcome.TIMEOUT, ErrorCategory.AGENT_TIMEOUT),
            (Outcome.CRASHED, ErrorCategory.AGENT_CRASH),
            (Outcome.BUILD_FAILED, ErrorCategory.SANDBOX_SETUP_ERROR),
            (Outcome.TOKEN_BUDGET, ErrorCategory.BUDGET_EXCEEDED),
            (Outcome.COST_BUDGET, ErrorCategory.BUDGET_EXCEEDED),
        ],
    )
    def test_a_failing_outcome_carries_its_category(self, outcome: Outcome, category: ErrorCategory) -> None:
        assert CATEGORY_FOR_OUTCOME[outcome] is category

    @pytest.mark.parametrize(
        "outcome", [Outcome.COMPLETED, Outcome.TOOL_CALL_CAP, Outcome.MODEL_TURN_CAP, Outcome.STOPPED_EARLY]
    )
    def test_an_outcome_that_is_not_a_failure_carries_no_category(self, outcome: Outcome) -> None:
        assert CATEGORY_FOR_OUTCOME[outcome] is None


_BOUNDARIES = {
    FailureBoundary.PROVIDER: {"agent_api_error", "agent_rate_limit", "agent_auth_error", "agent_billing_error"},
    FailureBoundary.HARNESS: {"agent_crash", "agent_invalid_output", "agent_config_error"},
    FailureBoundary.AGENT: {"agent_timeout", "agent_context_limit", "budget_exceeded"},
    FailureBoundary.SANDBOX: {
        "sandbox_setup_error",
        "venv_creation_error",
        "package_install_error",
        "git_clone_error",
        "disk_full",
        "out_of_memory",
    },
    FailureBoundary.TASK: {"template_copy_error", "task_not_found", "task_invalid"},
    FailureBoundary.FRAMEWORK: {"criterion_check_error", "unknown"},
}
"""The oracle of the failure boundary: whose fault each persisted category is."""


class TestTheBoundaryMap:
    def test_the_oracle_covers_every_category_once(self) -> None:
        listed = [category for categories in _BOUNDARIES.values() for category in categories]
        assert sorted(listed) == sorted(category.value for category in ErrorCategory)

    @pytest.mark.parametrize("category", list(ErrorCategory))
    def test_every_category_maps_to_the_boundary_of_the_oracle(self, category: ErrorCategory) -> None:
        [expected] = [boundary for boundary, categories in _BOUNDARIES.items() if category.value in categories]
        assert BOUNDARY_FOR_CATEGORY[category] is expected

    @pytest.mark.parametrize("kind", get_args(AgentErrorCategory))
    def test_only_a_provider_kind_has_an_infrastructure_boundary(self, kind: AgentErrorCategory) -> None:
        provider = {ErrorCategory(value) for value in _BOUNDARIES[FailureBoundary.PROVIDER]}
        assert (boundary_of(kind, None) in INFRA_BOUNDARIES) is (kind in provider)

    def test_an_explicit_boundary_wins(self) -> None:
        assert boundary_of(ErrorCategory.AGENT_CRASH, FailureBoundary.SANDBOX) is FailureBoundary.SANDBOX


class TestErrorTips:
    def test_a_category_without_an_entry_gets_the_default_sentence(self) -> None:
        assert error_tip(ErrorCategory.UNKNOWN) == "Check logs for details or run with --verbose for more information."

    def test_a_category_with_an_entry_gets_it(self) -> None:
        assert error_tip(ErrorCategory.AGENT_RATE_LIMIT) == ERROR_TIPS[ErrorCategory.AGENT_RATE_LIMIT]

    def test_every_agent_kind_but_an_invalid_output_has_a_tip(self) -> None:
        untipped = {kind for kind in get_args(AgentErrorCategory) if kind not in ERROR_TIPS}
        assert untipped == {ErrorCategory.AGENT_INVALID_OUTPUT}

    def test_no_tip_names_a_command_the_cli_does_not_have(self) -> None:
        """No tip names ``coder-eval health`` or ``coder-eval gc``."""
        for tip in ERROR_TIPS.values():
            assert "coder-eval health" not in tip
            assert "coder-eval gc" not in tip


class TestExecutionErrorBuilder:
    def test_a_kind_fills_the_category_and_the_tip(self) -> None:
        error = execution_error(outcome=Outcome.CRASHED, message="boom", kind=ErrorCategory.AGENT_RATE_LIMIT)
        assert error.category is ErrorCategory.AGENT_RATE_LIMIT
        assert error.error_tip == ERROR_TIPS[ErrorCategory.AGENT_RATE_LIMIT]

    def test_without_a_kind_the_outcome_names_the_category(self) -> None:
        error = execution_error(outcome=Outcome.CRASHED, message="boom")
        assert error.category is ErrorCategory.AGENT_CRASH

    def test_the_kind_wins_when_the_outcome_disagrees(self) -> None:
        """The decoder saw the vendor's own error; the outcome is only the runner's reading."""
        error = execution_error(outcome=Outcome.TIMEOUT, message="boom", kind=ErrorCategory.AGENT_RATE_LIMIT)
        assert error.category is ErrorCategory.AGENT_RATE_LIMIT

    def test_a_completed_outcome_with_no_kind_carries_no_category_and_no_tip(self) -> None:
        """A captured log without a failure is not an error; the record allows it."""
        error = execution_error(outcome=Outcome.COMPLETED, message="ok")
        assert (error.category, error.error_tip) == (None, None)

    def test_a_completed_outcome_carries_no_boundary(self) -> None:
        assert execution_error(outcome=Outcome.COMPLETED, message="ok").boundary is None

    @pytest.mark.parametrize("outcome", sorted(EXECUTION_FACT_OUTCOMES - {Outcome.ENDED_BEFORE_FIRST_TURN}))
    def test_every_failure_that_needs_no_verdict_has_a_boundary(self, outcome: Outcome) -> None:
        """`legacy_weighted_score` reads a failure with no grade and no boundary as a migrated one."""
        assert execution_error(outcome=outcome, message="boom").boundary is not None

    def test_a_crash_with_a_rate_limit_kind_is_the_provider(self) -> None:
        error = execution_error(outcome=Outcome.CRASHED, message="boom", kind=ErrorCategory.AGENT_RATE_LIMIT)
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_RATE_LIMIT, FailureBoundary.PROVIDER)

    def test_an_explicit_boundary_wins_over_the_kind(self) -> None:
        error = execution_error(
            outcome=Outcome.CRASHED, message="boom", kind=ErrorCategory.AGENT_CRASH, boundary=FailureBoundary.SANDBOX
        )
        assert (error.category, error.boundary) == (ErrorCategory.AGENT_CRASH, FailureBoundary.SANDBOX)

    def test_a_timeout_is_the_agent(self) -> None:
        assert execution_error(outcome=Outcome.TIMEOUT, message="slow").boundary is FailureBoundary.AGENT

    def test_an_exception_fills_the_type_and_the_stack_trace(self) -> None:
        try:
            raise ValueError("inner")
        except ValueError as raised:
            error = execution_error(outcome=Outcome.CRASHED, message="boom", exception=raised)
        assert error.exception_type == "ValueError"
        assert error.stack_trace is not None
        assert "ValueError: inner" in error.stack_trace

    def test_a_refused_entry_is_a_task_error_that_points_at_plan(self) -> None:
        error = execution_error(outcome=Outcome.REFUSED, message="m")
        assert (error.category, error.boundary) == (ErrorCategory.TASK_INVALID, FailureBoundary.TASK)
        assert error.error_tip == ERROR_TIPS[ErrorCategory.TASK_INVALID]
        assert "coder-eval plan" in error.error_tip
        assert error.exception_type is None

    def test_without_an_exception_neither_is_invented(self) -> None:
        error = execution_error(outcome=Outcome.CRASHED, message="boom")
        assert (error.exception_type, error.stack_trace) == (None, None)

    def test_the_remaining_slots_pass_through(self) -> None:
        error = execution_error(
            outcome=Outcome.CRASHED,
            message="boom",
            kind=ErrorCategory.AGENT_CRASH,
            attempt=2,
            component="harness",
            retryable=True,
            retry_delay_seconds=5.0,
        )
        assert (error.attempt, error.component, error.retryable) == (2, "harness", True)
        assert (error.retry_delay_seconds, error.occurred_at) == (5.0, None)

    def test_the_kernel_measures_no_disk_or_memory(self) -> None:
        """Nothing in the kernel can see the host, so neither slot is ever filled here."""
        error = execution_error(outcome=Outcome.CRASHED, message="boom")
        assert (error.disk_usage_gb, error.memory_usage_gb) == (None, None)


class TestTruncateLog:
    def test_truncate_log_short_string(self) -> None:
        assert truncate_log("Short log message", limit=1000) == "Short log message"

    def test_truncate_log_empty_string(self) -> None:
        assert truncate_log("", limit=1000) == ""

    def test_truncate_log_exact_max_chars(self) -> None:
        log = "x" * 1000
        assert truncate_log(log, limit=1000) == log

    def test_truncate_log_long_string_has_separator(self) -> None:
        result = truncate_log("x" * 2000, limit=1000)
        assert len(result) <= 1000
        assert "[truncated]" in result

    def test_truncate_log_preserves_head_and_tail(self) -> None:
        result = truncate_log("A " * 500 + "B " * 500, limit=1000)
        assert result.startswith("A A ")
        assert result.endswith("B B ")

    def test_truncate_log_custom_max_chars(self) -> None:
        assert len(truncate_log("x" * 1000, limit=500)) <= 500

    def test_a_limit_shorter_than_the_separator_keeps_the_head_and_no_tail(self) -> None:
        """``log[-0:]`` is the whole log, so a clamped tail must be spelled as an empty one."""
        result = truncate_log("A " * 250 + "B " * 250, limit=10)
        assert "B" not in result, "a clamped tail must drop the tail, not return the whole log"
        assert result.startswith("A A ")
        assert "[truncated]" in result

    @pytest.mark.parametrize("limit", [1, 10, 38, 39, 100, 1000])
    def test_a_log_over_the_limit_always_comes_back_shorter(self, limit: int) -> None:
        """The universal property, and the one the ``log[-0:]`` defect broke: it returned it whole."""
        log = "A" * 1000 + "B" * 1000
        assert len(truncate_log(log, limit=limit)) < len(log)

    @pytest.mark.parametrize("limit", [64, 100, 500, 1000])
    def test_a_limit_that_can_hold_the_separator_is_respected(self, limit: int) -> None:
        assert len(truncate_log("A" * 5000, limit=limit)) <= limit

    def test_the_caller_names_the_separator_and_the_default_is_the_log_tails(self) -> None:
        separator = " | " * 10
        custom = truncate_log("a " * 600, limit=100, separator=separator)
        assert separator in custom
        assert "\n" not in custom
        assert len(custom) <= 100
        assert "\n\n... [truncated] ...\n\n" in truncate_log("a " * 600, limit=100)


class TestTruncateCrashMessage:
    def test_exactly_the_limit_is_unchanged(self) -> None:
        message = "x" * CRASH_REASON_MAX_CHARS
        assert truncate_crash_message(message) == message

    def test_one_over_the_limit_is_capped_with_one_ellipsis(self) -> None:
        result = truncate_crash_message("word " * (CRASH_REASON_MAX_CHARS // 5) + "x")
        assert result == "word " * (CRASH_REASON_MAX_CHARS // 5) + "…"

    def test_a_custom_limit_is_respected_at_a_separator(self) -> None:
        assert truncate_crash_message("abc defgh", limit=6) == "abc …"

    def test_a_reason_with_no_separator_in_the_budget_is_dropped_whole(self) -> None:
        assert truncate_crash_message("abcdef", limit=3) == "…"


SECRET = "planted-" + "Q" * 40
FILLER = "x " * 300


class TestTheSafeCut:
    """A cap never splits a word, so the sink's redactor always sees a whole credential."""

    @pytest.mark.parametrize(
        "helper",
        [
            lambda text: cut_head(text, 400),
            lambda text: cut_tail(text, 400),
            lambda text: truncate_log(text, limit=400),
            lambda text: truncate_crash_message(text),
        ],
        ids=["cut_head", "cut_tail", "truncate_log", "truncate_crash_message"],
    )
    def test_no_prefix_of_a_planted_value_survives_a_cut_anywhere(self, helper: Callable[[str], str]) -> None:
        """The planted value is a word of the filler, at every word position."""
        redactor = Redactor.from_environ({"CUSTOM_TOKEN": SECRET})
        for position in range(0, len(FILLER) + 1, 2):
            text = f"{FILLER[:position]}{SECRET} {FILLER[position:]}"
            assert SECRET[:8] not in redactor.redact(text)
            assert SECRET[:8] not in redactor.redact(helper(text)), position

    @pytest.mark.parametrize("cut", [cut_head, cut_tail])
    def test_a_text_within_the_limit_is_unchanged(self, cut: Callable[[str, int], str]) -> None:
        assert cut("abc def", 7) == "abc def"
        assert cut("abc def", 70) == "abc def"

    @pytest.mark.parametrize("cut", [cut_head, cut_tail])
    def test_a_run_with_no_separator_in_the_budget_is_dropped(self, cut: Callable[[str, int], str]) -> None:
        assert cut("abcdefghij", 5) == ""

    @pytest.mark.parametrize("cut", [cut_head, cut_tail])
    def test_a_zero_limit_keeps_nothing(self, cut: Callable[[str, int], str]) -> None:
        assert cut("abc def", 0) == ""

    def test_the_head_ends_at_the_last_edge_in_the_budget(self) -> None:
        assert cut_head("abc def ghi", 6) == "abc "
        assert cut_head("abc def ghi", 7) == "abc def"

    def test_the_tail_starts_at_the_first_edge_in_the_budget(self) -> None:
        assert cut_tail("abc def ghi", 6) == " ghi"
        assert cut_tail("abc def ghi", 7) == "def ghi"

    def test_a_json_escape_is_an_edge(self) -> None:
        """``\\`` is a separator, so a cut never lands between ``\\`` and ``n`` in the middle of a value."""
        assert cut_head("one\\ntwo", 6) == "one\\"

    def test_a_tail_never_starts_on_the_letter_of_an_escape(self) -> None:
        """A tail that started at the ``n`` of ``\\n`` would hide a value's edge from the redactor."""
        secret = "planted-" + "Q" * 40
        line = '{"out": "ok\\n' + secret + '"}'
        for limit in range(len(secret) - 4, len(secret) + 6):
            kept = cut_tail(line, limit)
            assert "planted-" not in Redactor.from_environ({"CUSTOM_TOKEN": secret}).redact(kept), limit
            assert not kept.startswith("n"), limit

    @pytest.mark.parametrize("quote", ['"', "'", "`", "\t", "\r", "\n"])
    def test_every_separator_is_an_edge(self, quote: str) -> None:
        assert cut_head(f"abc{quote}def", 5) == f"abc{quote}"


def test_the_timeout_reason_is_one_wording_in_whole_seconds() -> None:
    assert format_timeout_reason(120.4) == "Agent turn timed out after 120s"


def test_no_kernel_error_is_built_from_a_message_string() -> None:
    """The sensor for the rule that no error is classified from its message, asserted on this suite's own sources.

    There is no classifier to pass a vendor message to, so the way that rule would come back is
    a test that starts matching on one. Every kernel suite is grepped for the substrings that
    a message classifier keys on, so a third one cannot arrive unguarded.
    """
    forbidden = ("429", "rate limit", "authentication", "connection refused")  # sensor-literal
    for source in sorted(Path(__file__).parent.glob("test_*.py")):
        text = "\n".join(
            line for line in source.read_text(encoding="utf-8").lower().splitlines() if "sensor-literal" not in line
        )
        for needle in forbidden:
            assert needle not in text, (
                f"{source.name} names {needle!r}. A kernel function is never given a vendor "
                "message: a decoder maps the vendor error onto an AgentErrorCategory (ADR 0006)."
            )


def test_failure_text_names_the_category_and_the_message() -> None:
    assert failure_text(ErrorCategory.AGENT_CRASH, "boom") == "agent_crash: boom"


def test_failure_text_names_what_is_absent() -> None:
    assert failure_text(None, None) == "no category: no error text"
    assert failure_text(None, "") == "no category: no error text"


class TestKindForHttpStatus:
    @pytest.mark.parametrize(
        ("status", "kind"),
        [
            (HTTPStatus.UNAUTHORIZED, ErrorCategory.AGENT_AUTH_ERROR),
            (HTTPStatus.PAYMENT_REQUIRED, ErrorCategory.AGENT_BILLING_ERROR),
            (HTTPStatus.FORBIDDEN, ErrorCategory.AGENT_AUTH_ERROR),
            (HTTPStatus.TOO_MANY_REQUESTS, ErrorCategory.AGENT_RATE_LIMIT),
        ],
    )
    def test_the_four_statuses_name_their_kind(self, status: HTTPStatus, kind: AgentErrorCategory) -> None:
        assert kind_for_http_status(status.value) is kind

    @pytest.mark.parametrize(
        "status",
        [
            HTTPStatus.NOT_FOUND.value,
            HTTPStatus.INTERNAL_SERVER_ERROR.value,
            True,
            str(HTTPStatus.TOO_MANY_REQUESTS.value),
            None,
            float(HTTPStatus.TOO_MANY_REQUESTS.value),
        ],
        ids=["not-found", "server-error", "true", "str", "none", "float"],
    )
    def test_any_other_status_or_value_names_none(self, status: object) -> None:
        assert kind_for_http_status(status) is None
