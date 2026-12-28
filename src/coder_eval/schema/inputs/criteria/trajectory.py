"""The criteria that read what the agent did: commands, CLI invocations, skills, the reference."""

# Each concrete criterion narrows the base ``type: str`` to its ``Literal[...]`` tag (the standard
# pydantic discriminated-union pattern), which pyright reads as a variable-invariance violation.
# pyright: reportIncompatibleVariableOverride=false

from __future__ import annotations

from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Annotated, ClassVar, Literal

from pydantic import Field, field_validator, model_validator

from coder_eval.schema.inputs.cli_match import (
    ArgvFacets,
    Flags,
    Positional,
    ValueFlags,
    Verb,
    VerbAnyOf,
    validate_flag_ownership,
    validate_positional,
    validate_verbs,
)
from coder_eval.schema.inputs.container_paths import REFERENCE_DIR_TOKEN, command_uses_token
from coder_eval.schema.inputs.criteria.base import (
    BaseSuccessCriterion,
    LivePolarity,
    LiveSuccessCriterion,
)
from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES, TOOL_NAME_ALIASES
from coder_eval.schema.inputs.finite import FiniteFloat
from coder_eval.schema.inputs.regex import require_regex


class RunCommandCriterion(BaseSuccessCriterion):
    """Check if a command runs successfully, with optional stdout matching.

    When ``expected_stdout`` is set, the criterion also compares the command's
    stdout against the expected value using the mode specified by ``stdout_match``.
    This subsumes the former ``program_stdout_equals`` criterion.

    Example YAML:
        success_criteria:
          # Simple exit-code check (original behavior)
          - type: "run_command"
            command: "python app.py"
            description: "Script must run successfully"

          # With stdout matching (replaces program_stdout_equals)
          - type: "run_command"
            command: "python hello.py"
            expected_stdout: "Hello, World!"
            stdout_match: "exact"
            description: "Script must output the correct text"

          # Continuous scoring from stdout (first line must be a float 0.0-1.0)
          - type: "run_command"
            command: "python score.py"
            score_from_stdout: true
            description: "Similarity score from scoring script"

          # Also a diagnostic after a timeout or a crash (the author declares it changes nothing)
          - type: "run_command"
            command: "python check_output.py"
            read_only: true
            description: "The output file is well formed"
    """

    type: Literal["run_command"] = "run_command"
    command: str = Field(
        description=(
            "Command to execute. It trusts the workspace PATH, which the agent can write: call a trusted "
            "tool by an absolute path or from $REFERENCE_DIR."
        )
    )
    timeout: int = Field(default=30, ge=1, description="Timeout in seconds")
    expected_exit_code: int = Field(default=0, description="Expected exit code")
    ungraded_exit_code: int | None = Field(
        default=None,
        ge=3,
        le=125,
        description=(
            "The exit code by which the command says that it could not grade, for example because a login "
            "expired. The row then gets no grade, and `run --resume` grades it again; in a check between turns "
            "the dialog ends as a crash. Set it only for a trusted tool that does not pass on the exit code of "
            "the agent's code, and whose choice of this code depends on nothing that the agent can write (a login "
            "file in HOME, the workspace, a tool on PATH). From 3 to 125, because a crash gives 1 or 2; 75 is a "
            "good choice. Refused on a criterion with weight 0."
        ),
    )
    expected_stdout: str | None = Field(
        default=None, description="Expected stdout content. When set, stdout is also checked."
    )
    stdout_match: Literal["exact", "contains", "regex"] = Field(
        default="exact",
        description="How to match stdout: 'exact' (stripped), 'contains' (substring), 'regex' (pattern)",
    )
    score_from_stdout: bool = Field(
        default=False,
        description=(
            "When true, read a float score (0.0-1.0) from the first line of stdout. "
            "Remaining lines are captured as details. "
            "Non-zero exit code (except ungraded_exit_code) or parse failure -> score 0.0. "
            "Mutually exclusive with expected_stdout."
        ),
    )
    read_only: bool = Field(
        default=False,
        description=(
            "The task author's declaration, not checked and not enforced, that this command changes "
            "nothing and reaches no outside service. When true, the command also runs as a diagnostic "
            "after a terminal agent failure (a timeout, a crash, a budget stop); the diagnostic never "
            "changes the verdict. Keep it false for a command that starts real work, such as "
            "`uip maestro flow debug`."
        ),
    )

    def runs_after_failure(self) -> bool:
        """Only when the task author declared the command `read_only`."""
        return self.read_only

    @model_validator(mode="after")
    def check_ungraded_exit_code(self) -> RunCommandCriterion:
        if self.ungraded_exit_code == self.expected_exit_code:
            raise ValueError("'ungraded_exit_code' and 'expected_exit_code' must differ: one code has one meaning.")
        if self.ungraded_exit_code is not None and self.weight == 0.0:
            raise ValueError(
                "'ungraded_exit_code' needs a weight above 0: an informational command must not leave the row ungraded."
            )
        return self

    @model_validator(mode="after")
    def check_score_from_stdout_exclusivity(self) -> RunCommandCriterion:
        if self.score_from_stdout and self.expected_stdout is not None:
            raise ValueError(
                "'score_from_stdout' and 'expected_stdout' are mutually exclusive. "
                + "Use 'score_from_stdout: true' for continuous float scoring, "
                + "or 'expected_stdout' for exact/contains/regex string matching."
            )
        return self

    @model_validator(mode="after")
    def validate_stdout_regex_compiles(self) -> RunCommandCriterion:
        """Refuse an ``expected_stdout`` that does not compile when ``stdout_match`` is ``regex``."""
        if self.stdout_match == "regex" and self.expected_stdout is not None:
            require_regex(self.expected_stdout, 0, "run_command.expected_stdout")
        return self

    def token_fields(self, token: str) -> tuple[str, ...]:
        return ("command",) if command_uses_token(self.command, token) else ()

    def staged_material_field(self, reference_dir: Path | None) -> str | None:  # noqa: ARG002 — the command names it
        """``command`` when it reads ``$REFERENCE_DIR`` in the environment."""
        return "command" if self.token_fields(REFERENCE_DIR_TOKEN) else None


def _check_count_bounds(min_count: int, max_count: int | None) -> None:
    """Refuse a count range that no count can meet.

    Raises:
        ValueError: ``max_count`` is below ``min_count``.
    """
    if max_count is not None and max_count < min_count:
        raise ValueError(f"max_count ({max_count}) must be >= min_count ({min_count})")


class CliCalledCriterion(BaseSuccessCriterion, ArgvFacets):
    """Check whether a CLI invocation matching a structured pattern was recorded.

    Reads the **structured invocation lines** the recorder wrote into the run's
    stream: JSON Lines, one object per invocation, each with at minimum an
    ``argv`` list::

        {"argv": ["ixp", "projects", "get", "proj-1", "--output", "json"],
         "tool": "uip", "exit": 1, "ts": 1785416844.987}

    Only ``argv`` is required. ``tool`` lets one log serve several shadowed
    executables; ``exit`` and ``ts`` are reporting only, as is the ``rule`` a
    generated shim adds. Its ``rule_error`` is NOT ignored: it means the responses
    the agent saw were not the ones the task described.

    EVIDENCE, NOT ATTESTATION -- the recorder shims the agent itself invokes write
    the lines.

    Pure data model - the checker is ``grading.trajectory.CliCalled``. Authoring
    reference: docs/TASK_DEFINITION_GUIDE.md#cli_called
    """

    removed_keys = MappingProxyType(
        {
            "log": "cli_called has no `log` field: the recorder log is read from the "
            + "run's stream (its `src: recorder` lines), never from the workspace. "
            + "Delete this field. To record a CLI, use sandbox.record_cli; to grade the log that your own "
            + "mock writes, use a run_command criterion."
        }
    )

    type: Literal["cli_called"] = "cli_called"
    verb: Verb = None
    verb_any_of: VerbAnyOf = None
    tool: str | None = Field(
        default=None,
        description="Match only records whose 'tool' equals this (e.g. 'uip'). None matches any tool",
    )
    positional: Positional = None
    flags: Flags = None
    value_flags: ValueFlags = Field(default_factory=lambda: ["output"])
    min_count: int = Field(
        default=1,
        ge=0,
        description=(
            "Minimum matching invocations. Combine min_count: 0 with max_count: 0 for must-NOT-match. "
            "Scoring is BINARY (in vs out of bounds), unlike command_executed's fractional field of "
            "the same name"
        ),
    )
    max_count: int | None = Field(
        default=None,
        ge=0,
        description="Maximum number of matching invocations. None means no upper bound; 0 forbids the call",
    )
    ignore_flags: list[str] = Field(
        default_factory=lambda: ["output"],
        description=(
            "Flag names dropped before matching. Defaults to ['output'] so grading never depends on "
            "--output json, which is outcome-invisible. An ignored flag that takes a value must also "
            "appear in value_flags. Pass [] to disable"
        ),
    )

    @model_validator(mode="after")
    def _validate_verb(self) -> CliCalledCriterion:
        """Verb rules, kept off _validate_bounds so neither grows unreadable."""
        validate_verbs(self.verb, self.verb_any_of, self.verb_spellings, "cli_called")
        return self

    @model_validator(mode="after")
    def _validate_bounds(self) -> CliCalledCriterion:
        # min_count 0 with no upper bound is satisfied by every possible log, so
        # the criterion can never fail -- the same vacuity class as a blank verb.
        if self.min_count == 0 and self.max_count is None:
            msg = (
                "cli_called with min_count: 0 and no max_count can never fail. Set max_count: 0 for a "
                "negative guard, or raise min_count for a positive assertion."
            )
            raise ValueError(msg)
        _check_count_bounds(self.min_count, self.max_count)
        # Matching slices an empty expectation and compares it to itself, so this reads
        # as "took no arguments" while asserting nothing.
        validate_positional(self.positional, "cli_called")
        # HAZARD: falsiness, not `is None`. A `verb: ""` slipped past an `is None`
        # check here and then matched every record, scoring 1.0. `tool` counts as a
        # facet here, though not for a response rule: a criterion may legitimately
        # count every invocation of one shadowed executable.
        if not self.verb and not self.verb_any_of and not self.positional and not self.flags and not self.tool:
            msg = "cli_called requires at least one of verb / verb_any_of / positional / flags / tool to match on"
            raise ValueError(msg)
        validate_flag_ownership(self.flags, self.ignore_flags, "cli_called")
        return self


class ReferenceComparisonCriterion(BaseSuccessCriterion):
    """Compare agent code against one file of the reference solution.

    Requires the top-level `reference` block on TaskDefinition. `reference_file`
    names the file to compare against *inside* `reference.directory` — the same
    place judges address as `$REFERENCE_DIR/<path>`.

    Example YAML:
        success_criteria:
          - type: "reference_comparison"
            description: "Code structure matches reference"
            agent_file: "solution.py"
            reference_file: "solution.py"
            comparison_method: "ast"
            pass_threshold: 0.8
            weight: 1.0
    """

    removed_keys = MappingProxyType(
        {"similarity_threshold": "similarity_threshold is not a field; use pass_threshold."}
    )

    requires_agent: ClassVar[bool] = True
    supports_post_failure_evaluation: ClassVar[bool] = True

    type: Literal["reference_comparison"] = "reference_comparison"

    # Required fields
    agent_file: str = Field(
        description="Path to agent's generated file (relative to sandbox root); may be a glob matching exactly one file"
    )

    reference_file: str = Field(
        description=(
            "Path to the reference file to compare against, relative to the task's "
            "reference.directory (i.e. $REFERENCE_DIR/<this path>). Must stay inside "
            "that directory."
        )
    )

    @field_validator("reference_file")
    @classmethod
    def _confined_reference_file(cls, v: str) -> str:
        """Enforce the "must stay inside that directory" contract at LOAD time.

        Mirrors ``ReferenceSource._non_empty_directory`` on the sibling field.
        Left to check time, an empty/absolute/``..`` value surfaced as a config
        error dressed up as an agent failure — the checker raises
        ``CheckerMisuseError`` for that now, but a schema error at load is
        earlier still and costs no tokens.
        """
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("reference_comparison.reference_file must be a non-empty path.")
        candidate = PurePosixPath(cleaned.replace("\\", "/"))
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError(
                "reference_comparison.reference_file must be RELATIVE to the task's reference.directory "
                + f"and must not escape it (no leading '/', no '..' component); got {v!r}."
            )
        return cleaned

    comparison_method: Literal["ast", "token"] = Field(
        default="ast",
        description="Method for comparing code: 'ast' (structure) or 'token' (text)",
    )

    pass_threshold: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description="Minimum similarity to pass (default 0.8).",
    )


class CommandsEfficiencyCriterion(BaseSuccessCriterion):
    """Score agent tool-call efficiency relative to an expected budget.

    Score = expected / max(actual, expected). Yields 1.0 at or under budget.
    """

    requires_agent: ClassVar[bool] = True
    type: Literal["commands_efficiency"] = "commands_efficiency"
    expected_commands: int = Field(ge=1, description="Expected number of tool commands to complete the task")


_CANONICAL_BY_LOWER = {name.lower(): name for name in CANONICAL_TOOL_NAMES}


type CommandMatchOn = Literal["command_text", "simple_commands"]
"""What a `command_executed` pattern matches in a shell call: its text, or each simple command it runs."""


ARMED_FALSE_REFUSAL = (
    "command_executed is armed (stop_early) and can live-pass, so require_success: false is refused: a command "
    + "that crashed would count, the live pass would fire the armed gate, and the run would report SUCCESS. "
    + "Leave require_success unset (it is then true), or drop the stop_early block."
)


class CommandExecutedCriterion(LiveSuccessCriterion):
    """Check whether the agent executed specific commands/tools.

    Example YAML (positive — must run at least once):
        success_criteria:
          - type: "command_executed"
            description: "Agent used curl to fetch weather"
            tool_name: "Bash"
            command_pattern: "curl.*wttr\\.in"
            min_count: 1
            require_success: true

    Example YAML (negative — must NOT run; uses ``min_count: 0`` + ``max_count: 0``):
        success_criteria:
          - type: "command_executed"
            description: "Agent did NOT call the retired endpoint"
            tool_name: "Bash"
            command_pattern: "uip\\s+or\\s+users\\s+list"
            min_count: 0
            max_count: 0

    Example YAML (bounded range — between 3 and 5 calls):
        success_criteria:
          - type: "command_executed"
            description: "Agent retried the right number of times"
            tool_name: "Bash"
            command_pattern: "curl.*api\\.example\\.com"
            min_count: 3
            max_count: 5
    """

    requires_agent: ClassVar[bool] = True

    type: Literal["command_executed"] = "command_executed"
    tool_name: str | Annotated[list[str], Field(min_length=1)] | None = Field(
        default=None,
        description=(
            "One tool name (e.g. 'Bash') or a list of tool names (e.g. ['Bash', 'WebFetch']); a call counts only "
            "when its tool is named. None = any tool. With None, a pattern searches only shell calls (a Bash call, "
            "or any call with a `command` parameter): a Write, Edit or TodoWrite body is not searched, so a "
            "command_pattern does not match a command it names (a `max_count: 0` guard with a command_pattern does "
            "not catch it) and an exclude_pattern does not drop it. Name a tool to search its JSON parameters; a "
            "named shell tool is searched on its command."
        ),
    )
    command_pattern: str | None = Field(
        default=None,
        description=(
            "Regex searched in the command of a shell call (a Bash call, or any call with a `command` "
            "parameter), or in the JSON parameters of another tool that tool_name names. None = any command. For a "
            "shell command string the pattern is matched against the raw command text OR its "
            "shell-normalized form — `shlex`-resolved quoting with a "
            "`bash`/`zsh -lc` wrapper stripped — whichever hits, so you need not "
            "hand-encode shell quoting/escaping (`'single'`, `\"double\"`, bare). An argv-list "
            "command is searched as its JSON. A call with no text to search (a shell call with an "
            "empty or missing `command`, or another tool that tool_name does not name) never matches. With "
            "`match_on: simple_commands` it is matched against each simple command instead (see match_on)."
        ),
    )
    min_count: int = Field(
        default=1,
        ge=0,
        description=(
            "Minimum matching commands required. ``0`` allows the criterion to "
            "pass when no commands match (combine with ``max_count: 0`` to "
            "express ``must NOT match``)."
        ),
    )
    max_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Optional maximum matching commands allowed (inclusive). ``None`` "
            "means no upper bound — the current default. When set, the criterion "
            "passes iff ``min_count <= match_count <= max_count``."
        ),
    )
    require_success: bool = Field(
        default=False,
        description=(
            "If True, only count successful commands. Success is the status of the whole tool call, not of the "
            "command that matched: a shell call that pipes the command into tail, or that ends with `; true`, "
            "succeeds when the command fails. To grade that a command succeeded, also grade its effect (a file it "
            "writes, an output it prints); to grade that a stubbed CLI really ran, and with which arguments, use "
            "sandbox.record_cli with a cli_called criterion. Unset, it is True on a criterion that a stop_early "
            "block arms and that can live-pass (a positive min_count and no max_count), and False otherwise. "
            "False on such a criterion is refused."
        ),
    )
    exclude_pattern: str | None = Field(
        default=None,
        description=(
            "Regex that must NOT match. Commands matching both command_pattern and exclude_pattern are skipped. "
            "It searches the same text as command_pattern, with or without a command_pattern: the raw shell "
            "command OR its shell-normalized form, so it also excludes quote-obfuscated variants of the same call. "
            "A call with no text to search is never excluded. With `match_on: simple_commands` it is matched per "
            "simple command: it skips that simple command, not the whole call."
        ),
    )
    match_on: CommandMatchOn = Field(
        default="command_text",
        description=(
            "What a pattern matches in a shell call. `command_text` (default): the command text and its "
            "shell-normalized form, once per call. `simple_commands`: each simple command the shell runs, "
            "as its argv with quotes resolved, joined by single spaces -- heredoc bodies and comments are "
            "not commands, an echo string is part of the `echo` command (so an anchored pattern does "
            "not match it), `$(...)`, `bash -c` strings and heredocs fed to a shell are, "
            "and leading shell keywords (`if`, `then`, `do`, `!`, `coproc`, ...), the `function NAME` header, "
            "`coproc NAME` before a compound command (`{`, `while`, `if`, `for`, `[[`, ...) and "
            "timeout/sudo/nohup/nice/exec/command/builtin/xargs/stdbuf/time wrappers are stripped "
            "(assignments and `env` stay). Redirections (`>`, `>|`, `<&`, `2>&1`, ...) and their targets are "
            "not commands. Stdin piped into a shell (`cat <<EOF | bash`) is not parsed. "
            "Each matching simple command counts towards min_count/max_count. A "
            "PowerShell/cmd call or text that cannot be split is matched as `command_text`, which the "
            "details say. Other tools' JSON params are matched as with `command_text`."
        ),
    )

    @field_validator("tool_name")
    @classmethod
    def _refuse_a_misspelled_canonical_tool_name(cls, value: str | list[str] | None) -> str | list[str] | None:
        """Refuse a case variant of a canonical tool name: the checker compares names exactly."""
        for name in [value] if isinstance(value, str) else (value or []):
            if (canonical := _CANONICAL_BY_LOWER.get(name.lower())) is not None and canonical != name:
                raise ValueError(
                    f"command_executed.tool_name {name!r} is not a tool name a harness records; "
                    + f"did you mean {TOOL_NAME_ALIASES.get(canonical, canonical)!r}?"
                )
        return value

    @model_validator(mode="after")
    def _validate_count_bounds(self) -> CommandExecutedCriterion:
        """Reject impossible ranges where ``max_count < min_count``."""
        _check_count_bounds(self.min_count, self.max_count)
        return self

    @model_validator(mode="after")
    def _validate_patterns_compile(self) -> CommandExecutedCriterion:
        """Refuse a ``command_pattern`` or ``exclude_pattern`` that does not compile."""
        for field in ("command_pattern", "exclude_pattern"):
            pattern = getattr(self, field)
            if pattern is not None:
                require_regex(pattern, 0, f"command_executed.{field}")
        return self

    @model_validator(mode="after")
    def _armed_pass_counts_only_successes(self) -> CommandExecutedCriterion:
        """Default ``require_success`` to true on an armed, pass-capable criterion; refuse an explicit false.

        The assigned value counts as set, so every dump of the plan holds it.
        """
        if self.is_stop_armed and "pass" in self.live_decidable_polarities() and not self.require_success:
            if "require_success" in self.model_fields_set:
                raise ValueError(ARMED_FALSE_REFUSAL)
            self.require_success = True
        return self

    def live_decidable_polarities(self) -> frozenset[LivePolarity]:
        """``pass`` only with a positive floor and no ceiling; ``fail`` only with a ceiling.

        With an upper bound a pass is not final until the end of the run, so it never fires
        live; ``min_count: 0, max_count: None`` decides nothing. A trigger whose polarity is
        absent is inert by design, so one dataset-fanned line serves every row role
        (`grading.live.CommandExecutedVerdict`).
        """
        decidable: set[LivePolarity] = set()
        if self.max_count is None:
            if self.min_count > 0:
                decidable.add("pass")
        else:
            decidable.add("fail")
        return frozenset(decidable)


class UiPathEvalCriterion(BaseSuccessCriterion):
    """Check evaluation results against UiPath agent performance.

    Threshold semantics: all thresholds are *minimum acceptable values* — a metric
    passes if ``metric_value >= threshold``. For metrics where lower is better
    (e.g. latency), negate or invert the metric on the evaluation side rather than
    here (e.g. use ``throughput = 1 / avg_time`` and threshold on that instead).
    """

    type: Literal["uipath_eval"] = "uipath_eval"
    extra: ClassVar[str | None] = "uipath"
    agent_name: str = Field(description="Name of the UiPath agent to evaluate")
    eval_set: str = Field(
        description="Evaluation set: a file path relative to the task's reference, or a name passed as written"
    )
    thresholds: dict[str, FiniteFloat] = Field(
        description=(
            "Minimum acceptable value per metric (e.g., {'accuracy': 0.8, 'f1': 0.75}). "
            "A metric passes if its value >= the threshold."
        )
    )
    timeout: int = Field(
        default=300,
        ge=1,
        description="Maximum seconds for the uip evaluation command (default 300). sandbox.limits.timeout does "
        + "not bound it.",
    )

    def eval_set_file(self, reference_dir: Path | None) -> Path | None:
        """The eval set as a file inside ``reference_dir``, resolved; ``None`` for a remote set, a
        name that is not a file there, or a path that escapes the reference."""
        if reference_dir is None:
            return None
        root = reference_dir.resolve()
        candidate = (root / self.eval_set).resolve()
        return candidate if candidate.is_relative_to(root) and candidate.is_file() else None

    def staged_material_field(self, reference_dir: Path | None) -> str | None:
        """``eval_set`` when it is a reference file, which the command names through ``$REFERENCE_DIR``."""
        return "eval_set" if self.eval_set_file(reference_dir) is not None else None


class SkillTriggeredCriterion(LiveSuccessCriterion):
    """Binary classifier: did the agent engage the target skill during the run?

    Agent-agnostic. Observed label is ``"yes"`` when the trajectory's tool calls show the
    skill engaged under ``skill_name`` — Claude via an explicit ``Skill`` tool
    call, or any agent without that tool (e.g. Codex) by reading the skill's
    files off disk (a command parameter contains ``skills/<skill_name>/``).
    Otherwise ``"no"``. Expected label is ``"yes"`` iff ``expected_skill == skill_name``.

    Stack one criterion per skill against a single dataset labeled with
    ``expected_skill`` (the row's true skill, ``""`` for negatives) to get
    per-skill confusion matrices from the same agent traces.

    Its result's ``detail`` is a ``ClassificationDetail``, so the suite-level
    aggregator produces accuracy / recall / F1 / confusion.

    Example YAML:

        success_criteria:
          - type: "skill_triggered"
            description: "uipath-maestro-flow activation"
            skill_name: uipath-maestro-flow
            expected_skill: "${row.expected_skill}"
            suite_thresholds: {recall.yes: 0.70}
    """

    requires_agent: ClassVar[bool] = True

    type: Literal["skill_triggered"] = "skill_triggered"
    expected_skill: str = Field(
        description="The row's expected skill (after substitution); empty string '' for negatives.",
    )
    skill_name: str = Field(
        description="Only count Skill invocations whose 'skill' parameter matches this name.",
    )

    def live_decidable_polarities(self) -> frozenset[LivePolarity]:
        """A positive row can only live-``pass``; a distractor or negative row can only live-``fail``.

        The absence of an engagement is never knowable mid-run, so each instance decides one
        polarity and the other trigger is inert, which lets one dataset-fanned line serve every
        row role (`grading.live.SkillTriggeredVerdict`).
        """
        expected_yes = self.expected_skill == self.skill_name
        return frozenset({"pass"}) if expected_yes else frozenset({"fail"})
