"""What an agent harness honors of the uniform ``BaseAgentConfig`` fields."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Literal, Self

from pydantic import ConfigDict, Field, ValidationInfo, field_serializer, field_validator, model_validator

from coder_eval.schema.inputs.agent_config import SystemPromptMode
from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES, TOOL_NAME_ALIASES, PermissionMode


RawKind = Literal["cli_line", "sdk_message"]
"""What a harness line's ``line`` holds: the CLI's own line, or a vendor SDK message serialised."""


class Enforcement(StrEnum):
    """Whether a harness honors a uniform agent field."""

    ENFORCED = "enforced"
    UNSUPPORTED = "unsupported"


class UsageGranularity(StrEnum):
    """How often a harness reports token usage on the event stream, which bounds a budget's overshoot."""

    GENERATION = "generation"
    STEP = "step"
    TURN = "turn"


class TimingBasis(StrEnum):
    """Where a harness's recorded stamps come from, which decides who stamps a tool and a window."""

    TURN_CLOCK = "turn_clock"
    CLI_EPOCH_MS = "cli_epoch_ms"


_LEADING_NUMBERS = re.compile(r"\d+(?:\.\d+)*")
"""The dotted integers a version string opens with: ``2.1.278 (Claude Code)`` is ``(2, 1, 278)``."""


def _numbers(version: str) -> tuple[int, ...] | None:
    """The leading dotted integers of a version string, or ``None`` when it opens with none."""
    match = _LEADING_NUMBERS.match(version)
    return tuple(int(part) for part in match.group().split(".")) if match else None


class VersionRange(Input):
    """The harness CLI versions a decoder was written against: ``[minimum, below)``.

    Both bounds are optional and compare on the leading dotted integers only, so a version
    string that carries a suffix is still comparable. An unbounded range admits everything,
    including a version nothing can parse.
    """

    model_config = ConfigDict(frozen=True)

    minimum: str | None = Field(default=None, description="The oldest version admitted, inclusive.")
    below: str | None = Field(default=None, description="The first version refused, exclusive.")

    @field_validator("minimum", "below")
    @classmethod
    def _bound_opens_with_numbers(cls, value: str | None) -> str | None:
        """Refuse a bound nothing can compare against, which would disable the check silently."""
        if value is not None and _numbers(value) is None:
            raise ValueError(f"a version bound must open with dotted integers, got {value!r}")
        return value

    @model_validator(mode="after")
    def check_the_window_is_not_empty(self) -> Self:
        """Refuse a window no version can fall in, which would read as "every version is wrong"."""
        lower, upper = self._bounds()
        if lower is not None and upper is not None and lower >= upper:
            raise ValueError(f"the range [{self.minimum}, {self.below}) admits no version")
        return self

    def __str__(self) -> str:
        """``[minimum, below)``, or the one bound it has, or ``any`` when it admits every version."""
        if self.minimum is not None and self.below is not None:
            return f"[{self.minimum}, {self.below})"
        if self.minimum is not None:
            return f">= {self.minimum}"
        return f"< {self.below}" if self.below is not None else "any"

    def contains(self, version: str) -> bool:
        """Whether ``version`` falls inside the range. An unbounded range contains everything."""
        lower, upper = self._bounds()
        if lower is None and upper is None:
            return True
        found = _numbers(version)
        if found is None:
            return False
        return (lower is None or found >= lower) and (upper is None or found < upper)

    def _bounds(self) -> tuple[tuple[int, ...] | None, tuple[int, ...] | None]:
        lower = None if self.minimum is None else _numbers(self.minimum)
        upper = None if self.below is None else _numbers(self.below)
        return lower, upper


class HarnessContract(Input):
    """The per-agent declaration of which uniform fields reach the harness.

    A task that sets a field this contract marks ``UNSUPPORTED``, or a
    ``permission_mode`` value outside ``permission_modes``, is rejected at
    resolution. Every registered agent class declares one.
    """

    model_config = ConfigDict(frozen=True)

    system_prompt: Enforcement = Field(description="Whether agent.system_prompt reaches the harness.")
    system_prompt_semantics: SystemPromptMode | None = Field(
        default=None,
        description=(
            "How the prompt combines with the harness's own system prompt, through the system or developer "
            "instruction channel of the model request, never the user turn. None iff system_prompt is unsupported."
        ),
    )
    plugin_skills: Enforcement = Field(description="Whether the skills of agent.plugins reach the harness.")
    permission_mode: Enforcement = Field(description="Whether agent.permission_mode is honored.")
    allowed_tools: Enforcement = Field(
        description=(
            "Whether the harness offers only the tools agent.allowed_tools names (and pre-approves them "
            "where it asks for approval)."
        )
    )
    disallowed_tools: Enforcement = Field(description="Whether agent.disallowed_tools denies the harness's tools.")
    cooperative_stop: bool = Field(description="Whether communicate() honors the should_stop poll.")
    usage_granularity: UsageGranularity = Field(
        description=(
            "How often the harness reports a usage delta (GenerationEnded.usage_delta): per model generation, "
            "per agent-loop step, or once per attempt. A budget can overshoot by one such report."
        )
    )
    timing_basis: TimingBasis = Field(
        description=(
            "Where recorded stamps come from: turn_clock (the runner stamps the turn bracket, every tool and "
            "every window from the attempt's one TurnClock) or cli_epoch_ms (the adapter passes the CLI's own "
            "stamps for windows and main-thread tools)."
        )
    )
    reports_cost: bool = Field(
        default=False,
        description=(
            "Whether every finished turn with usage carries a cost the harness computed for any model it can "
            "run. When False, run_limits.max_usd requires that pricing.py prices the model the run launches "
            "with."
        ),
    )
    hidden_model_calls: bool = Field(
        default=False,
        description=(
            "Whether the harness makes model calls that its stream does not show (for example session titles), "
            "so a rate-card cost of its turns is a floor."
        ),
    )
    reports_first_output_latency: bool = Field(
        default=False,
        description=(
            "Whether the decoder reports the start of a model request and its first output item, so that a "
            "main-thread agent step can record first_output_latency_ms. A step can still have None: an older "
            "CLI in the version range can leave the two moments out."
        ),
    )
    honours_route: bool = Field(
        default=False,
        description=(
            "Whether the launch reads LaunchSpec.route: the backend (--backend / API_BACKEND) reaches the agent's "
            "model calls. When False, the plan gives the agent no route; the judge and simulator routes are "
            "still resolved as for any task."
        ),
    )
    permission_modes: frozenset[PermissionMode] | None = Field(
        default=None,
        description=(
            "The permission_mode values honored, each with its Claude Code meaning. None iff permission_mode "
            "is unsupported."
        ),
    )
    sdk_package: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
        description=(
            "The vendor SDK distribution whose notifications stream.jsonl stores, or None when it stores the "
            "CLI's own lines. A stream of SDK notifications replays only with that SDK installed at the "
            "recorded version."
        ),
    )
    stall_seconds: int | None = Field(
        default=None,
        ge=1,
        description=(
            "How long the runner waits for output while a generation is open and no tool is running before it "
            "calls the turn stalled, at least one second. None disarms the stall watchdog."
        ),
    )
    version_range: VersionRange | None = Field(
        default=None,
        description="The harness CLI versions this decoder was written against. None admits every version.",
    )
    empty_turn_exempt: bool = Field(
        default=False,
        description=(
            "Whether a turn that produced no model generation is still a completed turn. True for the "
            "agentless kind, which runs no model at all."
        ),
    )
    home_files: tuple[str, ...] = Field(
        default=(),
        description=(
            "The HOME-relative POSIX paths that the harness asks an isolated driver to copy from the host "
            "HOME into the agent's HOME; a path that is not a file on the host is skipped. An absolute "
            "path, a '.' or '..' part, an empty part, a NUL, a backslash and a '*', '?' or '[' are refused. "
            "CODER_EVAL_NO_CLAUDE_MOUNT makes the driver copy none of them."
        ),
    )
    login_files: tuple[str, ...] = Field(
        default=(),
        description=(
            "The HOME-relative POSIX paths of the host's own login. An isolated driver copies them as it "
            "copies home_files, but only when the agent's credential is that login: a direct route, or a "
            "harness that reads no route, on which no credential_variables name is set with a value. Same "
            "path rules as home_files. CODER_EVAL_NO_CLAUDE_MOUNT makes the driver copy none of them."
        ),
    )
    home_dirs: tuple[str, ...] = Field(
        default=(),
        description=(
            "The HOME-relative paths (a folder or a file) the harness writes its own state to (a login, sessions, "
            "a launch file). A working_dir capture never copies out the top folder or file of each, at any depth. "
            "Same path rules as home_files."
        ),
    )
    session_resume: bool = Field(
        default=False,
        description=(
            "Whether a new process can continue the conversation a previous turn left, from the session id "
            "the decoder reported. Dialog mode needs it: every turn is its own process, so a harness that "
            "cannot resume would answer each user utterance with no memory of the last. False refuses "
            "simulation.enabled at plan."
        ),
    )
    credential_variables: tuple[str, ...] = Field(
        default=(),
        description=(
            "On a direct route, or for a harness that reads no route, the environment variables the harness "
            "reads its credential from, in the order coder-eval enforces: the agent gets the first one it "
            "inherits with a value through its launch, and its launch blanks every later one. Empty when the "
            "harness does not say. Only the names are ever logged."
        ),
    )

    @field_validator("home_files", "login_files", "home_dirs")
    @classmethod
    def _home_paths_stay_inside_home(cls, entries: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        """Refuse an entry outside HOME, one that a POSIX path would rewrite, or one with a glob character.

        The raw string is split, not a `PurePosixPath`, which folds ``a//b`` into ``a/b``. An
        absolute path splits with an empty first part. The capture matches its ignore set with
        fnmatch, so a ``*``, ``?`` or ``[`` would act as a pattern.
        """
        for entry in entries:
            parts = entry.split("/")
            if "\\" in entry or "\0" in entry or {".", "..", ""} & set(parts):
                raise ValueError(
                    f"{info.field_name} entry {entry!r} must be a relative POSIX path inside HOME: no leading '/', "
                    + "no '.' or '..' part, no empty part, no NUL and no backslash"
                )
            if {"*", "?", "["} & set(entry):
                raise ValueError(f"{info.field_name} entry {entry!r} must not hold '*', '?' or '['")
        return entries

    @property
    def private_home_names(self) -> frozenset[str]:
        """The top HOME folder or file of each `home_files`, `login_files` and `home_dirs` entry: what a
        capture drops."""
        return frozenset(entry.split("/", 1)[0] for entry in (*self.home_files, *self.login_files, *self.home_dirs))

    @property
    def raw_kind(self) -> RawKind:
        """What stream.jsonl stores and what decode() receives: the SDK's messages when one is named."""
        return "sdk_message" if self.sdk_package is not None else "cli_line"

    @property
    def counts_model_turns(self) -> bool:
        """Whether the stream opens one inner turn per model response, so run_limits counts model turns."""
        return self.cooperative_stop and self.usage_granularity is not UsageGranularity.TURN

    @model_validator(mode="after")
    def check_semantics_matches_prompt_support(self) -> Self:
        """Require a semantics value exactly when the system prompt is enforced."""
        if (self.system_prompt is Enforcement.ENFORCED) != (self.system_prompt_semantics is not None):
            raise ValueError(
                "system_prompt_semantics must be set when system_prompt is 'enforced' and must be None "
                + f"when it is 'unsupported' (got system_prompt={self.system_prompt.value!r}, "
                + f"system_prompt_semantics={self.system_prompt_semantics!r})"
            )
        return self

    @model_validator(mode="after")
    def check_modes_match_permission_support(self) -> Self:
        """Require a non-empty value set exactly when permission_mode is enforced."""
        enforced = self.permission_mode is Enforcement.ENFORCED
        if enforced != (self.permission_modes is not None) or self.permission_modes == frozenset():
            raise ValueError(
                "permission_modes must be a non-empty set when permission_mode is 'enforced' and None when it "
                + f"is 'unsupported' (got permission_mode={self.permission_mode.value!r}, "
                + f"permission_modes={self.permission_modes!r})"
            )
        return self

    @field_serializer("permission_modes")
    def _sorted_modes(self, modes: frozenset[PermissionMode] | None) -> list[str] | None:
        return None if modes is None else sorted(str(mode) for mode in modes)


class ToolNameMap(Input):
    """Each canonical tool name -> the harness's native tools it stands for.

    Total and closed over ``CANONICAL_TOOL_NAMES``: an empty tuple means the harness
    has no such tool, so no name is ever silently dropped.
    """

    model_config = ConfigDict(frozen=True)

    names: dict[str, tuple[str, ...]] = Field(description="Canonical tool name -> native tool names.")
    mcp_names: bool = Field(default=False, description="Whether mcp__<server>__<tool> names reach the harness.")
    ungranted: frozenset[str] = Field(
        default=frozenset(),
        description=(
            "The canonical tools the harness has but cannot grant in an allowlist, because no tool "
            "restriction holds what they do. plan --strict refuses them in agent.allowed_tools; plan "
            "drops them with a warning when the list holds another entry, and refuses a list of them only."
        ),
    )

    @model_validator(mode="after")
    def check_total_over_canonical_names(self) -> Self:
        """Require one row per canonical tool name, a native tool per ungranted name, and an alias
        ungranted exactly when its target is."""
        missing = sorted(CANONICAL_TOOL_NAMES - set(self.names))
        extra = sorted(set(self.names) - CANONICAL_TOOL_NAMES)
        if missing or extra:
            raise ValueError(
                f"ToolNameMap must map every canonical tool name exactly (missing={missing}, extra={extra})"
            )
        unmapped = sorted(name for name in self.ungranted if not self.names.get(name))
        if unmapped:
            raise ValueError(f"an ungranted tool must be a canonical name the harness has: {unmapped}")
        unpaired = sorted(
            name
            for pair in TOOL_NAME_ALIASES.items()
            if len(set(pair) & self.ungranted) == 1
            for name in set(pair) - self.ungranted
        )
        if unpaired:
            raise ValueError(f"an ungranted tool and each alias of it are ungranted together (missing: {unpaired})")
        return self

    def native(self, names: Iterable[str]) -> frozenset[str]:
        """The native tools that the canonical ``names`` stand for."""
        return frozenset(native for name in names for native in self.names[name])

    @classmethod
    def from_inverse(
        cls,
        forward: Mapping[str, str],
        *,
        no_equivalent: frozenset[str],
        mcp_names: bool = False,
        ungranted: frozenset[str] = frozenset(),
    ) -> ToolNameMap:
        """Invert an adapter's native -> canonical telemetry map.

        Args:
            forward: Native tool name -> canonical name. Values outside
                ``CANONICAL_TOOL_NAMES`` are telemetry-only and dropped. An alias in
                ``TOOL_NAME_ALIASES`` shares its target's natives.
            no_equivalent: The canonical names the harness has no tool for.
            mcp_names: Whether MCP tool names reach the harness natively.
            ungranted: The canonical names the harness cannot grant in an allowlist; each alias
                in ``TOOL_NAME_ALIASES`` of one is ungranted too.

        Raises:
            ValueError: a canonical name is both mapped and in ``no_equivalent``, or in neither;
                or an ungranted name has no native tool.
        """
        mapped = {
            canonical: tuple(sorted(native for native, name in forward.items() if name == canonical))
            for canonical in set(forward.values()) & CANONICAL_TOOL_NAMES
        }
        mapped |= {alias: mapped[target] for alias, target in TOOL_NAME_ALIASES.items() if target in mapped}
        both = sorted(set(mapped) & no_equivalent)
        neither = sorted(CANONICAL_TOOL_NAMES - set(mapped) - no_equivalent)
        if both or neither:
            raise ValueError(
                "each canonical tool name must be mapped or listed in no_equivalent, exactly once "
                + f"(in both: {both}; in neither: {neither})"
            )
        ungranted |= {alias for alias, target in TOOL_NAME_ALIASES.items() if target in ungranted}
        return cls(names={**mapped, **dict.fromkeys(no_equivalent, ())}, mcp_names=mcp_names, ungranted=ungranted)
