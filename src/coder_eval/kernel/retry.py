"""Whether a failed attempt is tried again, and how long the runner waits first.

The table is keyed on the kind a decoder named, never on a message. Every retry needs an attempt
that made no tool calls: a re-run prompt on a half-changed workspace measures a different task
than the one the row names. `CLONE_RETRY` and `INSTALL_RETRY` are the network build commands'
policies, and `TIMED_OUT_RETRY` is the policy of a docker client call that a slow daemon can make
fail, all outside that table; `backoff_delay_s` is the one wait formula for every policy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import get_args

from coder_eval.schema.records.common import AgentErrorCategory, ErrorCategory


JITTER_SHARE = 0.25
"""How much of the base delay the caller's jitter fraction may add, at most."""


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How many times a kind is retried, and how the wait grows between attempts."""

    max_retries: int
    backoff_multiplier: float
    initial_delay_s: float


RETRY_POLICY: Mapping[AgentErrorCategory, RetryPolicy] = {
    ErrorCategory.AGENT_RATE_LIMIT: RetryPolicy(max_retries=5, backoff_multiplier=3.0, initial_delay_s=60.0),
    ErrorCategory.AGENT_CRASH: RetryPolicy(max_retries=2, backoff_multiplier=2.0, initial_delay_s=5.0),
    ErrorCategory.AGENT_API_ERROR: RetryPolicy(max_retries=2, backoff_multiplier=2.0, initial_delay_s=5.0),
    ErrorCategory.AGENT_AUTH_ERROR: RetryPolicy(max_retries=0, backoff_multiplier=1.0, initial_delay_s=0.0),
    ErrorCategory.AGENT_BILLING_ERROR: RetryPolicy(max_retries=0, backoff_multiplier=1.0, initial_delay_s=0.0),
    ErrorCategory.AGENT_INVALID_OUTPUT: RetryPolicy(max_retries=0, backoff_multiplier=1.0, initial_delay_s=0.0),
    ErrorCategory.AGENT_CONFIG_ERROR: RetryPolicy(max_retries=0, backoff_multiplier=1.0, initial_delay_s=0.0),
    ErrorCategory.AGENT_CONTEXT_LIMIT: RetryPolicy(max_retries=0, backoff_multiplier=1.0, initial_delay_s=0.0),
}
"""The policy per kind. A kind nothing retries still has a row, so the table is total and a new
kind cannot default to "retry forever" or to "no row, no retry" without anybody choosing."""

assert set(RETRY_POLICY) == set(get_args(AgentErrorCategory)), "Missing retry policy for an AgentErrorCategory member"  # noqa: S101 — totality, checked at import

CLONE_RETRY = RetryPolicy(max_retries=3, backoff_multiplier=2.0, initial_delay_s=10.0)
"""The ``git clone`` of a repo source."""

INSTALL_RETRY = RetryPolicy(max_retries=2, backoff_multiplier=2.0, initial_delay_s=5.0)
"""A package install and a ``docker pull``."""

TIMED_OUT_RETRY = RetryPolicy(max_retries=1, backoff_multiplier=1.0, initial_delay_s=0.0)
"""A docker client call that a slow daemon can make fail: one more run, at once
(ADR 0010#container-starts-are-bounded, ADR 0010#late-grader-start-does-nothing)."""


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """Whether to try again, how long to wait, and the sentence that says why."""

    retry: bool
    delay_s: float | None
    reason: str


def backoff_delay_s(policy: RetryPolicy, retries_made: int, *, jitter_fraction: float) -> float:
    """The seconds to wait before the next attempt: exponential backoff plus the caller's jitter.

    ``jitter_fraction`` is drawn by the caller, so the arithmetic is a pure function.

    Raises:
        ValueError: ``jitter_fraction`` is outside ``[0.0, 1.0)``.
    """
    if not 0.0 <= jitter_fraction < 1.0:
        raise ValueError(f"jitter_fraction must be in [0.0, 1.0), got {jitter_fraction!r}")
    base_delay = policy.initial_delay_s * (policy.backoff_multiplier**retries_made)
    return base_delay + base_delay * JITTER_SHARE * jitter_fraction


def retry_delay_s(kind: AgentErrorCategory, retries_made: int, *, jitter_fraction: float) -> float:
    """`backoff_delay_s` with the kind's row of `RETRY_POLICY`.

    Raises:
        ValueError: ``jitter_fraction`` is outside ``[0.0, 1.0)``.
    """
    return backoff_delay_s(RETRY_POLICY[kind], retries_made, jitter_fraction=jitter_fraction)


def decide_retry(
    kind: AgentErrorCategory, *, tool_calls: int, retries_made: int, jitter_fraction: float, cap: int | None = None
) -> RetryDecision:
    """Whether this failure is tried again, and the sentence that says why.

    Refuses in three steps: a kind the table never retries, then an attempt that called a tool
    and so changed the workspace, then a spent budget. That order puts the durable
    reason first — "agent_auth_error is never retried" holds whatever the attempt did.

    ``retries_made`` counts the retries already spent on this turn, from zero. It is NOT the
    record's one-based ``Attempt.n``: passing that would lose one retry from every budget.
    ``cap`` is the task's ``run_limits.max_turn_retries``: the budget is the lower of it and the
    kind's row, so a cap never makes a kind retry more often or at all.
    """
    policy = RETRY_POLICY[kind]
    if policy.max_retries == 0:
        return RetryDecision(retry=False, delay_s=None, reason=f"{kind.value} is never retried")
    if tool_calls > 0:
        return RetryDecision(
            retry=False,
            delay_s=None,
            reason=(
                f"the attempt made {tool_calls} tool call(s), so it changed the workspace; "
                "retrying would measure a different starting state than the task describes"
            ),
        )
    budget = policy.max_retries if cap is None else min(policy.max_retries, cap)
    if retries_made >= budget:
        limit = kind.value if budget == policy.max_retries else "run_limits.max_turn_retries"
        return RetryDecision(
            retry=False, delay_s=None, reason=f"{limit} allows {budget} retries and {retries_made} were made"
        )
    return RetryDecision(
        retry=True,
        delay_s=retry_delay_s(kind, retries_made, jitter_fraction=jitter_fraction),
        reason=f"{kind.value} retry {retries_made + 1} of {budget}, with no tool calls to undo",
    )
