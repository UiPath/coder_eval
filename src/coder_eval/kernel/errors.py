"""What the kernel does with a failure once a decoder has named its kind.

Two total maps — outcome to category, and category to boundary — an operator tip per category,
the safe cuts and the two truncations, and the one builder of an :class:`ExecutionError`. There is no function
here that reads a message: a harness decoder maps a vendor error onto an
:data:`~coder_eval.schema.records.common.AgentErrorCategory` member where it can see the vendor,
and everything downstream reads that category.
"""

from __future__ import annotations

import traceback
from collections.abc import Mapping

from coder_eval.schema.records.common import (
    AgentErrorCategory,
    ErrorCategory,
    FailureBoundary,
    Outcome,
)
from coder_eval.schema.records.execution import ExecutionError


_KIND_FOR_HTTP_STATUS: Mapping[int, AgentErrorCategory] = {
    401: ErrorCategory.AGENT_AUTH_ERROR,
    403: ErrorCategory.AGENT_AUTH_ERROR,
    402: ErrorCategory.AGENT_BILLING_ERROR,
    429: ErrorCategory.AGENT_RATE_LIMIT,
}


def kind_for_http_status(status: object) -> AgentErrorCategory | None:
    """The agent error kind an HTTP status names, or ``None`` for any other status or a non-``int``.

    A JSON ``true`` is not a status, so a ``bool`` is ``None`` too.
    """
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    return _KIND_FOR_HTTP_STATUS.get(status)


class JudgeInfrastructureError(RuntimeError):
    """A model transport in ``kernel/llm/`` could not be reached or could not be configured, or a
    grader command said that it could not grade.

    An operator fault — a missing credential, an unreachable endpoint, an uninstalled extra — and
    never a fact about the agent under test.
    """


CRASH_REASON_MAX_CHARS = 200
"""How long a crash reason may be before it is capped with one ellipsis."""

LOG_TAIL_MAX_CHARS = 1000
"""How much of a captured stdout or stderr survives truncation."""

TRUNCATION_MARK = "... [truncated] ..."
"""What a cut leaves where it dropped the middle of a text."""

_TRUNCATION_SEPARATOR = f"\n\n{TRUNCATION_MARK}\n\n"
_HEAD_SHARE = 0.4


def format_timeout_reason(timeout_seconds: float) -> str:
    """The one wording for a turn that ran out of wall clock."""
    return f"Agent turn timed out after {timeout_seconds:.0f}s"


SEPARATORS = frozenset(" \t\r\n\"'`\\")
"""The characters a cap may cut beside. A credential value or a token shape holds none of them,
so a cut never leaves a fragment of one that the sink's redactor cannot match."""


def cut_head(text: str, limit: int) -> str:
    """The longest prefix of at most ``limit`` characters that ends at a separator or at the end.

    A prefix may end just before or just after a separator. No such edge within ``limit`` gives ``""``.
    """
    if len(text) <= limit:
        return text
    for end in range(limit, 0, -1):
        if text[end - 1] in SEPARATORS or text[end] in SEPARATORS:
            return text[:end]
    return ""


def cut_tail(text: str, limit: int) -> str:
    """The longest suffix of at most ``limit`` characters that starts at a separator or at the start.

    A suffix may start at a separator or just after one, but never just after a backslash: that is
    the letter of an escape such as ``\\n``, which the redactor reads as part of the edge. No such
    edge within ``limit`` gives ``""``.
    """
    if len(text) <= limit:
        return text
    for start in range(len(text) - max(limit, 0), len(text)):
        if text[start] in SEPARATORS or (text[start - 1] in SEPARATORS and text[start - 1] != "\\"):
            return text[start:]
    return ""


def truncate_crash_message(message: str, *, limit: int = CRASH_REASON_MAX_CHARS) -> str:
    """Cap a crash reason with a single ellipsis on overflow, at a separator (`cut_head`).

    The reducer applies it to ``TurnEntry.error``; the untruncated text stays on the ``ClosedAttempt``.
    """
    return message if len(message) <= limit else cut_head(message, limit) + "…"


def truncate_log(log: str, *, limit: int = LOG_TAIL_MAX_CHARS, separator: str = _TRUNCATION_SEPARATOR) -> str:
    """The head and the tail of a captured log, with the caller's ``separator`` between them.

    Keeps at most the first 40% of ``limit`` and as much of the tail as the remainder allows, each
    cut at a separator (`cut_head`, `cut_tail`). The separator is always kept, because it is what
    tells a reader that anything was dropped, so a ``limit`` under about 40 characters yields the
    head and the separator and no tail.
    """
    if len(log) <= limit:
        return log
    head_size = int(limit * _HEAD_SHARE)
    tail_size = max(0, limit - head_size - len(separator))
    return cut_head(log, head_size) + separator + cut_tail(log, tail_size)


CATEGORY_FOR_OUTCOME: Mapping[Outcome, ErrorCategory | None] = {
    Outcome.COMPLETED: None,
    Outcome.TIMEOUT: ErrorCategory.AGENT_TIMEOUT,
    Outcome.CRASHED: ErrorCategory.AGENT_CRASH,
    Outcome.BUILD_FAILED: ErrorCategory.SANDBOX_SETUP_ERROR,
    Outcome.TOKEN_BUDGET: ErrorCategory.BUDGET_EXCEEDED,
    Outcome.COST_BUDGET: ErrorCategory.BUDGET_EXCEEDED,
    Outcome.TOOL_CALL_CAP: None,
    Outcome.MODEL_TURN_CAP: None,
    Outcome.STOPPED_EARLY: None,
    Outcome.ENDED_BEFORE_FIRST_TURN: None,
    Outcome.REFUSED: ErrorCategory.TASK_INVALID,
}
"""The category for a failure no decoder saw: the runner's own reading of how the agent phase
ended, or that the plan refused the entry. ``None`` where the outcome is not a failure — a cap or an
early stop is a result, not an error."""

assert set(CATEGORY_FOR_OUTCOME) == set(Outcome), "Missing category for Outcome member"  # noqa: S101 — totality, checked at import


BOUNDARY_FOR_CATEGORY: Mapping[ErrorCategory, FailureBoundary] = {
    ErrorCategory.AGENT_API_ERROR: FailureBoundary.PROVIDER,
    ErrorCategory.AGENT_RATE_LIMIT: FailureBoundary.PROVIDER,
    ErrorCategory.AGENT_AUTH_ERROR: FailureBoundary.PROVIDER,
    ErrorCategory.AGENT_BILLING_ERROR: FailureBoundary.PROVIDER,
    ErrorCategory.AGENT_CRASH: FailureBoundary.HARNESS,
    ErrorCategory.AGENT_INVALID_OUTPUT: FailureBoundary.HARNESS,
    ErrorCategory.AGENT_CONFIG_ERROR: FailureBoundary.HARNESS,
    ErrorCategory.AGENT_TIMEOUT: FailureBoundary.AGENT,
    ErrorCategory.AGENT_CONTEXT_LIMIT: FailureBoundary.AGENT,
    ErrorCategory.BUDGET_EXCEEDED: FailureBoundary.AGENT,
    ErrorCategory.SANDBOX_SETUP_ERROR: FailureBoundary.SANDBOX,
    ErrorCategory.VENV_CREATION_ERROR: FailureBoundary.SANDBOX,
    ErrorCategory.PACKAGE_INSTALL_ERROR: FailureBoundary.SANDBOX,
    ErrorCategory.GIT_CLONE_ERROR: FailureBoundary.SANDBOX,
    ErrorCategory.DISK_FULL: FailureBoundary.SANDBOX,
    ErrorCategory.OUT_OF_MEMORY: FailureBoundary.SANDBOX,
    ErrorCategory.TEMPLATE_COPY_ERROR: FailureBoundary.TASK,
    ErrorCategory.TASK_NOT_FOUND: FailureBoundary.TASK,
    ErrorCategory.TASK_INVALID: FailureBoundary.TASK,
    ErrorCategory.CRITERION_CHECK_ERROR: FailureBoundary.FRAMEWORK,
    ErrorCategory.UNKNOWN: FailureBoundary.FRAMEWORK,
}
"""Whose fault a failure of each category is, unless the caller knows better."""

assert set(BOUNDARY_FOR_CATEGORY) == set(ErrorCategory), "Missing boundary for ErrorCategory member"  # noqa: S101 — totality, checked at import


def boundary_of(kind: ErrorCategory, boundary: FailureBoundary | None) -> FailureBoundary:
    """Whose fault a failure of ``kind`` is: an explicit ``boundary`` wins, else the category's."""
    return boundary if boundary is not None else BOUNDARY_FOR_CATEGORY[kind]


ERROR_TIPS: Mapping[ErrorCategory, str] = {
    ErrorCategory.AGENT_TIMEOUT: (
        "Agent or task timed out. Consider increasing the limit "
        "(-D run_limits.turn_timeout=… or -D run_limits.task_timeout=…), "
        "or simplifying the task to require fewer iterations."
    ),
    ErrorCategory.AGENT_RATE_LIMIT: (
        "Rate limit hit. Consider using --max-parallel=1 to reduce concurrent API calls, "
        "or check your API key quota at your provider's dashboard."
    ),
    ErrorCategory.AGENT_AUTH_ERROR: (
        "Authentication failed. Check the agent's credential: it must be valid and not expired or revoked. "
        "When the start line names one (auth <NAME>), the agent used only that one: renew it, or remove it "
        "from .env or unset it in your shell to use the next one that is set."
    ),
    ErrorCategory.AGENT_BILLING_ERROR: (
        "Insufficient API credits or billing issue. Check your account balance and billing settings "
        "at your provider's dashboard."
    ),
    ErrorCategory.AGENT_CRASH: (
        "The harness process exited unexpectedly. Common causes: insufficient API credits, "
        "an invalid API key, or network issues. Verify the harness CLI works on its own, "
        "then try the prompt directly with it to see the actual error."
    ),
    ErrorCategory.AGENT_CONFIG_ERROR: (
        "Configuration error — a required environment variable (an API key, API_BACKEND or the "
        "Bedrock settings), SDK path or build artifact is missing. Check the error message for the "
        "specific prerequisite, and see the harness package's setup docs."
    ),
    ErrorCategory.AGENT_CONTEXT_LIMIT: (
        "The conversation became larger than the model's context window, and the agent could not continue. "
        "Use a model with a larger context window, or make the task need less context: smaller files and "
        "shorter command output."
    ),
    ErrorCategory.AGENT_API_ERROR: (
        "API connection error. Check your network connection and verify the API endpoint is accessible."
    ),
    ErrorCategory.PACKAGE_INSTALL_ERROR: (
        "Package installation failed. Check your network connection, or try clearing pip cache with 'pip cache purge'."
    ),
    ErrorCategory.VENV_CREATION_ERROR: (
        "Virtual environment creation failed. Ensure Python 3.13+ is installed and accessible."
    ),
    ErrorCategory.GIT_CLONE_ERROR: (
        "Git clone failed. Check your network connection and verify the repository URL is accessible."
    ),
    ErrorCategory.DISK_FULL: "Disk full. Delete old runs from the runs/ directory to free space.",
    ErrorCategory.BUDGET_EXCEEDED: (
        "RunLimits budget exceeded. Raise the cap in the task's run_limits block, or simplify "
        "the prompt to use fewer tokens."
    ),
    ErrorCategory.TASK_INVALID: (
        "The plan refused the task file; the start of the run printed each refusal in full. Run 'coder-eval plan "
        "<task file>' with the run's -e, --strict, -D, -T, -m, --driver, -b and --repeats options to see them again "
        "(a refusal of a skip: true task shows only in the run). Fix the file, or install what it names, and start a "
        "new run."
    ),
}
"""An operator-facing hint per category. A category with no entry gets the default sentence."""

_DEFAULT_TIP = "Check logs for details or run with --verbose for more information."


def error_tip(category: ErrorCategory) -> str:
    """The hint to show an operator for this category."""
    return ERROR_TIPS.get(category, _DEFAULT_TIP)


def failure_text(category: ErrorCategory | None, message: str | None) -> str:
    """``<category>: <message>``, naming what is absent rather than printing ``None``."""
    return f"{category.value if category is not None else 'no category'}: {message or 'no error text'}"


def execution_error(
    *,
    outcome: Outcome,
    message: str,
    kind: AgentErrorCategory | None = None,
    boundary: FailureBoundary | None = None,
    attempt: int | None = None,
    component: str | None = None,
    retryable: bool = False,
    retry_delay_seconds: float | None = None,
    exception: BaseException | None = None,
) -> ExecutionError:
    """Build the agent phase's failure description, filling everything derivable from the kind.

    The builder of every `ExecutionError` but the 0.12.7 migrator's
    (`pipeline/legacy/execution.py`), which builds the record directly.

    A ``kind`` wins over the ``outcome`` when both name a category: the decoder saw the vendor's
    own error, while the outcome is only how the runner read the end of the attempt. A category
    of ``None`` — a ``COMPLETED`` outcome with no kind — carries no tip and no boundary. The
    boundary follows the category unless the caller knows better.
    """
    category = kind if kind is not None else CATEGORY_FOR_OUTCOME[outcome]
    if category is not None:
        boundary = boundary_of(category, boundary)
    return ExecutionError(
        category=category,
        boundary=boundary,
        message=message,
        retryable=retryable,
        component=component,
        attempt=attempt,
        exception_type=type(exception).__name__ if exception is not None else None,
        stack_trace="".join(traceback.format_exception(exception)) if exception is not None else None,
        error_tip=error_tip(category) if category is not None else None,
        retry_delay_seconds=retry_delay_seconds,
    )
