"""The fourteen built-in criteria: the union, the shared gate fields, and each type's own validators."""

from __future__ import annotations

import ast
import re
import typing
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.cli_match import FlagMatch
from coder_eval.schema.inputs.criteria import (
    JUDGE_SECURITY_IGNORE_FLOOR,
    AgentJudgeCriterion,
    BuiltinCriterion,
    ClassificationMatchCriterion,
    CliCalledCriterion,
    CommandExecutedCriterion,
    FileCheckCriterion,
    FileContainsCriterion,
    FileExistsCriterion,
    FileMatchesRegexCriterion,
    JMESPathAssertion,
    JsonCheckCriterion,
    LLMJudgeCriterion,
    ReferenceComparisonCriterion,
    RegexPattern,
    RunCommandCriterion,
    SkillTriggeredCriterion,
    StopEarlyPolicy,
    SuccessCriterion,
)
from coder_eval.schema.inputs.criteria.base import (
    BaseSuccessCriterion,
    LiveSuccessCriterion,
    default_judge_agent_config,
)
from coder_eval.schema.inputs.criteria.files import JsonOperator
from coder_eval.schema.inputs.criteria.trajectory import ARMED_FALSE_REFUSAL
from coder_eval.schema.inputs.judge_defaults import DEFAULT_JUDGE_MODEL
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval_claude.config import ClaudeCodeAgentConfig
from tests import factories
from tools.workspace import EXTENSION_TREES


ADAPTER: TypeAdapter[Any] = TypeAdapter(SuccessCriterion)


def _skill(**fields: Any) -> SkillTriggeredCriterion:
    return SkillTriggeredCriterion(description="d", expected_skill="s", skill_name="s", **fields)


EXPECTED_TYPES = {
    "agent_judge",
    "classification_match",
    "cli_called",
    "command_executed",
    "commands_efficiency",
    "file_check",
    "file_contains",
    "file_exists",
    "file_matches_regex",
    "json_check",
    "llm_judge",
    "reference_comparison",
    "run_command",
    "skill_triggered",
}


def _members() -> tuple[type, ...]:
    return typing.get_args(typing.get_args(BuiltinCriterion)[0])


def test_the_union_names_fourteen_distinct_types() -> None:
    tags = {typing.get_args(member.model_fields["type"].annotation)[0] for member in _members()}
    assert tags == EXPECTED_TYPES
    assert len(_members()) == 14


def test_every_member_pins_its_tag_as_a_single_literal() -> None:
    for member in _members():
        tags = typing.get_args(member.model_fields["type"].annotation)
        assert len(tags) == 1, member.__name__
        assert isinstance(tags[0], str), member.__name__


def test_an_unknown_type_is_rejected_by_the_discriminator() -> None:
    with pytest.raises(ValidationError, match="unknown criterion type 'no_such_check'"):
        ADAPTER.validate_python({"type": "no_such_check", "description": "d"})


def test_a_missing_type_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"union_tag_not_found|Unable to extract tag"):
        ADAPTER.validate_python({"description": "d", "path": "x"})


def test_a_type_that_is_not_a_string_is_rejected() -> None:
    with pytest.raises(ValidationError, match="union_tag_invalid"):
        ADAPTER.validate_python({"type": ["file_exists"], "description": "d", "path": "x"})


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "file_exists", "description": "d", "path": "a.py"},
        {"type": "file_contains", "description": "d", "path": "a.py", "includes": ["x"]},
        {"type": "run_command", "description": "d", "command": "true"},
    ],
    ids=["file_exists", "file_contains", "run_command"],
)
def test_the_discriminator_builds_the_named_type(payload: dict[str, Any]) -> None:
    assert ADAPTER.validate_python(payload).type == payload["type"]


def test_a_tag_survives_an_unset_only_round_trip() -> None:
    criterion = FileExistsCriterion(path="a.py", description="d")
    assert ADAPTER.validate_python(criterion.model_dump(exclude_unset=True)) == criterion


def test_a_typo_in_a_criterion_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="patten"):
        ADAPTER.validate_python({"type": "file_matches_regex", "description": "d", "path": "a", "patten": "x"})


def test_the_gate_defaults() -> None:
    criterion = FileExistsCriterion(path="a.py", description="d")
    assert criterion.weight == 1.0
    assert criterion.pass_threshold == 0.9
    assert criterion.suite_thresholds is None
    assert criterion.is_gating is True
    assert criterion.is_stop_armed is False


def test_weight_zero_is_informational() -> None:
    assert FileExistsCriterion(path="a.py", description="d", weight=0).is_gating is False


def _description(model: type[BaseSuccessCriterion], field: str) -> str:
    return " ".join((model.model_fields[field].description or "").split())


def test_pass_threshold_zero_keeps_a_criterion_gating() -> None:
    assert FileExistsCriterion(path="a.py", description="d", pass_threshold=0).is_gating is True
    description = _description(BaseSuccessCriterion, "pass_threshold")
    assert "pass_threshold: 0 does not make a criterion report-only" in description
    assert "set weight: 0" in description


@pytest.mark.parametrize("phrase", ["the whole tool call", "; true", "cli_called"])
def test_require_success_says_it_reads_the_whole_tool_call(phrase: str) -> None:
    assert phrase in _description(CommandExecutedCriterion, "require_success")


def test_weight_zero_cannot_arm_early_stop() -> None:
    with pytest.raises(ValidationError, match="informational"):
        _skill(weight=0, stop_early=StopEarlyPolicy())


def test_weight_zero_cannot_set_suite_thresholds() -> None:
    with pytest.raises(ValidationError, match="informational"):
        FileExistsCriterion(path="a.py", description="d", weight=0, suite_thresholds={"accuracy": 0.5})


@pytest.mark.parametrize(("field", "value"), [("weight", -1.0), ("pass_threshold", -0.1), ("pass_threshold", 1.1)])
def test_a_gate_field_outside_its_bound_is_rejected(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        FileExistsCriterion(path="a.py", description="d", **{field: value})


def test_only_live_criteria_carry_a_stop_early_block() -> None:
    live = {member.__name__ for member in _members() if issubclass(member, LiveSuccessCriterion)}
    assert live == {"CommandExecutedCriterion", "SkillTriggeredCriterion"}
    assert "stop_early" not in FileExistsCriterion.model_fields


def test_arming_is_the_presence_of_the_block() -> None:
    criterion = _skill(stop_early=StopEarlyPolicy())
    assert criterion.is_stop_armed is True


def test_an_unarmed_live_criterion_is_not_armed() -> None:
    assert _skill().is_stop_armed is False


@pytest.mark.parametrize(
    "criterion",
    [
        _skill(),
        CommandExecutedCriterion(description="d"),
    ],
    ids=["skill_triggered", "command_executed"],
)
def test_a_live_criterion_declares_its_decidable_polarities(criterion: LiveSuccessCriterion) -> None:
    assert criterion.live_decidable_polarities() <= frozenset({"pass", "fail"})


_PASS_STOP = StopEarlyPolicy.model_validate({"on_pass": "stop"})


@pytest.mark.parametrize(
    ("criterion", "expected"),
    [
        (_skill(stop_early=_PASS_STOP), True),
        (_skill(stop_early=StopEarlyPolicy()), False),
        (_skill(stop_early=StopEarlyPolicy.model_validate({"on_pass": "continue"})), False),
        (_skill(), False),
        (
            SkillTriggeredCriterion(
                description="d",
                expected_skill="other",
                skill_name="s",
                stop_early=_PASS_STOP,
            ),
            False,
        ),
    ],
    ids=["on-pass-stop", "fail-stop-only", "on-pass-continue", "unarmed", "cannot-decide-a-pass"],
)
def test_can_pass_stop_needs_on_pass_stop_and_a_decidable_pass(criterion: LiveSuccessCriterion, expected: bool) -> None:
    assert criterion.can_pass_stop is expected


def test_decide_within_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        StopEarlyPolicy(decide_within=0)


def test_the_llm_judge_leaves_the_model_unset() -> None:
    """``None`` means "use the run's judge default"; the fallback is applied at dispatch, so the
    authored value and the resolved one stay distinguishable."""
    criterion = LLMJudgeCriterion(description="d", prompt="p")
    assert criterion.model is None
    assert criterion.type == "llm_judge"
    assert DEFAULT_JUDGE_MODEL == "anthropic.claude-sonnet-4-6"


def test_the_llm_judge_needs_a_prompt() -> None:
    with pytest.raises(ValidationError):
        LLMJudgeCriterion(description="d")


@pytest.mark.parametrize(("field", "value"), [("max_tokens", 0), ("max_file_chars", 0)])
def test_an_llm_judge_bound_is_enforced(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        LLMJudgeCriterion(description="d", prompt="p", **{field: value})


def test_the_removed_verdict_channel_names_its_migration() -> None:
    with pytest.raises(ValidationError, match="verdict_channel"):
        ADAPTER.validate_python({"type": "llm_judge", "description": "d", "prompt": "p", "verdict_channel": "tool"})


def test_the_default_judge_config_is_claude_code_with_the_security_floor() -> None:
    config = default_judge_agent_config()
    assert isinstance(config, ClaudeCodeAgentConfig)
    assert set(JUDGE_SECURITY_IGNORE_FLOOR) <= set(config.ignore_patterns)
    assert config.allowed_tools == ["Bash", "Read", "Glob", "Grep"]


def test_the_agent_judge_defaults_to_that_config() -> None:
    assert AgentJudgeCriterion(description="d", prompt="p").agent == default_judge_agent_config()


@pytest.mark.parametrize(
    "agent",
    [{"model": "x"}, {"type": None, "model": "x"}],
    ids=["no-type", "an-explicit-none"],
)
def test_a_judge_agent_block_without_a_kind_is_refused(agent: dict[str, Any]) -> None:
    """A kindless block would silently drop the read-only toolkit the default factory carries."""
    with pytest.raises(ValidationError, match="must name its `type`"):
        AgentJudgeCriterion(description="d", prompt="p", agent=agent)


def test_a_judge_agent_instance_without_a_kind_is_refused() -> None:
    with pytest.raises(ValidationError, match="must name its `type`"):
        AgentJudgeCriterion(description="d", prompt="p", agent=BaseAgentConfig(model="x"))


def test_a_judge_agent_block_that_names_its_kind_is_kept() -> None:
    criterion = AgentJudgeCriterion(description="d", prompt="p", agent={"type": "claude-code", "model": "x"})
    assert isinstance(criterion.agent, ClaudeCodeAgentConfig)
    assert criterion.agent.model == "x"


def test_a_criterion_carries_into_a_task_shaped_list() -> None:
    criteria = TypeAdapter(list[SuccessCriterion]).validate_python(
        [
            {"type": "file_exists", "description": "a", "path": "a.py"},
            {"type": "llm_judge", "description": "b", "prompt": "p"},
        ]
    )
    assert [criterion.type for criterion in criteria] == ["file_exists", "llm_judge"]


def test_cli_called_ignores_the_output_flag_by_default() -> None:
    assert CliCalledCriterion(description="d", verb="get").ignore_flags == ["output"]


def test_cli_called_rejects_a_flag_inside_a_verb() -> None:
    with pytest.raises(ValidationError, match="looks like a flag"):
        CliCalledCriterion(description="d", verb="projects get --output json")


def test_run_command_defaults_to_a_thirty_second_exit_zero_check() -> None:
    criterion = RunCommandCriterion(description="d", command="echo hi")
    assert (criterion.timeout, criterion.expected_exit_code) == (30, 0)
    assert (criterion.expected_stdout, criterion.stdout_match, criterion.score_from_stdout) == (None, "exact", False)
    assert (criterion.read_only, criterion.runs_after_failure()) == (False, False)


@pytest.mark.parametrize("timeout", [0, -5])
def test_a_run_command_timeout_below_one_is_refused(timeout: int) -> None:
    with pytest.raises(ValidationError, match="timeout"):
        RunCommandCriterion(description="d", command="true", timeout=timeout)


def test_a_run_command_timeout_has_no_upper_bound() -> None:
    assert RunCommandCriterion(description="d", command="true", timeout=900).timeout == 900


def test_a_run_command_declared_read_only_runs_after_a_failure() -> None:
    criterion = ADAPTER.validate_python(
        {"type": "run_command", "description": "d", "command": "true", "read_only": True}
    )
    assert (criterion.read_only, criterion.runs_after_failure()) == (True, True)


def test_a_typo_next_to_read_only_is_still_refused() -> None:
    with pytest.raises(ValidationError, match="read_onyl"):
        ADAPTER.validate_python(
            {"type": "run_command", "description": "d", "command": "true", "read_only": True, "read_onyl": True}
        )


def test_another_type_runs_after_a_failure_by_its_class() -> None:
    assert FileExistsCriterion(path="a.py", description="d").runs_after_failure() is True
    assert LLMJudgeCriterion(description="d", prompt="p").runs_after_failure() is False


def test_the_removed_cli_called_log_names_its_migration() -> None:
    """The recorder's lines come off the run's stream now, so the field has nowhere to point."""
    with pytest.raises(ValidationError, match=r"cli_called has no `log` field") as refused:
        CliCalledCriterion(description="d", verb="get", log="cli_mocks/calls.jsonl")  # type: ignore[call-arg]
    assert "sandbox.record_cli" in str(refused.value)
    assert "run_command" in str(refused.value)


def test_file_check_defaults_to_a_pure_existence_check() -> None:
    criterion = FileCheckCriterion(description="d", path="f.py")
    assert (criterion.includes, criterion.excludes, criterion.patterns) == ([], [], [])


def test_a_regex_pattern_must_match_by_default() -> None:
    pattern = RegexPattern(pattern=r"\w+")
    assert (pattern.must_match, pattern.flags) == (True, 0)


def test_json_check_defaults_to_a_pure_validity_check() -> None:
    criterion = JsonCheckCriterion(description="d", path="data.json")
    assert (criterion.json_schema, criterion.assertions) == (None, [])


def test_command_not_executed_is_not_a_type_of_its_own() -> None:
    assert "command_not_executed" not in EXPECTED_TYPES


def test_classification_match_needs_its_labels() -> None:
    with pytest.raises(ValidationError, match="expected_label"):
        ClassificationMatchCriterion(description="d", path="a.json", allowed_labels=["a", "b"])


@pytest.mark.parametrize("sentinel", ["(none)", "(other)"])
@pytest.mark.parametrize("where", ["expected_label", "allowed_labels"])
def test_a_classification_label_may_not_be_a_sentinel(sentinel: str, where: str) -> None:
    """The checker writes these for a missing or unknown answer."""
    labels: dict[str, Any] = {"expected_label": "a", "allowed_labels": ["a", "b"]}
    labels[where] = sentinel if where == "expected_label" else ["a", sentinel]
    with pytest.raises(ValidationError, match=re.escape(f"classification_match label {sentinel!r} is a sentinel")):
        ClassificationMatchCriterion(description="d", path="a.txt", **labels)


@pytest.mark.parametrize("spelling", ["(none) ", " (other)", "(NONE)"])
def test_a_sentinel_in_another_spelling_the_checker_canonicalises_is_refused(spelling: str) -> None:
    with pytest.raises(ValidationError, match="is a sentinel"):
        ClassificationMatchCriterion(description="d", path="a.txt", expected_label=spelling, allowed_labels=["a"])


def test_an_ordinary_classification_label_passes() -> None:
    criterion = ClassificationMatchCriterion(
        description="d", path="a.txt", expected_label="none", allowed_labels=["none"]
    )
    assert criterion.expected_label == "none"


class TestAClassificationLabelOutsideItsSetIsRefused:
    def test_a_case_sensitive_mismatch_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"expected_label 'POSITIVE' is not in allowed_labels"):
            ClassificationMatchCriterion(
                description="d",
                path="a.txt",
                expected_label="POSITIVE",
                allowed_labels=["positive"],
                case_sensitive=True,
            )

    def test_a_label_outside_the_set_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"\['positive', 'negative'\] \(case_sensitive=False\)"):
            ClassificationMatchCriterion(
                description="d", path="a.txt", expected_label="neutral", allowed_labels=["positive", "negative"]
            )

    def test_a_padded_label_in_another_case_canonicalises_into_the_set(self) -> None:
        criterion = ClassificationMatchCriterion(
            description="d", path="a.txt", expected_label="  POSITIVE ", allowed_labels=["positive"]
        )
        assert criterion.expected_label == "  POSITIVE "

    @pytest.mark.parametrize(
        ("expected_label", "allowed_labels"),
        [("${row.expected}", ["positive", "negative"]), ("b", ["${row.a}", "c"])],
        ids=["expected-label", "allowed-labels"],
    )
    def test_a_row_placeholder_is_checked_after_the_fill(self, expected_label: str, allowed_labels: list[str]) -> None:
        criterion = ClassificationMatchCriterion(
            description="d", path="a.txt", expected_label=expected_label, allowed_labels=allowed_labels
        )
        assert criterion.expected_label == expected_label


def test_a_run_command_criterion_keeps_its_command() -> None:
    assert RunCommandCriterion(description="d", command="pytest -q").command == "pytest -q"


def test_file_contains_requires_something_to_look_for() -> None:
    with pytest.raises(ValidationError, match=r"includes\s+Field required"):
        FileContainsCriterion(description="d", path="a.py")


def test_file_contains_with_empty_includes_and_no_excludes_is_refused() -> None:
    with pytest.raises(ValidationError, match="asserts nothing"):
        FileContainsCriterion(description="d", path="x.txt", includes=[])


def test_file_contains_with_an_explicitly_empty_excludes_is_also_refused() -> None:
    with pytest.raises(ValidationError, match="asserts nothing"):
        FileContainsCriterion(description="d", path="x.txt", includes=[], excludes=[])


def test_file_contains_accepts_excludes_only() -> None:
    criterion = FileContainsCriterion(description="d", path="x.txt", includes=[], excludes=["badword"])
    assert criterion.excludes == ["badword"]


class TestEveryRejectionBranchOfATrajectoryCriterion:
    """One case per `raise` these validators own. Each asserts a distinctive phrase, not the class:
    a loose `match=` passes when a DIFFERENT validator rejects the same payload."""

    def test_score_from_stdout_and_expected_stdout_are_exclusive(self) -> None:
        with pytest.raises(ValidationError, match="mutually exclusive"):
            RunCommandCriterion(description="c", command="ls", score_from_stdout=True, expected_stdout="x")

    def test_cli_called_with_min_count_zero_and_no_max_can_never_fail(self) -> None:
        with pytest.raises(ValidationError, match="can never fail"):
            CliCalledCriterion(description="c", verb="push", min_count=0)

    def test_cli_called_rejects_a_max_below_its_min(self) -> None:
        with pytest.raises(ValidationError, match=r"max_count \(1\) must be >= min_count \(3\)"):
            CliCalledCriterion(description="c", verb="push", min_count=3, max_count=1)

    def test_cli_called_needs_at_least_one_facet_to_match_on(self) -> None:
        with pytest.raises(ValidationError, match="requires at least one of verb"):
            CliCalledCriterion(description="c", max_count=2)

    def test_a_blank_verb_is_not_a_facet(self) -> None:
        """Falsiness, not ``is None``: a ``verb: ""`` once matched every record and scored 1.0."""
        with pytest.raises(ValidationError, match=r"verb|at least one of"):
            CliCalledCriterion(description="c", verb="", max_count=2)

    def test_a_reference_file_may_not_be_empty(self) -> None:
        with pytest.raises(ValidationError, match="must be a non-empty path"):
            ReferenceComparisonCriterion(description="c", reference_file="   ")

    @pytest.mark.parametrize("path", ["/etc/passwd", "../outside.py", "a/../../b.py"], ids=["absolute", "up", "nested"])
    def test_a_reference_file_may_not_escape_the_reference_directory(self, path: str) -> None:
        with pytest.raises(ValidationError, match="must not escape it"):
            ReferenceComparisonCriterion(description="c", reference_file=path)

    def test_a_backslash_reference_file_is_confined_the_same_way(self) -> None:
        """The value is normalised to POSIX before the check, so a Windows spelling cannot slip past."""
        with pytest.raises(ValidationError, match="must not escape it"):
            ReferenceComparisonCriterion(description="c", reference_file=r"..\outside.py")

    def test_command_executed_rejects_a_max_below_its_min(self) -> None:
        with pytest.raises(ValidationError, match=r"max_count \(0\) must be >= min_count \(2\)"):
            CommandExecutedCriterion(description="c", command_pattern="ls", min_count=2, max_count=0)

    @pytest.mark.parametrize(
        ("tool_name", "named"), [("bash", "bash"), ("BASH", "BASH"), (["WebFetch", "bash"], "bash")]
    )
    def test_command_executed_refuses_a_case_variant_of_a_canonical_tool_name(
        self, tool_name: str | list[str], named: str
    ) -> None:
        with pytest.raises(ValidationError, match=rf"tool_name '{named}' .*did you mean 'Bash'\?"):
            CommandExecutedCriterion(description="c", tool_name=tool_name)

    def test_command_executed_refuses_an_empty_tool_name_list(self) -> None:
        with pytest.raises(ValidationError, match="at least 1 item"):
            CommandExecutedCriterion(description="c", tool_name=[])

    def test_a_case_variant_of_an_alias_hints_its_target(self) -> None:
        """``Task`` is an alias of ``Agent``, the name the harnesses record."""
        with pytest.raises(ValidationError, match=r"tool_name 'task' .*did you mean 'Agent'\?"):
            CommandExecutedCriterion(description="c", tool_name="task")

    @pytest.mark.parametrize(
        "tool_name",
        [
            "Bash",
            "exec",
            "CronCreate",
            "mcp__a__b",
            "${row.t}",
            None,
            ["Bash", "WebFetch"],
            ["Bash"],
            ["Bash", "mcp__a__b", "${row.t}"],
        ],
    )
    def test_command_executed_accepts_any_other_tool_name(self, tool_name: str | list[str] | None) -> None:
        assert CommandExecutedCriterion(description="c", tool_name=tool_name).tool_name == tool_name

    @pytest.mark.parametrize("stop_early", [{"on_pass": "stop"}, {}], ids=["on_pass_stop", "on_pass_continue"])
    def test_an_armed_pass_capable_command_without_require_success_counts_only_successes(
        self, stop_early: dict[str, str]
    ) -> None:
        """Broader than ``on_pass: stop``: the armed gate weighs every armed criterion once any stops."""
        criterion = CommandExecutedCriterion(description="c", command_pattern="ls", stop_early=stop_early)  # type: ignore[arg-type]
        assert criterion.require_success is True
        assert "require_success" in criterion.model_fields_set

    def test_an_explicit_false_on_an_armed_pass_capable_command_is_refused(self) -> None:
        with pytest.raises(ValidationError) as refused:
            CommandExecutedCriterion(
                description="c",
                command_pattern="ls",
                require_success=False,
                stop_early={"on_pass": "stop"},  # type: ignore[arg-type]
            )
        (error,) = refused.value.errors()
        assert error["msg"] == "Value error, " + ARMED_FALSE_REFUSAL

    def test_unset_on_an_unarmed_command_stays_false(self) -> None:
        criterion = CommandExecutedCriterion(description="c", command_pattern="ls")
        assert criterion.require_success is False
        assert "require_success" not in criterion.model_fields_set

    def test_unset_on_an_armed_command_with_a_max_count_stays_false(self) -> None:
        criterion = CommandExecutedCriterion(
            description="c",
            command_pattern="ls",
            max_count=2,
            pass_threshold=1,
            stop_early={"on_pass": "stop"},  # type: ignore[arg-type]
        )
        assert criterion.require_success is False
        assert "require_success" not in criterion.model_fields_set

    def test_the_default_survives_every_round_trip(self) -> None:
        armed = {
            "type": "command_executed",
            "description": "c",
            "command_pattern": "ls",
            "stop_early": {"on_pass": "stop"},
        }
        criterion = CommandExecutedCriterion.model_validate(armed)
        dumped = criterion.model_dump(exclude_unset=True)
        assert dumped["require_success"] is True
        assert CommandExecutedCriterion.model_validate(dumped).require_success is True
        assert CommandExecutedCriterion.model_validate_json(criterion.model_dump_json()).require_success is True
        task = factories.task(success_criteria=[armed])
        (inner,) = TaskDefinition.model_validate(task.model_dump(exclude_unset=True)).success_criteria
        assert isinstance(inner, CommandExecutedCriterion)
        assert inner.require_success is True
        (copied,) = TaskDefinition.model_validate_json(task.model_dump_json()).success_criteria
        assert isinstance(copied, CommandExecutedCriterion)
        assert copied.require_success is True

    def test_an_armed_pass_capable_command_with_require_success_accepts(self) -> None:
        criterion = CommandExecutedCriterion(
            description="c",
            command_pattern="ls",
            require_success=True,
            stop_early={"on_pass": "stop"},  # type: ignore[arg-type]
        )
        assert criterion.is_stop_armed

    def test_an_armed_negative_command_needs_no_require_success(self) -> None:
        criterion = CommandExecutedCriterion(
            description="c",
            command_pattern="curl",
            min_count=0,
            max_count=0,
            stop_early={},  # type: ignore[arg-type]
        )
        assert criterion.is_stop_armed

    def test_an_unarmed_pass_capable_command_needs_no_require_success(self) -> None:
        assert not CommandExecutedCriterion(description="c", command_pattern="ls").is_stop_armed

    @pytest.mark.parametrize(
        "fields",
        [
            {"min_count": 0, "max_count": 0, "stop_early": {}},
            {"min_count": 1, "require_success": True, "stop_early": {"decide_within": 3}},
        ],
        ids=["live_fail", "decide_within"],
    )
    def test_an_armed_fail_stop_at_threshold_zero_is_refused(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match=r"counts a score of 0\.0 as passed at pass_threshold: 0"):
            CommandExecutedCriterion(description="c", command_pattern="ls", pass_threshold=0.0, **fields)

    @pytest.mark.parametrize(
        "fields",
        [
            {"min_count": 1, "require_success": True, "stop_early": {"on_pass": "stop"}, "pass_threshold": 0.0},
            {"min_count": 0, "max_count": 0, "stop_early": {}, "pass_threshold": 0.5},
        ],
        ids=["pass_only_at_zero", "fail_capable_above_zero"],
    )
    def test_an_armed_criterion_that_cannot_fail_stop_or_sits_above_zero_is_accepted(
        self, fields: dict[str, Any]
    ) -> None:
        assert CommandExecutedCriterion(description="c", command_pattern="ls", **fields).is_stop_armed

    def test_a_skill_triggered_distractor_fail_stop_at_threshold_zero_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"counts a score of 0\.0 as passed at pass_threshold: 0"):
            SkillTriggeredCriterion(
                description="d",
                skill_name="s",
                expected_skill="other",
                pass_threshold=0.0,
                stop_early={},  # type: ignore[arg-type]
            )

    def test_a_row_template_defers_the_threshold_check(self) -> None:
        """Before the fill the template reads as a distractor; the filled row is validated again."""
        criterion = SkillTriggeredCriterion(
            description="d",
            skill_name="s",
            expected_skill="${row.expected_skill}",
            pass_threshold=0.0,
            stop_early={},  # type: ignore[arg-type]
        )
        assert criterion.can_fail_stop
        with pytest.raises(ValidationError, match=r"counts a score of 0\.0 as passed at pass_threshold: 0"):
            SkillTriggeredCriterion.model_validate({**criterion.model_dump(), "expected_skill": "other"})

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({"min_count": 0, "max_count": 0}, False),
            ({"min_count": 0, "max_count": 0, "stop_early": {}}, True),
            ({"min_count": 1, "require_success": True, "stop_early": {"decide_within": 3}}, True),
            ({"min_count": 1, "require_success": True, "stop_early": {"on_pass": "stop"}}, False),
        ],
        ids=["unarmed", "fail_polarity", "pass_polarity_with_budget", "pass_polarity_without_budget"],
    )
    def test_can_fail_stop(self, fields: dict[str, Any], expected: bool) -> None:
        assert CommandExecutedCriterion(description="c", command_pattern="ls", **fields).can_fail_stop is expected


_WITH_FLAGS: list[typing.Callable[[int], object]] = [
    lambda flags: FileMatchesRegexCriterion(description="c", path="a.py", pattern="a", flags=flags),
    lambda flags: RegexPattern(pattern="a", flags=flags),
    lambda flags: FlagMatch(matches_regex="a", flags=flags),
]
"""Each model with a ``flags`` field, built with a pattern that compiles under ``flags=0``."""


class TestARegexThatDoesNotCompileIsRefused:
    @pytest.mark.parametrize(
        ("fields", "what"),
        [
            ({"command_pattern": "["}, "command_executed.command_pattern"),
            ({"command_pattern": "ls", "exclude_pattern": "("}, "command_executed.exclude_pattern"),
        ],
        ids=["command_pattern", "exclude_pattern"],
    )
    def test_command_executed_refuses_each_pattern(self, fields: dict[str, str], what: str) -> None:
        with pytest.raises(ValidationError, match=rf"{what} is not a valid regex with flags=0"):
            CommandExecutedCriterion(description="c", **fields)

    def test_file_matches_regex_refuses_its_pattern(self) -> None:
        with pytest.raises(ValidationError, match=r"file_matches_regex\.pattern is not a valid regex"):
            FileMatchesRegexCriterion(description="c", path="a.py", pattern="[")

    def test_a_file_check_pattern_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"RegexPattern\.pattern is not a valid regex"):
            FileCheckCriterion(description="c", path="a.py", patterns=[RegexPattern(pattern="[")])

    @pytest.mark.parametrize(
        "build",
        [
            lambda: FileMatchesRegexCriterion(description="c", path="a.py", pattern="a", flags=re.LOCALE),
            lambda: RegexPattern(pattern="a", flags=re.LOCALE),
        ],
        ids=["file_matches_regex", "regex_pattern"],
    )
    def test_flags_that_re_refuses_are_refused(self, build: typing.Callable[[], object]) -> None:
        """``re`` raises ``ValueError``, not ``re.error``, for ``LOCALE`` on a str pattern."""
        with pytest.raises(ValidationError, match=f"is not a valid regex with flags={int(re.LOCALE)}"):
            build()

    @pytest.mark.parametrize("build", _WITH_FLAGS, ids=["file_matches_regex", "regex_pattern", "flag_match"])
    def test_flags_too_large_for_re_are_refused(self, build: typing.Callable[[int], object]) -> None:
        """``re`` raises ``OverflowError``, which pydantic does not wrap, for flags past a C int."""
        with pytest.raises(ValidationError, match=f"is not a valid regex with flags={1 << 40}"):
            build(1 << 40)

    @pytest.mark.parametrize("build", _WITH_FLAGS, ids=["file_matches_regex", "regex_pattern", "flag_match"])
    def test_re_debug_in_flags_is_refused(self, build: typing.Callable[[int], object]) -> None:
        with pytest.raises(ValidationError, match=r"sets re\.DEBUG \(128\)"):
            build(re.DEBUG | re.DOTALL)

    @pytest.mark.parametrize(
        "pattern",
        [r"(?i)ls\s+-la", r"(?m)^git status$", r"(?x) uv \s+ run", r"(?s:a.b)", r"(?P<cmd>make)\b"],
    )
    def test_a_validated_command_pattern_compiles_under_dotall(self, pattern: str) -> None:
        """Validation uses ``flags=0``; the checker and the live verdict compile with ``re.DOTALL``."""
        criterion = CommandExecutedCriterion(description="c", command_pattern=pattern, exclude_pattern=pattern)
        assert criterion.command_pattern is not None
        assert re.compile(criterion.command_pattern, re.DOTALL).pattern == pattern

    def test_a_row_placeholder_compiles_as_a_literal(self) -> None:
        """A dataset task validates before substitution, so ``${row.x}`` must load."""
        assert CommandExecutedCriterion(description="c", command_pattern="${row.x}").command_pattern == "${row.x}"

    def test_a_jmespath_expression_that_does_not_parse_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"json_check\.assertions\[\]\.expression 'a\.\[' is not JMESPath"):
            JMESPathAssertion(expression="a.[", operator="exists")

    def test_a_row_placeholder_expression_loads_and_compiles_after_substitution(self) -> None:
        """A dataset task validates before ``${row.x}`` is filled in; the row re-validates after."""
        assert JMESPathAssertion(expression="${row.expr}", operator="exists").expression == "${row.expr}"
        with pytest.raises(ValidationError, match="is not JMESPath"):
            JMESPathAssertion(expression="a.[", operator="exists")

    def test_a_regex_assertion_that_does_not_compile_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"json_check\.assertions\[\]\.expected is not a valid regex"):
            JMESPathAssertion(expression="a", operator="regex", expected="(")

    def test_a_regex_assertion_needs_a_string(self) -> None:
        with pytest.raises(ValidationError, match="must be a string when operator is 'regex'"):
            JMESPathAssertion(expression="a", operator="regex", expected=3)

    def test_a_stdout_regex_that_does_not_compile_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"run_command\.expected_stdout is not a valid regex"):
            RunCommandCriterion(description="c", command="true", expected_stdout="(", stdout_match="regex")

    def test_a_stdout_that_is_not_a_regex_is_not_compiled(self) -> None:
        assert RunCommandCriterion(description="c", command="true", expected_stdout="(").expected_stdout == "("
        assert JMESPathAssertion(expression="a", operator="equals", expected="(").expected == "("

    def test_valid_patterns_and_flags_load(self) -> None:
        assert FileMatchesRegexCriterion(description="c", path="a.py", pattern="a.b", flags=16).flags == 16
        assert RegexPattern(pattern=r"def main\(", flags=2).flags == 2


class TestEveryRejectionBranchOfAFileCriterion:
    def test_an_operator_that_needs_expected_says_so(self) -> None:
        with pytest.raises(ValidationError, match="'expected' is required when operator is 'equals'"):
            JMESPathAssertion(expression="a.b", operator="equals")

    def test_an_explicit_null_expected_satisfies_that_operator(self) -> None:
        """``model_fields_set``, not falsiness: a JSON ``null`` is a value somebody chose."""
        assert JMESPathAssertion(expression="a.b", operator="equals", expected=None).expected is None

    def test_a_short_contains_literal_is_refused_as_brittle(self) -> None:
        with pytest.raises(ValidationError, match="Brittle 'contains' assertion"):
            JMESPathAssertion(expression="a.b", operator="contains", expected="scalat")

    def test_a_whitespace_only_contains_literal_is_refused_too(self) -> None:
        """Length is measured after ``strip()``: blanks match almost any non-empty string."""
        with pytest.raises(ValidationError, match="Brittle 'contains' assertion"):
            JMESPathAssertion(expression="a.b", operator="contains", expected="          ")

    def test_eight_stripped_characters_is_the_threshold(self) -> None:
        """A seven-character literal is brittle; a full word of eight is not."""
        with pytest.raises(ValidationError, match="Brittle 'contains' assertion"):
            JMESPathAssertion(expression="a.b", operator="contains", expected="approve")
        assert JMESPathAssertion(expression="a.b", operator="contains", expected="approval").expected == "approval"

    def test_an_empty_contains_literal_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="Brittle 'contains' assertion"):
            JMESPathAssertion(expression="a.b", operator="contains", expected="")

    def test_a_padded_short_literal_is_refused_after_stripping(self) -> None:
        with pytest.raises(ValidationError, match="Brittle 'contains' assertion"):
            JMESPathAssertion(expression="a.b", operator="contains", expected="   ok    ")

    def test_a_short_equals_literal_is_fine_because_equals_never_substring_matches(self) -> None:
        assert JMESPathAssertion(expression="a.b", operator="equals", expected="ok").expected == "ok"

    def test_a_non_string_contains_expectation_is_out_of_scope(self) -> None:
        """``contains`` against a list is element equality, not substring matching."""
        assert JMESPathAssertion(expression="codes", operator="contains", expected=42).expected == 42

    def test_an_exists_assertion_needs_no_expectation(self) -> None:
        assertion = JMESPathAssertion(expression="name", operator="exists")
        assert (assertion.operator, assertion.expected) == ("exists", None)

    @pytest.mark.parametrize("operator", ["equals", "gt", "regex"])
    def test_every_value_operator_demands_an_expectation(self, operator: str) -> None:
        with pytest.raises(ValidationError, match="'expected' is required"):
            JMESPathAssertion(expression="a.b", operator=operator)  # type: ignore[arg-type]

    def test_a_short_regex_is_the_author_saying_they_meant_it(self) -> None:
        assert JMESPathAssertion(expression="a.b", operator="regex", expected="^ok$").expected == "^ok$"

    def test_a_type_assertion_refuses_a_name_that_is_not_a_json_type(self) -> None:
        with pytest.raises(
            ValidationError, match=r"must be one of \['string', .*'null'\] when operator is 'type'; got 'integer'"
        ):
            JMESPathAssertion(expression="n", operator="type", expected="integer")

    def test_a_type_assertion_refuses_an_unhashable_expectation(self) -> None:
        with pytest.raises(ValidationError, match=r"when operator is 'type'; got \[1\]"):
            JMESPathAssertion(expression="n", operator="type", expected=[1])

    @pytest.mark.parametrize("name", ["string", "number", "boolean", "array", "object", "null", "${row.t}"])
    def test_a_type_assertion_accepts_each_json_type_and_a_row_placeholder(self, name: str) -> None:
        assert JMESPathAssertion(expression="n", operator="type", expected=name).expected == name

    @pytest.mark.parametrize(
        "expected",
        [True, None, [1], {}, float("nan"), float("inf")],
        ids=["bool", "null", "list", "dict", "nan", "inf"],
    )
    def test_an_ordering_assertion_refuses_a_value_that_never_orders(self, expected: object) -> None:
        with pytest.raises(ValidationError, match=rf"operator 'gt' cannot order against {re.escape(repr(expected))}"):
            JMESPathAssertion(expression="n", operator="gt", expected=expected)

    @pytest.mark.parametrize(
        ("operator", "expected"), [("gte", 1), ("lt", 0.5), ("gt", "2026-01-01"), ("lte", 0)], ids=str
    )
    def test_an_ordering_assertion_accepts_a_number_or_a_string(self, operator: JsonOperator, expected: object) -> None:
        assert JMESPathAssertion(expression="n", operator=operator, expected=expected).expected == expected


@pytest.mark.parametrize(
    "block",
    [
        {"turn_timeout": 5},
        {"verdict_channel": "tool"},
        {"judge_model": "x"},
        {"agent_config": {"type": "claude-code"}},
    ],
    ids=["turn-timeout-below-ten", "removed-verdict-channel", "old-judge-model-key", "old-agent-config-key"],
)
def test_an_agent_judge_refuses_the_old_shapes_and_a_timeout_under_ten(block: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AgentJudgeCriterion(description="d", prompt="p", **block)


_TASK = "$TASK_DIR"
_REFERENCE = "$REFERENCE_DIR"


def _hooked(script: str) -> dict[str, Any]:
    """A judge's ``agent:`` whose hook runs ``script`` before each tool call."""
    hook = {"matcher": "*", "hooks": [{"type": "command", "command": f'python3 "{script}" || exit 2'}]}
    return {"type": "claude-code", "claude_settings": {"hooks": {"PreToolUse": [hook]}}}


_RULED = {"type": "claude-code", "allowed_tools": ["Bash(python3 $REFERENCE_DIR/check.py)"]}
_UNUSED_PROMPT = {"type": "claude-code", "system_prompt": "see $REFERENCE_DIR"}


@pytest.mark.parametrize(
    ("payload", "token", "expected"),
    [
        ({"type": "run_command", "command": "cp $TASK_DIR/x ."}, _TASK, ("command",)),
        ({"type": "run_command", "command": 'cat "${TASK_DIR}/x"'}, _TASK, ("command",)),
        ({"type": "run_command", "command": "echo $TASK_DIRECTORY"}, _TASK, ()),
        ({"type": "run_command", "command": "diff $REFERENCE_DIR/a ."}, _TASK, ()),
        ({"type": "llm_judge", "prompt": "p", "files": ["$REFERENCE_DIR/a"]}, _REFERENCE, ("files",)),
        ({"type": "llm_judge", "prompt": "p", "files": ["a.py", "$TASK_DIR"]}, _TASK, ("files",)),
        ({"type": "llm_judge", "prompt": "p", "files": ["$TASK_DIRECTORY/a"]}, _TASK, ()),
        ({"type": "agent_judge", "prompt": "p", "files": ["$TASK_DIR/rubric.md"]}, _TASK, ("files",)),
        ({"type": "agent_judge", "prompt": "p"}, _TASK, ()),
        ({"type": "agent_judge", "prompt": "p", "agent": _hooked("$REFERENCE_DIR/g.py")}, _REFERENCE, ("agent",)),
        ({"type": "agent_judge", "prompt": "p", "agent": _hooked("${REFERENCE_DIR}/g.py")}, _REFERENCE, ("agent",)),
        ({"type": "agent_judge", "prompt": "p", "agent": _hooked("$REFERENCE_DIRS/g.py")}, _REFERENCE, ()),
        ({"type": "agent_judge", "prompt": "p", "agent": _RULED}, _REFERENCE, ("agent",)),
        ({"type": "agent_judge", "prompt": "see $REFERENCE_DIR"}, _REFERENCE, ()),
        ({"type": "agent_judge", "prompt": "p", "agent": _UNUSED_PROMPT}, _REFERENCE, ()),
        ({"type": "json_check", "path": "o.json", "json_schema": "$TASK_DIR/s.json"}, _TASK, ("json_schema",)),
        (
            {"type": "json_check", "path": "o.json", "json_schema": "$REFERENCE_DIR/s.json"},
            _REFERENCE,
            ("json_schema",),
        ),
        ({"type": "json_check", "path": "o.json", "json_schema": "s.json"}, _TASK, ()),
        ({"type": "json_check", "path": "o.json"}, _TASK, ()),
        ({"type": "file_exists", "path": "$TASK_DIR/a"}, _TASK, ()),
    ],
    ids=[
        "command-plain",
        "command-braced",
        "command-longer-name",
        "command-other-token",
        "llm-judge-reference",
        "llm-judge-bare-token",
        "llm-judge-longer-name",
        "agent-judge",
        "agent-judge-no-files",
        "agent-judge-hook",
        "agent-judge-hook-braced",
        "agent-judge-hook-longer-name",
        "agent-judge-tool-rule",
        "agent-judge-prompt-is-prose",
        "agent-judge-system-prompt-is-replaced",
        "json-schema-task-dir",
        "json-schema-reference",
        "json-schema-sandbox-path",
        "json-schema-unset",
        "file-exists-has-no-token-field",
    ],
)
def test_a_criterion_names_its_fields_that_use_a_token(
    payload: dict[str, Any], token: str, expected: tuple[str, ...]
) -> None:
    assert ADAPTER.validate_python({"description": "d", **payload}).token_fields(token) == expected


class TestAJudgeWhoseAgentNeedsTheReference:
    """The judge has ``$REFERENCE_DIR`` only with a staged reference, so a hook that needs it refuses the task."""

    @staticmethod
    def _task(**overrides: Any) -> TaskDefinition:
        judge = {"type": "agent_judge", "description": "j", "prompt": "p", "agent": _hooked("$REFERENCE_DIR/g.py")}
        reference = {"reference": {"directory": "reference"}} if overrides.pop("referenced", True) else {}
        return TaskDefinition.model_validate(
            {
                "task_id": "t",
                "description": "d",
                "agent": {"type": "none"},
                "success_criteria": [judge | overrides],
                **reference,
            }
        )

    def test_it_loads_with_a_staged_reference_and_again_from_its_own_dump(self) -> None:
        task = self._task()
        assert TaskDefinition.model_validate_json(task.model_dump_json()) == task

    def test_a_task_with_no_reference_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"agent_judge \(agent: uses \$REFERENCE_DIR\)"):
            self._task(referenced=False)

    def test_a_judge_that_declines_the_reference_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"`agent` uses \$REFERENCE_DIR.*include_reference: true"):
            self._task(include_reference=False)


class TestABracedTokenInAPathFieldIsRefused:
    def test_a_json_schema_with_the_brace_form_names_the_bare_form(self) -> None:
        with pytest.raises(
            ValidationError, match=r"spells \$\{REFERENCE_DIR\}; a path field takes the bare form \$REFERENCE_DIR/"
        ):
            JsonCheckCriterion(description="c", path="a.json", json_schema="${REFERENCE_DIR}/s.json")

    @pytest.mark.parametrize("judge", [LLMJudgeCriterion, AgentJudgeCriterion])
    def test_a_judge_files_entry_with_the_brace_form_is_refused(self, judge: type[Any]) -> None:
        with pytest.raises(ValidationError, match=r"spells \$\{REFERENCE_DIR\}"):
            judge(description="c", prompt="p", files=["${REFERENCE_DIR}/x"])

    def test_the_bare_form_loads(self) -> None:
        assert JsonCheckCriterion(description="c", path="a.json", json_schema="$REFERENCE_DIR/s.json").json_schema
        assert LLMJudgeCriterion(description="c", prompt="p", files=["$REFERENCE_DIR/x"]).files == ["$REFERENCE_DIR/x"]


class TestAnEmptyStringInFileContains:
    @pytest.mark.parametrize("field", ["includes", "excludes"])
    def test_it_is_refused_naming_the_field(self, field: str) -> None:
        fields: dict[str, Any] = {"includes": ["x"], field: [""]} if field == "excludes" else {"includes": ["x", ""]}
        with pytest.raises(ValidationError, match=rf"file_contains\.{field} holds an empty string"):
            FileContainsCriterion(description="c", path="a.txt", **fields)

    def test_a_non_empty_list_loads(self) -> None:
        assert FileContainsCriterion(description="c", path="a.txt", includes=["x"], excludes=["y"]).excludes == ["y"]


class TestAnEmptyStringInFileCheck:
    @pytest.mark.parametrize("field", ["includes", "excludes"])
    def test_it_is_refused_naming_the_field(self, field: str) -> None:
        with pytest.raises(ValidationError, match=rf"file_check\.{field} holds an empty string"):
            FileCheckCriterion.model_validate({"description": "c", "path": "a.txt", field: ["x", ""]})

    def test_a_check_with_no_strings_still_loads(self) -> None:
        assert FileCheckCriterion(description="c", path="a.txt").includes == []


def test_only_the_base_reads_the_post_failure_class_flag() -> None:
    """A caller asks `runs_after_failure()`; a read of the ClassVar drops a `read_only` `run_command`.

    A class-body declaration is a name, not an attribute, so only a read is found.
    """
    repo = Path(__file__).resolve().parents[3]
    shipped = [
        path
        for top in ("src", *EXTENSION_TREES, "tools")
        for path in (repo / top).rglob("*.py")
        if "tests" not in path.relative_to(repo).parts
    ]
    readers = {
        path.relative_to(repo).as_posix()
        for path in shipped
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.Attribute) and node.attr == "supports_post_failure_evaluation")
        or (isinstance(node, ast.Constant) and node.value == "supports_post_failure_evaluation")
    }
    assert readers == {"src/coder_eval/schema/inputs/criteria/base.py"}


def test_only_an_agent_judge_raises_its_reference_limits() -> None:
    judge = {"description": "d", "prompt": "p"}
    assert LLMJudgeCriterion(**judge).reference_limits == (200, 2 * 1024 * 1024)
    assert AgentJudgeCriterion(**judge).reference_limits == (200, 2 * 1024 * 1024)
    raised = AgentJudgeCriterion(**judge, max_reference_files=1_000, max_reference_bytes=16 * 1024 * 1024)
    assert raised.reference_limits == (1_000, 16 * 1024 * 1024)
    with pytest.raises(ValidationError, match="max_reference_files"):
        LLMJudgeCriterion(**judge, max_reference_files=300)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_reference_files", 0),
        ("max_reference_files", 1_001),
        ("max_reference_bytes", 0),
        ("max_reference_bytes", 16 * 1024 * 1024 + 1),
    ],
)
def test_a_reference_limit_out_of_range_is_refused(field: str, value: int) -> None:
    with pytest.raises(ValidationError, match=field):
        AgentJudgeCriterion(description="d", prompt="p", **{field: value})
