"""``run_limits``: the structural caps and budgets one task runs under."""

from __future__ import annotations

from typing import Final

from pydantic import Field

from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.finite import FiniteFloat


DEFAULT_STOP_EARLY_GATE_THRESHOLD: Final[float] = 1.0
"""The default ``stop_early_gate_threshold``, which reproduces strict-AND gating exactly."""

_BUDGET_OVERSHOOT: Final[str] = (
    "Enforced live during the run; overshoot is soft by one usage report (see usage_granularity in "
    "docs/agents/HARNESS_PARITY.md) plus any calls in flight. None = unlimited."
)


class RunLimits(Input):
    """The structural caps, the budget caps and the retry cap one task runs under.

    The structural and budget caps stop the task at the harness's next poll boundary; both are
    cumulative over every turn of the task and count the subject agent only. The retry cap is
    counted per turn and stops nothing. Any subset of fields is valid and an empty block is legal.
    """

    max_tool_calls: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Hard cap on main-thread resolved tool calls across the whole task (every retry attempt and every "
            "dialog turn). Enforced at the agent's next poll boundary on every "
            "harness: the round that reaches the cap is processed whole, so tool calls already in "
            "flight can still land after it. The run finalizes cleanly as tool_calls_exhausted; "
            "criteria are still checked. None = no cap."
        ),
    )
    max_turns: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Hard cap on main-thread model turns (model responses) across the whole task (every retry attempt "
            "and every dialog turn); a sub-agent's turns do not count. coder-eval stops the agent at its "
            "next poll once turn N+1 starts, so part of that turn can still land. Only harnesses with a "
            "per-response turn boundary accept it (usage_granularity generation or step); on the others "
            "plan --strict refuses it and plan drops it with a warning. The run finalizes cleanly as "
            "model_turns_exhausted; criteria are still checked. None = no cap."
        ),
    )
    expected_tool_calls: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Soft target for cumulative visible tool calls across a task (each resolved tool call "
            "counts 1, plus 1 for the final reply when present). An overage is recorded on the row "
            "(expected_tool_calls_overage) and noted in the report; the run is NOT aborted (use "
            "max_tool_calls for a hard cap)."
        ),
    )
    expected_turns: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Soft target for cumulative main-thread model turns across a task, counted like max_turns. An overage "
            "is recorded on the row (expected_turns_overage) and noted in the report; the run is NOT aborted "
            "(use max_turns for a hard "
            "cap). Only harnesses with a per-response turn boundary accept it; on the others plan --strict refuses "
            "it and plan drops it with a warning."
        ),
    )
    task_timeout: int | None = Field(
        default=None,
        ge=30,
        description=(
            "Max seconds for the agent's turns, from the first turn on (all iterations). The build and "
            "pre_run are outside it. None = no limit."
        ),
    )
    turn_timeout: int | None = Field(
        default=None,
        ge=10,
        description="Max seconds per agent communicate() call. None = no limit.",
    )
    max_turn_retries: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Max retries of a crashed turn after its first attempt, counted per turn (each dialog turn "
            "has its own). It lowers the built-in retry count of each error kind and never raises it: a "
            "kind that is never retried stays so, and a crash after a tool call is never retried. 0 = the "
            "runner never relaunches a turn. None = the built-in counts apply."
        ),
    )
    max_input_tokens: int | None = Field(
        default=None,
        ge=1,
        description="Max cumulative input (prompt) tokens across the task. " + _BUDGET_OVERSHOOT,
    )
    max_output_tokens: int | None = Field(
        default=None,
        ge=1,
        description="Max cumulative output (completion) tokens across the task. " + _BUDGET_OVERSHOOT,
    )
    max_total_tokens: int | None = Field(
        default=None,
        ge=1,
        description="Max cumulative input+output tokens across the task. " + _BUDGET_OVERSHOOT,
    )
    max_usd: FiniteFloat | None = Field(
        default=None,
        gt=0.0,
        description=(
            "Max cumulative cost in USD across the task. Enforced live during the run: priced from the "
            "harness's reported cost when it reports one, else from pricing.py for the reported model or the "
            "model the run launches with. On a harness that does not report its own cost (reports_cost in "
            "docs/agents/HARNESS_PARITY.md), that model must be priced, or the task is rejected at resolution "
            "(register_pricing adds a plugin rate). A run that still cannot price a turn finishes ERROR. "
            "Overshoot is soft by one usage report (see usage_granularity) plus any calls in flight."
        ),
    )
    count_cached_input: bool = Field(
        default=False,
        description=(
            "When True, cache_read_input_tokens count toward input/total "
            "budgets. Default False — cached reads are typically free."
        ),
    )
    count_cache_creation: bool = Field(
        default=False,
        description=(
            "When True, cache_creation_input_tokens count toward input/total "
            "budgets. Only a harness that reports a cache-write bucket has anything "
            "to count: Claude Code and Codex (0.156.1 on) report their cache writes, "
            "and a cache write joins the input budgets only with this flag. Default False."
        ),
    )
    stop_early: bool | None = Field(
        default=None,
        description=(
            "Run-level early-stop KILL SWITCH — there is no run-level master arm. Arming is "
            "per-criterion: a live-observable criterion's stop_early: block alone activates "
            "the run's early-stop check. None (default): armed criteria decide; the run may "
            "end early once they resolve mid-run (pass-stop when the weighted share of the "
            "on_pass=stop subset that already passed meets stop_early_gate_threshold, with "
            "every still-undecided criterion counted as not passed; fail-stop when the weighted "
            "share of the armed set cannot reach it even if every still-undecided armed "
            "criterion passes — deferred while any pass-capable armed criterion "
            "is undecided, so a misfire never truncates the recall signal; a decide_within "
            "timeout latches an effective fail that feeds the same fail-stop rule). False: "
            "force-disarm every criterion's block for this run — the one-line experiment/"
            "variant override that turns a smoke flavor back into an authoritative, "
            "non-truncated run. True is rejected at resolution time (the master arm was "
            "removed; put a stop_early: block on the criterion instead). An armed run "
            "requires a single-shot task on a cooperative-stop agent; every unsupported "
            "combination is rejected at resolution time."
        ),
    )
    stop_early_gate_threshold: float = Field(
        default=DEFAULT_STOP_EARLY_GATE_THRESHOLD,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum weighted share of ARMED criteria that passed (each armed criterion counts 1 "
            "if it passed its own pass_threshold, else 0; over the armed subset only) required "
            "for an EARLY-STOPPED run to gate as a pass (a run that completes naturally gates "
            "strict-AND over the full criteria set, armed or not). The live early-stop triggers "
            "check the same weighted pass/fail share against this threshold: a fail-stop fires "
            "once the share cannot reach the threshold even if every still-undecided armed "
            "criterion passes (a decide_within timeout counts as a fail here); a pass-stop "
            "fires once the share of the on_pass=stop subset meets the threshold with every "
            "still-undecided criterion counted as not passed. Default 1.0 reproduces strict-AND "
            "behavior exactly (a share of 1.0 requires every armed criterion to have actually "
            "passed) - lowering it lets a low-weight armed criterion's failure (or timeout) be "
            "absorbed without truncating the run."
        ),
    )

    def budgeted_tokens(
        self, *, uncached_input: int, output: int, cache_creation: int, cache_read: int
    ) -> tuple[int, int, int]:
        """``(input, output, total)`` as this block counts them.

        A cache bucket joins the input total only when its flag is set.
        """
        input_tokens = uncached_input
        if self.count_cache_creation:
            input_tokens += cache_creation
        if self.count_cached_input:
            input_tokens += cache_read
        return input_tokens, output, input_tokens + output
