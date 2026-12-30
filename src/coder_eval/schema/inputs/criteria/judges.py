"""The criteria that ask a model: an LLM judge over text, and an agent judge with tools."""

# Each concrete criterion narrows the base ``type: str`` to its ``Literal[...]`` tag (the standard
# pydantic discriminated-union pattern), which pyright reads as a variable-invariance violation.
# pyright: reportIncompatibleVariableOverride=false

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import Literal, NamedTuple, Self

from pydantic import Field, field_validator, model_validator

from coder_eval.schema.inputs.agent_config import BaseAgentConfig, ResolvedAgentConfig
from coder_eval.schema.inputs.container_paths import (
    REFERENCE_DIR_TOKEN,
    command_uses_token,
    host_paths,
    path_uses_token,
    require_bare_tokens,
)
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion, default_judge_agent_config
from coder_eval.schema.inputs.judge_defaults import DEFAULT_JUDGE_MODEL


class ReferenceLimits(NamedTuple):
    """The most reference text that a judge takes; over either limit it does not grade."""

    files: int
    bytes: int


DEFAULT_REFERENCE_LIMITS = ReferenceLimits(files=200, bytes=2 * 1024 * 1024)
MAX_REFERENCE_LIMITS = ReferenceLimits(files=1_000, bytes=16 * 1024 * 1024)


class JudgeCriterion(BaseSuccessCriterion):
    """What both judges take: the rubric, which trajectory blocks to show, and the transcript caps.

    A judge reports through a single ``submit_verdict`` tool call with ``score`` (float),
    ``rationale`` (string) and ``findings`` (list of strings). An ``llm_judge`` score outside
    [0.0, 1.0] is asked for again, up to three attempts, and then the criterion is unmeasured; the
    agent judge is told to retry in the same session, and an invalid last call scores 0.0. Any
    other reply with no valid verdict scores 0.0 with an error.
    """

    removed_keys = MappingProxyType(
        {
            "verdict_channel": "verdict_channel is not a field: the submit_verdict "
            + "tool channel is the only path. Delete this field from your task YAML."
        }
    )

    # Overrides the 0.9 default, which is calibrated for binary checks. Judges produce
    # continuous scores that rarely emit 1.0 even for excellent solutions.
    pass_threshold: float = Field(default=0.7, ge=0.0, le=1.0, description="Minimum score to pass (default 0.7).")

    @property
    def makes_paid_calls(self) -> bool:
        return self.enabled

    @property
    def reference_limits(self) -> ReferenceLimits:
        """The one limit that `plan`, the judge's copy and its redaction keys use."""
        return DEFAULT_REFERENCE_LIMITS

    files: list[str] = Field(
        default_factory=list,
        description=(
            "Paths whose contents are attached to the judge prompt. Plain entries are sandbox-relative; "
            "entries prefixed with '$REFERENCE_DIR/' are read from the host filesystem relative to "
            "the task's reference directory (useful for shared rubrics outside the sandbox). "
            "Missing files are rendered as '<file not found>' so the rubric can penalize them. A "
            "'$REFERENCE_DIR/' entry that exists but is not readable UTF-8 text is refused. An "
            "agent_judge can also read the sandbox copy with its tools."
        ),
    )

    def token_fields(self, token: str) -> tuple[str, ...]:
        return ("files",) if any(path_uses_token(path, token) for path in self.files) else ()

    def host_files(self, reference_dir: Path | None) -> tuple[Path, ...]:
        return host_paths(self.files, reference_dir)

    @field_validator("files", mode="after")
    @classmethod
    def _require_bare_tokens(cls, files: list[str]) -> list[str]:
        """Refuse a ``files`` entry that spells ``${REFERENCE_DIR}``."""
        for path in files:
            require_bare_tokens(path, "files entry")
        return files

    enabled: bool = Field(
        default=True,
        description=(
            "Master toggle for this criterion. When False the judge is NOT run — the criterion "
            "is `not_evaluated` with no score and no LLM cost, so it neither passes nor fails the "
            "grade. Useful for A/B comparisons across experiment variants where you want to keep "
            "the criterion in the YAML but not run it under a specific variant."
        ),
    )
    prompt: str = Field(
        description=(
            "Grading instructions shown to the judge. Describe what 'good' looks like "
            "and how observations map to a 0.0-1.0 score."
        )
    )
    include_agent_output: bool = Field(
        default=False,
        description=(
            "When true, include every message of the latest agent turn in the judge prompt, in "
            "order, and the turn's last message again as its final reply when the turn wrote text "
            "before it, each wrapped as UNTRUSTED DATA. A text over max_file_chars keeps its start "
            "and its end. No-op without a trajectory. Default false because the agent's narration "
            "is usually redundant with the files it produced."
        ),
    )
    include_tool_calls: bool = Field(
        default=False,
        description=(
            "When true, include the latest agent turn's tool calls, one entry each. A long command keeps "
            "its head and its tail around a marker, and the list is cut at max_file_chars, keeping its "
            "start and its end. No-op without a trajectory."
        ),
    )
    include_dialog: bool = Field(
        default=False,
        description=(
            "When true, include the full user<->agent conversation across all turns "
            "in the judge prompt. In simulation mode the user side is written by "
            "simulation.turns or by an LLM simulator, which may invent premises — "
            "the judge should not take a claim made only by the user as evidence of what the "
            "agent did, and not penalize the agent for going along with it unless the task "
            "description contradicts it."
        ),
    )
    max_dialog_chars: int = Field(
        default=80_000,
        gt=0,
        description=(
            "Aggregate cap on dialog text rendered into the judge prompt. Prevents an "
            "N-turn simulation from blowing out the judge's context window. Per-message "
            "truncation uses max_file_chars; trailing turns are dropped when this "
            "aggregate budget is exceeded (a degraded note is recorded)."
        ),
    )
    capture_transcript: bool = Field(
        default=True,
        description=(
            "When true, persist a ``JudgeTranscript`` (raw verdict + rendered prompts + token "
            "usage, plus the judge's own tool calls for agent_judge) to a sibling "
            "``judge/<grade>-<idx>.yaml`` file beside the grade. Set to false to drop the "
            "transcript when on-disk size matters (e.g. 1000-row datasets). The verbose "
            "``findings`` field on the result is persisted regardless."
        ),
    )
    max_transcript_chars: int = Field(
        default=100_000,
        gt=0,
        description=(
            "Aggregate cap on captured transcript text (raw_verdict + judge_prompt + "
            "judge_system_prompt, plus tool-call detail / result preview lines for "
            "agent_judge). Budget is split 60% verdict / 30% prompt / 10% system, tool calls "
            "taking their share first. Truncation marks the transcript as ``truncated=True``."
        ),
    )


class LLMJudgeCriterion(JudgeCriterion):
    """Have an LLM grade the task's final state against an author-supplied prompt.

    The judge can be given any combination of: sandbox files, the agent's last-turn
    output, a tool-call summary, and the reference solution. The verdict tool call is
    forced via ``tool_choice`` where the model takes a forced tool; a reply with no tool call
    scores 0.0.
    """

    type: Literal["llm_judge"] = "llm_judge"

    include_reference: bool = Field(
        default=True,
        description=(
            "When true (default) and task.reference is set, inline the WHOLE reference "
            "directory into the judge prompt (one labelled block per file). ``plan`` refuses a "
            f"reference over {DEFAULT_REFERENCE_LIMITS.files} text files or "
            f"{DEFAULT_REFERENCE_LIMITS.bytes // 1024**2} MiB of text. Silently omitted "
            "if no reference is configured. Never shown to the agent. Set to false to attach "
            "only specific assets via ``$REFERENCE_DIR/<path>`` entries in ``files``, or to "
            "let the reference drive ``reference_comparison`` without showing it to the grader."
        ),
    )
    model: str | None = Field(
        default=None,
        description=(
            "Judge model id (e.g. 'anthropic.claude-sonnet-4-6'). Leave unset to fall back to "
            "checker_context.api_route.model when set, else the built-in default "
            f"({DEFAULT_JUDGE_MODEL!r}) — the fallback is never the agent's own model, so an "
            "unpinned judge grades identically across agent-model A/Bs. "
            "On a BedrockRoute / DirectRoute the value is auto-translated: "
            "trailing '-vN[:M]' suffixes and the 'anthropic.' prefix are stripped where "
            "the backend doesn't accept them; on Bedrock the cross-region inference-profile "
            "prefix is added based on AWS_REGION."
        ),
    )
    temperature: float = Field(
        default=0.0,
        ge=0.0,
        le=2.0,
        description=(
            "Sampling temperature for the judge model. 0.0 keeps grading deterministic. A Claude "
            "model that takes only adaptive thinking (Opus 4.7 and later, Sonnet 5 and later, "
            "Haiku 5 and later, Fable, Mythos) refuses it: on the Anthropic and Bedrock routes the "
            "judge sends it none, and plan refuses a value other than 0.0; a LiteLLM judge sends it."
        ),
    )
    max_tokens: int = Field(
        default=2000,
        gt=0,
        description=(
            "Output token cap. Defaults to 2000 — large enough for the verbose verdict "
            "(score + rationale + a handful of findings) without runaway."
        ),
    )
    max_file_chars: int = Field(
        default=20_000,
        gt=0,
        description=(
            "Per-file content truncation applied before building the prompt; it also caps the trajectory blocks "
            "(agent_output, dialog turns, the tool-call list)."
        ),
    )


class AgentJudgeCriterion(JudgeCriterion):
    """Spawn a Claude Code SDK agent as the judge.

    The judge runs in an isolated copy of the sandbox with the built-in tools of its
    ``allowed_tools`` (Bash, Read, Glob and Grep by default) and reports by calling the in-process ``submit_verdict``
    MCP tool exactly once. The SDK has no ``tool_choice`` equivalent, so the channel relies
    on system-prompt discipline, as for an ``llm_judge`` on a model that refuses a forced tool:
    a judge that never calls it scores 0.0 with a "did not call submit_verdict" diagnostic.

    It works in the sandbox copy and can load files via its tools; ``files``
    pre-attaches selected contents to the prompt envelope, and the two compose.

    SECURITY: the judge runs with the evaluator's API credentials and can execute
    arbitrary Bash by default over a copy of the agent's files: in a container of its
    own under ``driver: docker``, on the HOST under ``driver: tempdir``. Use
    ``llm_judge`` for adversarial generation, and narrow ``allowed_tools`` per task
    when Bash is not needed.
    """

    type: Literal["agent_judge"] = "agent_judge"

    include_reference: bool = Field(
        default=True,
        description=(
            "When true (default) and task.reference is set, copy the reference tree to a "
            "read-only path outside the judge's working directory, which the prompt names, for "
            "Read/Glob browsing. It is staged, not inlined into the prompt — use "
            "``$REFERENCE_DIR/<path>`` entries in ``files`` to pre-attach specific assets as "
            "text. ``plan`` refuses a reference over max_reference_files or max_reference_bytes. "
            "Silently omitted if no reference is configured. Set to false if a reference "
            "is configured for ``reference_comparison`` only and should NOT be visible to the "
            "judge."
        ),
    )
    max_reference_files: int = Field(
        default=DEFAULT_REFERENCE_LIMITS.files,
        ge=1,
        le=MAX_REFERENCE_LIMITS.files,
        description=(
            f"The most text files that the reference can hold (default {DEFAULT_REFERENCE_LIMITS.files}, at most "
            f"{MAX_REFERENCE_LIMITS.files}). ``plan`` and the grade refuse a larger one. A file that is empty or "
            "not UTF-8, and a symlink, do not count."
        ),
    )
    max_reference_bytes: int = Field(
        default=DEFAULT_REFERENCE_LIMITS.bytes,
        ge=1,
        le=MAX_REFERENCE_LIMITS.bytes,
        description=(
            f"The most bytes of text that the reference can hold (default {DEFAULT_REFERENCE_LIMITS.bytes}, at most "
            f"{MAX_REFERENCE_LIMITS.bytes}). ``plan`` and the grade refuse a larger one. The files that "
            "max_reference_files does not count do not count here either."
        ),
    )

    @property
    def reference_limits(self) -> ReferenceLimits:
        return ReferenceLimits(self.max_reference_files, self.max_reference_bytes)

    max_file_chars: int = Field(
        default=20_000,
        gt=0,
        description=(
            "Per-message truncation budget for the pre-attached files and the trajectory blocks "
            "(agent_output, dialog turns, the tool-call list)."
        ),
    )
    max_turns: int = Field(
        default=50,
        gt=0,
        description=(
            "Inner-loop turn limit for the judge agent. Generous default — typical judge runs "
            "use 5-15 turns; the cap mostly matters when grading complex multi-file solutions "
            "where the judge needs to read across many files. ``turn_timeout`` (default 300s) "
            "bounds wall-clock per turn, so the practical cost cap is tokens, not time."
        ),
    )
    turn_timeout: int = Field(
        default=300,
        ge=10,
        description="Wall-clock timeout for the judge turn (seconds). Minimum 10.",
    )
    agent: ResolvedAgentConfig = Field(
        default_factory=default_judge_agent_config,
        description=(
            "Judge agent configuration. Defaults to a sonnet, bypass-permissions judge that is "
            "offered Bash, Read, Glob and Grep; set allowed_tools to change the set. Override fields per task as "
            "needed, naming the kind in ``type``. For security, the judge always runs with "
            "setting_sources=[] regardless of what this field declares, and a kind that cannot "
            "host the verdict tool in-process is refused at plan."
        ),
    )

    @field_validator("agent", mode="after")
    @classmethod
    def _require_a_kind(cls, agent: BaseAgentConfig) -> BaseAgentConfig:
        """Refuse a supplied ``agent:`` block that names no kind.

        A kindless block builds a bare ``BaseAgentConfig``, which carries none of the
        offered and pre-approved tools and bypass mode the default factory sets, and which no harness
        can spawn.
        """
        if agent.type is None:
            raise ValueError("a judge's `agent:` block must name its `type` (for example `type: claude-code`)")
        return agent

    def token_fields(self, token: str) -> tuple[str, ...]:
        """``files``, and ``agent`` when a hook, a setting or a tool rule of the judge names ``token``.

        The judge replaces ``system_prompt``, so that field does not count. ``prompt`` is prose that can
        mention a token and not need it, so it does not count either.
        """
        used = command_uses_token(self.agent.model_dump_json(exclude={"system_prompt"}), token)
        return (*super().token_fields(token), *(("agent",) if used else ()))

    @model_validator(mode="after")
    def _agent_that_needs_the_reference_gets_it(self) -> Self:
        if not self.include_reference and "agent" in self.token_fields(REFERENCE_DIR_TOKEN):
            raise ValueError(
                f"`agent` uses {REFERENCE_DIR_TOKEN}, which the judge has only with a staged reference; "
                + "set include_reference: true"
            )
        return self


type AnyJudgeCriterion = LLMJudgeCriterion | AgentJudgeCriterion
"""Either judge, where a reader needs a field each declares on its own (``include_reference``, ``max_file_chars``)."""
