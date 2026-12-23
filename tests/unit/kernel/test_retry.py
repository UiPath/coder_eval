"""``kernel/retry.py`` — the retry matrix over kind x side-effects x attempt.

The matrix's expectation is derived from :data:`RETRY_POLICY` itself, so a table edit changes
both columns in one place and cannot be half-made. The retry loop is the runner's, there is no
message classifier, and no kind retries with side effects (ADR 0006).
"""

from __future__ import annotations

from typing import get_args

import pytest

from coder_eval.kernel.retry import (
    CLONE_RETRY,
    INSTALL_RETRY,
    JITTER_SHARE,
    RETRY_POLICY,
    backoff_delay_s,
    decide_retry,
    retry_delay_s,
)
from coder_eval.schema.records.common import AgentErrorCategory, ErrorCategory


_ATTEMPTS = (0, 1, 2, 4, 5)
_MATRIX = [
    (kind, tool_calls, attempt)
    for kind in get_args(AgentErrorCategory)
    for tool_calls in (0, 1)
    for attempt in _ATTEMPTS
]


def _expected_retry(kind: AgentErrorCategory, tool_calls: int, attempt: int) -> bool:
    """The rule in one line, read from the table: a budget left, and nothing to undo."""
    return tool_calls == 0 and attempt < RETRY_POLICY[kind].max_retries


_ADR_TABLE: dict[AgentErrorCategory, tuple[int, float, float]] = {
    ErrorCategory.AGENT_RATE_LIMIT: (5, 3.0, 60.0),
    ErrorCategory.AGENT_CRASH: (2, 2.0, 5.0),
    ErrorCategory.AGENT_API_ERROR: (2, 2.0, 5.0),
    ErrorCategory.AGENT_AUTH_ERROR: (0, 1.0, 0.0),
    ErrorCategory.AGENT_BILLING_ERROR: (0, 1.0, 0.0),
    ErrorCategory.AGENT_INVALID_OUTPUT: (0, 1.0, 0.0),
    ErrorCategory.AGENT_CONFIG_ERROR: (0, 1.0, 0.0),
    ErrorCategory.AGENT_CONTEXT_LIMIT: (0, 1.0, 0.0),
}
"""The retry table, written out rather than read from the module.

The matrix below derives its expectation from ``RETRY_POLICY``, because it tests the *rule* —
so on its own it would pass under any table at all. These literals are what make an edit to how
many times a paid run is re-attempted fail a test that names the number.
"""


class TestTheTable:
    def test_the_policy_is_the_one_the_adr_states(self) -> None:
        actual = {
            kind: (policy.max_retries, policy.backoff_multiplier, policy.initial_delay_s)
            for kind, policy in RETRY_POLICY.items()
        }
        assert actual == _ADR_TABLE

    def test_the_policy_is_total_over_the_agent_categories(self) -> None:
        assert set(RETRY_POLICY) == set(get_args(AgentErrorCategory))

    @pytest.mark.parametrize(
        ("kind", "retries_made", "seconds"),
        [
            (ErrorCategory.AGENT_RATE_LIMIT, 0, 60.0),
            (ErrorCategory.AGENT_RATE_LIMIT, 1, 180.0),
            (ErrorCategory.AGENT_RATE_LIMIT, 4, 4860.0),
            (ErrorCategory.AGENT_CRASH, 0, 5.0),
            (ErrorCategory.AGENT_CRASH, 1, 10.0),
            (ErrorCategory.AGENT_API_ERROR, 0, 5.0),
            (ErrorCategory.AGENT_API_ERROR, 1, 10.0),
        ],
    )
    def test_the_backoff_reaches_these_exact_waits(
        self, kind: AgentErrorCategory, retries_made: int, seconds: float
    ) -> None:
        """Absolute values, so a multiplier or an initial delay cannot drift unnoticed."""
        assert retry_delay_s(kind, retries_made, jitter_fraction=0.0) == pytest.approx(seconds)


class TestTheBuildPolicies:
    """The network build commands have their own table, with the 0.12.7 numbers."""

    def test_the_build_policies_keep_their_numbers(self) -> None:
        """Written out, as `_ADR_TABLE` is."""
        actual = {
            name: (policy.max_retries, policy.backoff_multiplier, policy.initial_delay_s)
            for name, policy in (("clone", CLONE_RETRY), ("install", INSTALL_RETRY))
        }
        assert actual == {"clone": (3, 2.0, 10.0), "install": (2, 2.0, 5.0)}

    @pytest.mark.parametrize("kind", get_args(AgentErrorCategory))
    @pytest.mark.parametrize("retries_made", [0, 1, 3])
    @pytest.mark.parametrize("jitter", [0.0, 0.5])
    def test_backoff_delay_matches_retry_delay_for_every_kind(
        self, kind: AgentErrorCategory, retries_made: int, jitter: float
    ) -> None:
        """One formula: the kind's delay is the policy's delay."""
        assert backoff_delay_s(RETRY_POLICY[kind], retries_made, jitter_fraction=jitter) == retry_delay_s(
            kind, retries_made, jitter_fraction=jitter
        )

    @pytest.mark.parametrize(("retries_made", "seconds"), [(0, 10.0), (1, 20.0), (2, 40.0)])
    def test_the_clone_backoff_reaches_these_exact_waits(self, retries_made: int, seconds: float) -> None:
        assert backoff_delay_s(CLONE_RETRY, retries_made, jitter_fraction=0.0) == pytest.approx(seconds)

    @pytest.mark.parametrize("fraction", [1.0, -0.1])
    def test_a_policy_backoff_refuses_a_jitter_outside_the_unit_interval(self, fraction: float) -> None:
        with pytest.raises(ValueError, match="jitter_fraction"):
            backoff_delay_s(INSTALL_RETRY, 0, jitter_fraction=fraction)


class TestTheMatrix:
    @pytest.mark.parametrize(
        ("kind", "tool_calls", "attempt"), _MATRIX, ids=[f"{k.value}-{t}-{a}" for k, t, a in _MATRIX]
    )
    def test_every_cell(self, kind: AgentErrorCategory, tool_calls: int, attempt: int) -> None:
        decision = decide_retry(kind, tool_calls=tool_calls, retries_made=attempt, jitter_fraction=0.0)
        assert decision.retry is _expected_retry(kind, tool_calls, attempt)
        assert (decision.delay_s is not None) is decision.retry, "a retry carries its delay and a refusal does not"
        assert decision.reason

    def test_only_three_kinds_retry_at_all(self) -> None:
        """The table's shape, asserted once so a new retrying kind is a visible change."""
        retrying = {kind for kind, policy in RETRY_POLICY.items() if policy.max_retries > 0}
        assert retrying == {ErrorCategory.AGENT_RATE_LIMIT, ErrorCategory.AGENT_CRASH, ErrorCategory.AGENT_API_ERROR}


class TestTheDecidersAnswer:
    """`decide_retry` is the only thing that answers whether another attempt follows."""

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            (ErrorCategory.AGENT_RATE_LIMIT, True),
            (ErrorCategory.AGENT_CRASH, True),
            (ErrorCategory.AGENT_API_ERROR, True),
            (ErrorCategory.AGENT_AUTH_ERROR, False),
            (ErrorCategory.AGENT_BILLING_ERROR, False),
            (ErrorCategory.AGENT_INVALID_OUTPUT, False),
            (ErrorCategory.AGENT_CONFIG_ERROR, False),
            (ErrorCategory.AGENT_CONTEXT_LIMIT, False),
        ],
    )
    def test_the_answer_per_kind_on_a_clean_first_attempt(self, kind: AgentErrorCategory, expected: bool) -> None:
        """Written out per kind, so a table edit is a visible change rather than a silent one."""
        assert decide_retry(kind, tool_calls=0, retries_made=0, jitter_fraction=0.0).retry is expected

    @pytest.mark.parametrize(
        "kind", [ErrorCategory.AGENT_RATE_LIMIT, ErrorCategory.AGENT_CRASH, ErrorCategory.AGENT_API_ERROR]
    )
    def test_a_retry_happens_only_without_tool_calls(self, kind: AgentErrorCategory) -> None:
        """An attempt that called a tool changed the workspace."""
        assert decide_retry(kind, tool_calls=0, retries_made=0, jitter_fraction=0.0).retry
        refused = decide_retry(kind, tool_calls=1, retries_made=0, jitter_fraction=0.0)
        assert not refused.retry
        assert "tool call" in refused.reason

    def test_a_kind_that_never_retries_says_so_before_it_looks_at_tool_calls(self) -> None:
        """The durable reason wins: "agent_auth_error is never retried" holds whatever the attempt did.

        Named with tool calls present, which is the only input that tells the two orders apart.
        """
        decision = decide_retry(ErrorCategory.AGENT_AUTH_ERROR, tool_calls=3, retries_made=0, jitter_fraction=0.0)
        assert (decision.retry, decision.delay_s) == (False, None)
        assert "never retried" in decision.reason
        assert "tool call" not in decision.reason

    def test_an_exhausted_policy_names_the_budget(self) -> None:
        decision = decide_retry(ErrorCategory.AGENT_RATE_LIMIT, tool_calls=0, retries_made=5, jitter_fraction=0.0)
        assert not decision.retry
        assert "5 retries and 5 were made" in decision.reason

    def test_the_last_allowed_attempt_still_retries_and_carries_its_own_delay(self) -> None:
        policy = RETRY_POLICY[ErrorCategory.AGENT_RATE_LIMIT]
        decision = decide_retry(ErrorCategory.AGENT_RATE_LIMIT, tool_calls=0, retries_made=4, jitter_fraction=0.0)
        assert decision.retry
        assert decision.delay_s == pytest.approx(policy.initial_delay_s * policy.backoff_multiplier**4)

    def test_a_retry_decision_passes_the_jitter_through(self) -> None:
        without = decide_retry(ErrorCategory.AGENT_CRASH, tool_calls=0, retries_made=0, jitter_fraction=0.0).delay_s
        with_jitter = decide_retry(ErrorCategory.AGENT_CRASH, tool_calls=0, retries_made=0, jitter_fraction=0.5).delay_s
        assert without is not None
        assert with_jitter is not None
        assert with_jitter > without


_CAP_CASES = [
    (ErrorCategory.AGENT_CRASH, None, 2, "agent_crash allows 2 retries and 2 were made"),
    (ErrorCategory.AGENT_CRASH, 0, 0, "run_limits.max_turn_retries allows 0 retries and 0 were made"),
    (ErrorCategory.AGENT_CRASH, 1, 1, "run_limits.max_turn_retries allows 1 retries and 1 were made"),
    (ErrorCategory.AGENT_CRASH, 10, 2, "agent_crash allows 2 retries and 2 were made"),
    (ErrorCategory.AGENT_RATE_LIMIT, None, 5, "agent_rate_limit allows 5 retries and 5 were made"),
    (ErrorCategory.AGENT_RATE_LIMIT, 0, 0, "run_limits.max_turn_retries allows 0 retries and 0 were made"),
    (ErrorCategory.AGENT_RATE_LIMIT, 1, 1, "run_limits.max_turn_retries allows 1 retries and 1 were made"),
    (ErrorCategory.AGENT_RATE_LIMIT, 10, 5, "agent_rate_limit allows 5 retries and 5 were made"),
]
"""``(kind, cap, retries allowed, the refusal once they are spent)``, written out per cap."""


class TestTheTaskCap:
    """``run_limits.max_turn_retries`` lowers a kind's budget and never raises it."""

    @pytest.mark.parametrize(
        ("kind", "cap", "allowed", "refusal"), _CAP_CASES, ids=[f"{k.value}-cap-{c}" for k, c, _, _ in _CAP_CASES]
    )
    def test_the_budget_is_the_lower_of_the_table_and_the_cap(
        self, kind: AgentErrorCategory, cap: int | None, allowed: int, refusal: str
    ) -> None:
        answers = [
            decide_retry(kind, tool_calls=0, retries_made=made, jitter_fraction=0.0, cap=cap).retry
            for made in range(allowed + 1)
        ]
        assert answers == [True] * allowed + [False]
        spent = decide_retry(kind, tool_calls=0, retries_made=allowed, jitter_fraction=0.0, cap=cap)
        assert (spent.delay_s, spent.reason) == (None, refusal)

    @pytest.mark.parametrize(
        ("kind", "cap", "reason"),
        [
            (ErrorCategory.AGENT_CRASH, 1, "agent_crash retry 1 of 1, with no tool calls to undo"),
            (ErrorCategory.AGENT_CRASH, 10, "agent_crash retry 1 of 2, with no tool calls to undo"),
            (ErrorCategory.AGENT_RATE_LIMIT, 1, "agent_rate_limit retry 1 of 1, with no tool calls to undo"),
            (ErrorCategory.AGENT_RATE_LIMIT, None, "agent_rate_limit retry 1 of 5, with no tool calls to undo"),
        ],
    )
    def test_a_retry_counts_against_the_budget_it_runs_under(
        self, kind: AgentErrorCategory, cap: int | None, reason: str
    ) -> None:
        decision = decide_retry(kind, tool_calls=0, retries_made=0, jitter_fraction=0.0, cap=cap)
        assert (decision.retry, decision.reason) == (True, reason)

    def test_a_cap_does_not_change_the_wait(self) -> None:
        capped = decide_retry(ErrorCategory.AGENT_CRASH, tool_calls=0, retries_made=0, jitter_fraction=0.5, cap=1)
        assert capped.delay_s == retry_delay_s(ErrorCategory.AGENT_CRASH, 0, jitter_fraction=0.5)

    @pytest.mark.parametrize("cap", [0, 10])
    def test_a_kind_that_never_retries_keeps_its_reason_under_any_cap(self, cap: int) -> None:
        decision = decide_retry(
            ErrorCategory.AGENT_AUTH_ERROR, tool_calls=0, retries_made=0, jitter_fraction=0.0, cap=cap
        )
        assert (decision.retry, decision.reason) == (False, "agent_auth_error is never retried")

    def test_tool_calls_refuse_before_the_cap(self) -> None:
        """The three steps keep their order: the workspace reason precedes a spent cap."""
        decision = decide_retry(ErrorCategory.AGENT_CRASH, tool_calls=2, retries_made=0, jitter_fraction=0.0, cap=0)
        assert not decision.retry
        assert decision.reason.startswith("the attempt made 2 tool call(s)")


class TestTheBackoff:
    @pytest.mark.parametrize("attempt", range(5))
    def test_the_rate_limit_delay_is_exponential(self, attempt: int) -> None:
        policy = RETRY_POLICY[ErrorCategory.AGENT_RATE_LIMIT]
        expected = policy.initial_delay_s * policy.backoff_multiplier**attempt
        assert retry_delay_s(ErrorCategory.AGENT_RATE_LIMIT, attempt, jitter_fraction=0.0) == pytest.approx(expected)

    @pytest.mark.parametrize("attempt", range(3))
    def test_the_crash_delay_is_exponential(self, attempt: int) -> None:
        policy = RETRY_POLICY[ErrorCategory.AGENT_CRASH]
        expected = policy.initial_delay_s * policy.backoff_multiplier**attempt
        assert retry_delay_s(ErrorCategory.AGENT_CRASH, attempt, jitter_fraction=0.0) == pytest.approx(expected)

    def test_the_jitter_is_bounded_by_a_quarter_of_the_base(self) -> None:
        base = retry_delay_s(ErrorCategory.AGENT_CRASH, 0, jitter_fraction=0.0)
        most = retry_delay_s(ErrorCategory.AGENT_CRASH, 0, jitter_fraction=0.999)
        assert base < most < base * (1.0 + JITTER_SHARE)

    def test_a_kind_that_never_retries_has_a_zero_delay(self) -> None:
        assert retry_delay_s(ErrorCategory.AGENT_CONFIG_ERROR, 0, jitter_fraction=0.999) == 0.0

    @pytest.mark.parametrize("fraction", [1.0, -0.1, 2.0])
    def test_a_jitter_fraction_outside_the_unit_interval_raises(self, fraction: float) -> None:
        with pytest.raises(ValueError, match="jitter_fraction"):
            retry_delay_s(ErrorCategory.AGENT_CRASH, 0, jitter_fraction=fraction)

    def test_the_kernel_draws_no_random_number(self) -> None:
        """The caller supplies the jitter, so the backoff is a pure function.

        Asserted on the module's imports: drawing the jitter here would make a retry delay
        unreproducible and put a security-sensitive call (ruff ``S311``) in the kernel.
        """
        import ast
        from pathlib import Path as _Path

        from coder_eval.kernel import retry

        tree = ast.parse(_Path(retry.__file__).read_text(encoding="utf-8"))
        imported = {
            alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
        } | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
        assert "random" not in imported
        assert "secrets" not in imported
