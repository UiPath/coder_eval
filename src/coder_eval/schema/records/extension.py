"""The typed ``extra.coder_eval`` extension ATIF carries (arch#trajectory-json-atif-coder).

ATIF's ``extra`` is an untyped dict at every level. Everything coder-eval needs that ATIF has
no field for lives under one namespaced key inside it, so an ATIF reader still reads the
trajectory and a coder-eval reader validates the extension. :func:`extension_of` and
:func:`with_extension` are the only way in and out of that dict; nothing else reads
``extra["coder_eval"]``. An agent step's extension is read through :func:`agent_extension`.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, JsonValue

from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.harness_contract import HarnessContract, TimingBasis
from coder_eval.schema.records.atif import Step
from coder_eval.schema.records.common import (
    SCHEMA_VERSION,
    AgentErrorCategory,
    AttemptOutcome,
    Cost,
    Millis,
    Part,
    Reconciliation,
    Stamp,
    Timing,
    Usage,
)


EXTENSION_KEY = "coder_eval"
"""The single key under an ATIF ``extra`` dict that holds a coder-eval extension."""

BlockKind = Literal["text", "thinking", "tool_use", "tool_result"]
"""The four content-block kinds a message carries, in emission order."""

ObservationStatus = Literal["success", "error", "permission_denied", "unknown"]
"""How one tool call ended, as the harness reported it."""

FAILED_STATUSES: frozenset[ObservationStatus] = frozenset({"error", "permission_denied"})
"""A denied call is a failure, not an unknown: 0.12.7's emitter maps both to ``error``."""


class HarnessRef(Part):
    """Which harness produced a record, and the contract it ran under."""

    kind: str = Field(description="The registered harness kind, e.g. 'claude-code'.")
    version: str | None = Field(default=None, description="The harness CLI version found in the environment.")
    contract: HarnessContract | None = Field(
        default=None,
        description=(
            "The contract this run ran under: the one `plan` resolved for its config (`Harness.contract_for`)"
            " and checked it against, or, in a migrated record, the one the 0.12 run recorded. None for an entry"
            " that did not resolve, and for a migrated record that recorded no contract or one that does not fit"
            " today's model."
        ),
    )


class Requested(Part):
    """What the plan asked the harness for."""

    model: str | None = Field(
        default=None,
        description=(
            "The model the launch pinned: the config's (qualified for the route on Bedrock), else the harness's"
            " own default from a route or a setting. A directory grade and a record migrated from 0.12 hold the"
            " config's model."
        ),
    )
    permission_mode: PermissionMode | None = Field(default=None, description="The requested permission mode.")
    allowed_tools: list[str] | None = Field(default=None, description="Canonical tool names the run allowed.")
    disallowed_tools: list[str] | None = Field(default=None, description="Canonical tool names the run denied.")
    skills_offered: list[str] | None = Field(default=None, description="Skills staged for the run.")


class Applied(Part):
    """What the harness reported back that it actually used. ``None`` is 'never read back'."""

    model: str | None = Field(default=None, description="The model the harness reported using.")
    skills_listed: list[str] | None = Field(default=None, description="Skills the harness listed at startup.")
    tools_listed: list[str] | None = Field(
        default=None,
        description="Built-in tools the harness listed at startup, in its own names; MCP tools are in mcp_tools.",
    )
    mcp_tools: list[str] | None = Field(default=None, description="MCP tools the harness listed at startup.")
    system_prompt_semantics: str | None = Field(
        default=None, description="How the harness combined the system prompt: append, replace or unknown."
    )
    launch_options: dict[str, JsonValue] | None = Field(
        default=None,
        description=(
            "The vendor options object the launch built, as the harness serialised it. It is archived"
            " user data and is NOT redacted: it can carry the agent's environment, and so a credential."
        ),
    )


class HarnessInfo(HarnessRef):
    """The harness on an execution record: which one, under what contract, asked what, applied what."""

    contract_reported: dict[str, JsonValue] | None = Field(
        default=None,
        description="The contract exactly as the run recorded it, kept when that shape is not today's.",
    )
    requested: Requested = Field(default_factory=Requested, description="What the plan asked for.")
    applied: Applied = Field(default_factory=Applied, description="What the harness reported back.")


class ProviderCall(Part):
    """One upstream API call priced proxy-side, which the SDK's own totals do not carry.

    Only a gateway backend records these: the vendor transport drops the real per-call cost and
    cache buckets before the host sees them, so a proxy callback captures each call and the
    runner joins them onto the turn.
    """

    call_id: str | None = Field(default=None, description="The upstream generation id.")
    cost: Cost = Field(default_factory=Cost, description="What this call actually cost.")
    usage: Usage = Field(default_factory=Usage, description="The call's own token buckets.")


class ProviderRetry(Part):
    """One provider request that failed and that the harness retried by itself."""

    at: Stamp | None = Field(
        default=None, description="When coder-eval stored the line that announced it, on the runner's clock, in UTC."
    )
    kind: AgentErrorCategory = Field(description="The error class the harness's own table gives the code.")
    code: str | None = Field(default=None, description="The vendor's own error category, as it spelled it.")
    message: str = Field(
        description=(
            "The vendor's error text, capped as a crash reason is; "
            "'retry <n>' when the vendor sends no text (Claude Code)."
        )
    )
    http_status: int | None = Field(default=None, description="The upstream HTTP status, when the vendor sent one.")


class ModelSpend(Part):
    """One model's share of a turn."""

    usage: Usage = Field(default_factory=Usage, description="The tokens this model burned.")
    cost: Cost | None = Field(
        default=None, description="What this model cost; None when the split of the bill is unmeasured."
    )


class TurnEntry(Part):
    """One ``communicate()`` call: its outcome, its own usage and its own four timing buckets."""

    turn: int = Field(ge=1, description="One-based turn number within the replicate.")
    attempt: int = Field(default=1, ge=1, description="One-based attempt number for this turn.")
    started_at: Stamp | None = Field(default=None, description="When the turn started.")
    ended_at: Stamp | None = Field(default=None, description="When the turn ended.")
    outcome: AttemptOutcome = Field(description="How the attempt ended.")
    stop_reason: str | None = Field(default=None, description="Why the turn stopped, as the harness reported it.")
    hit_tool_call_cap: bool = Field(
        default=False,
        description="Whether the tool-call cap latched in this attempt, also when its last fact reached the cap.",
    )
    error: str | None = Field(default=None, description="The failure text on a crashed or timed-out turn.")
    usage: Usage = Field(default_factory=Usage, description="Tokens this turn burned.")
    reconciliation: Reconciliation | None = Field(
        default=None, description="Tokens billed on this turn that no generation surfaced."
    )
    cost: Cost | None = Field(default=None, description="What this turn cost.")
    by_model: dict[str, ModelSpend] | None = Field(
        default=None,
        description="Per-model usage and cost, when the turn ran two or more models. The entries add up to usage.",
    )
    provider_calls: list[ProviderCall] = Field(
        default_factory=list, description="Per-call prices a proxy captured; empty on every other backend."
    )
    provider_retries: list[ProviderRetry] = Field(
        default_factory=list,
        description="Provider requests that failed and that the harness retried by itself, in arrival order.",
    )
    harness_reported_turns: int | None = Field(
        default=None, description="Inner-loop turns the harness reported for this call."
    )
    assistant_turns: int | None = Field(
        default=None,
        description="Agent messages the harness counted for this attempt. Its own number, not the step count.",
    )
    final_reply: str | None = Field(default=None, description="The agent's final reply text.")
    timing: Timing = Field(default_factory=Timing, description="The turn's four wall-clock buckets.")
    model: str | None = Field(default=None, description="The model this turn ran on.")
    duration_ms: Millis | None = Field(default=None, description="The turn's wall clock.")
    result_subtype: str | None = Field(default=None, description="The harness's own coarse end-status label.")
    is_error: bool | None = Field(default=None, description="Whether the harness called the finished turn errored.")
    agent_output: str | None = Field(
        default=None, description="The main-thread text of the turn's text facts, as the harness gave it."
    )


class TrajectoryExtension(Part):
    """``Trajectory.extra.coder_eval``: everything about the run ATIF has no field for."""

    schema_version: Literal["1"] = Field(
        default=SCHEMA_VERSION, description="Extension major version. A reader refuses anything else."
    )
    timing_basis: TimingBasis = Field(
        default=TimingBasis.TURN_CLOCK, description="Which clock the timing buckets were measured on."
    )
    harness: HarnessRef = Field(description="The harness that produced the trajectory.")
    requested: Requested = Field(default_factory=Requested, description="What the plan asked for.")
    applied: Applied = Field(default_factory=Applied, description="What the harness reported back.")
    usage: Usage = Field(default_factory=Usage, description="Token totals over the replicate.")
    reconciliation: Reconciliation | None = Field(
        default=None, description="The residual that makes the step usages sum to the totals."
    )
    cost: Cost = Field(default_factory=Cost, description="What the replicate's agent turns cost.")
    turns: list[TurnEntry] = Field(default_factory=list, description="One entry per communicate() call.")


class Block(Part):
    """One content block of a message, in emission order.

    ATIF splits a message into ``message`` / ``reasoning_content`` / ``tool_calls``, which loses
    the original order, the Anthropic thinking signature and, when a message carries several
    thinking blocks, the text of each one. ``content`` carries a thinking block's own text.
    """

    kind: BlockKind = Field(description="The block kind.")
    sequence: int = Field(ge=0, description="Zero-based position within the message.")
    signature: str | None = Field(default=None, description="The signature of a thinking block.")
    tool_use_id: str | None = Field(default=None, description="The tool invocation id of a tool_use or tool_result.")
    is_error: bool | None = Field(default=None, description="Whether a tool_result block reports an error.")
    content: str | None = Field(default=None, description="A thinking block's own text.")


class AgentStepExtension(Part):
    """``Step.extra.coder_eval`` on an agent step."""

    turn: int = Field(ge=1, description="The turn this step belongs to.")
    attempt: int = Field(default=1, ge=1, description="The attempt of that turn this step belongs to.")
    inner_turn: int | None = Field(default=None, description="Position within the turn's inner loop.")
    thread_id: str | None = Field(default=None, description="The sub-agent thread, or None on the main thread.")
    parent_tool_call_id: str | None = Field(default=None, description="The tool call that spawned this thread.")
    started_at: Stamp | None = Field(default=None, description="When generation started.")
    completed_at: Stamp | None = Field(default=None, description="When the message arrived.")
    generation_ms: Millis | None = Field(default=None, description="Generation time, tool time removed.")
    first_output_latency_ms: Millis | None = Field(
        default=None,
        description=(
            "Milliseconds from request dispatch (the userMessage item, or the previous generation close "
            "when no tool call remained open) until the first model output item of this step started; "
            "None when unmeasured, inverted, or longer than the attempt."
        ),
    )
    usage: Usage = Field(default_factory=Usage, description="This step's token delta.")
    cost: Cost | None = Field(default=None, description="What this step cost.")
    message_id: str | None = Field(default=None, description="Identity of the generation this emission belongs to.")
    stop_reason: str | None = Field(default=None, description="Why the model stopped.")
    blocks: list[Block] = Field(default_factory=list, description="The message's blocks in emission order.")


class SimulatorInfo(Part):
    """The simulated user behind a user step in dialog mode."""

    model: str | None = Field(default=None, description="The model that played the user.")
    input_tokens: int | None = Field(
        default=None, description="Simulator prompt tokens outside the cache (the uncached slice)."
    )
    output_tokens: int | None = Field(default=None, description="Simulator completion tokens.")
    cache_creation: int | None = Field(default=None, description="Simulator prompt tokens written to the cache.")
    cache_read: int | None = Field(default=None, description="Simulator prompt tokens served from the cache.")
    stop_requested: bool | None = Field(default=None, description="Whether the simulator emitted its stop token.")


class UserStepExtension(Part):
    """``Step.extra.coder_eval`` on a user step."""

    turn: int = Field(ge=1, description="The turn this step belongs to.")
    attempt: int = Field(default=1, ge=1, description="The attempt of that turn this step belongs to.")
    raw_text: str | None = Field(default=None, description="The simulator's output before stop-token stripping.")
    started_at: Stamp | None = Field(default=None, description="When the simulator call started.")
    completed_at: Stamp | None = Field(default=None, description="When the simulator call ended.")
    generation_ms: Millis | None = Field(default=None, description="The simulator's generation time.")
    simulator: SimulatorInfo | None = Field(default=None, description="None for a pinned opener.")


class SystemStepExtension(Part):
    """``Step.extra.coder_eval`` on a system step."""

    turn: int = Field(ge=1, description="The turn this step belongs to.")
    attempt: int = Field(default=1, ge=1, description="The attempt of that turn this step belongs to.")
    thread_id: str | None = Field(default=None, description="The sub-agent thread, or None on the main thread.")
    trigger: str | None = Field(default=None, description="What started the compaction, as the harness named it.")
    pre_tokens: int | None = Field(
        default=None, ge=0, description="The context's tokens before the compaction, as the harness reported them."
    )
    post_tokens: int | None = Field(
        default=None, ge=0, description="The context's tokens after the compaction, as the harness reported them."
    )


class ToolCallExtension(Part):
    """``ToolCall.extra.coder_eval``."""

    canonical_name: str | None = Field(default=None, description="The canonical tool name.")
    assistant_turn_index: int | None = Field(
        default=None,
        description="Which agent message of the turn issued the call, as the harness reported it.",
    )
    native_name: str | None = Field(default=None, description="The name the harness used.")
    sequence: int | None = Field(default=None, description="Zero-based order within the turn.")
    issued_at: Stamp | None = Field(default=None, description="When the tool_use block arrived.")
    generation_completed_at: Stamp | None = Field(
        default=None, description="When the model finished emitting the tool_use block."
    )


class ObservationExtension(Part):
    """``ObservationResult.extra.coder_eval``."""

    status: ObservationStatus | None = Field(default=None, description="How the call ended.")
    execution_started_at: Stamp | None = Field(default=None, description="When execution began.")
    execution_completed_at: Stamp | None = Field(default=None, description="When execution ended.")
    duration_ms: Millis | None = Field(default=None, description="How long execution took.")
    error_message: str | None = Field(default=None, description="The failure text, when the call failed.")
    result_data: dict[str, Any] | list[Any] | None = Field(
        default=None, description="The first parsed JSON object or array in the result."
    )


def extension_of[T: Part](extra: dict[str, Any] | None, model: type[T]) -> T | None:
    """Validate the coder-eval extension inside an ATIF ``extra`` dict, or ``None`` when absent."""
    if not extra:
        return None
    payload = extra.get(EXTENSION_KEY)
    if payload is None:
        return None
    return model.model_validate(payload)


def agent_extension(step: Step, *, main_only: bool = False) -> AgentStepExtension | None:
    """The extension of an agent step, or ``None`` for any other step; with ``main_only``, also
    ``None`` for a sub-agent's step.

    Raises:
        ValidationError: the step carries a malformed extension.
    """
    if step.source != "agent":
        return None
    extension = extension_of(step.extra, AgentStepExtension)
    if extension is None or (main_only and extension.thread_id is not None):
        return None
    return extension


def with_extension(extra: dict[str, Any] | None, extension: Part) -> dict[str, Any]:
    """Write ``extension`` into a copy of ``extra``, keeping every foreign key it already holds.

    A ``None`` field is left out, and ``extension_of`` reads it back as ``None``.
    """
    return {**(extra or {}), EXTENSION_KEY: extension.model_dump(mode="json", exclude_none=True)}
