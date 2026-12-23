"""Every input model derives from `Input`: closed to unknown keys, a removed key names its fix, and a bool is
never a number."""

import importlib
import inspect
import pkgutil
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Literal

import pytest
import yaml
from pydantic import BaseModel, Field, StrictInt, ValidationError

import coder_eval.schema.inputs as inputs
from coder_eval.harness.registry import load_harnesses
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, kind_configs
from coder_eval.schema.inputs.base import Input, is_number, is_number_map
from coder_eval.schema.inputs.cli_match import CliMatch
from coder_eval.schema.inputs.criteria.judges import AgentJudgeCriterion, JudgeCriterion, LLMJudgeCriterion
from coder_eval.schema.inputs.criteria.trajectory import (
    CliCalledCriterion,
    ReferenceComparisonCriterion,
    RunCommandCriterion,
)
from coder_eval.schema.inputs.finite import FiniteFloat
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.task import REMOVED_CRITERION_TYPES, ReferenceSource, TaskDefinition
from tests.corpus import changelog_0200
from tools.workspace import released_kinds


def _input_models() -> list[type[BaseModel]]:
    found: list[type[BaseModel]] = []
    for info in pkgutil.walk_packages(inputs.__path__, f"{inputs.__name__}."):
        module = importlib.import_module(info.name)
        found += [
            cls
            for _, cls in inspect.getmembers(module, inspect.isclass)
            if cls.__module__ == module.__name__ and issubclass(cls, BaseModel)
        ]
    return found


MODELS = _input_models()

load_harnesses()
REFUSING_MODELS = sorted(
    {*(model for model in MODELS if issubclass(model, Input)), *kind_configs().values()},
    key=lambda model: model.__qualname__,
)
REMOVED_ROWS = [(model, key, hint) for model in REFUSING_MODELS for key, hint in model.removed_keys.items()]
PUBLIC_MODELS = sorted(
    {*(model for model in MODELS if issubclass(model, Input)), *released_kinds(kind_configs()).values()},
    key=lambda model: model.__qualname__,
)
"""The models the public CHANGELOG answers for: every model but the config of an unreleased kind."""

NOT_A_0_20_CHANGE = frozenset(
    {
        (ReferenceSource, "code"),
        (ReferenceSource, "file"),
        (JudgeCriterion, "verdict_channel"),
        (TaskDefinition, "program_stdout_equals"),
        (TaskDefinition, "code_lints"),
        (TaskDefinition, "scored_command"),
    }
)
"""0.12.7 refused them too, so they are no 0.20 change: ``ReferenceSource``'s ``code`` and ``file``, a judge's
``verdict_channel`` (``v0.12.7:src/coder_eval/models/criteria.py:53-57``), and three criterion types
(``v0.12.7:src/coder_eval/models/tasks.py:73-75``), which ``TaskDefinition`` refuses."""


def _declares(model: type[Input], key: str) -> bool:
    """Whether ``model`` names ``key`` in its ``removed_keys`` and no base of it does."""
    return not any(key in getattr(base, "removed_keys", {}) for base in model.__mro__[1:])


REFUSED_PAIRS = frozenset(
    {(model, key) for model in PUBLIC_MODELS for key in model.removed_keys if _declares(model, key)}
    | {(TaskDefinition, name) for name in REMOVED_CRITERION_TYPES}
)
CHANGELOG_KEYS = sorted(REFUSED_PAIRS - NOT_A_0_20_CHANGE, key=lambda pair: (pair[0].__qualname__, pair[1]))


def test_a_subclass_hint_wins_over_its_bases_hint_for_the_same_key() -> None:
    class Overrides(BaseAgentConfig):
        removed_keys = MappingProxyType({"system_prompt_file": "the subclass hint"})

    assert Overrides.removed_keys["system_prompt_file"] == "the subclass hint"
    with pytest.raises(ValidationError, match="the subclass hint"):
        Overrides.model_validate({"system_prompt_file": "p.txt"})


def test_a_subclass_map_holds_its_bases_keys() -> None:
    class Declares(BaseAgentConfig):
        removed_keys = MappingProxyType({"old_key": "old_key is not a field; delete it."})

    class DeclaresNothing(BaseAgentConfig):
        pass

    assert dict(vars(Declares)["removed_keys"]) == {
        **BaseAgentConfig.removed_keys,
        "old_key": "old_key is not a field; delete it.",
    }
    assert "removed_keys" not in vars(DeclaresNothing)
    with pytest.raises(ValidationError) as caught:
        Declares.model_validate({"system_prompt_file": "p.txt"})
    assert [error["msg"] for error in caught.value.errors()] == [
        f"Value error, {BaseAgentConfig.removed_keys['system_prompt_file']}"
    ]


def test_a_map_that_inherited_maps_names_holds_its_bases_entries() -> None:
    class Names(Input):
        inherited_maps: ClassVar[tuple[str, ...]] = ("removed_keys", "extra_map")
        extra_map: ClassVar[Mapping[str, int]] = MappingProxyType({"a": 1})

    class Extends(Names):
        extra_map = MappingProxyType({"b": 2})

    assert dict(Extends.extra_map) == {"a": 1, "b": 2}


def test_every_kind_config_is_read() -> None:
    assert len(kind_configs()) >= 7


def test_the_walk_finds_the_input_models() -> None:
    assert {CliMatch, CliCalledCriterion, ReferenceSource, Input} <= set(MODELS)


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__qualname__)
def test_every_input_model_derives_from_input_and_forbids_unknown_keys(model: type[BaseModel]) -> None:
    assert issubclass(model, Input)
    assert model.model_config.get("extra") == "forbid"


def test_the_removed_keys_live_on_their_models() -> None:
    owners = {
        (model.__name__, key)
        for model in PUBLIC_MODELS
        for key in vars(model).get("removed_keys", {})
        if _declares(model, key)
    }
    assert owners == {
        ("JudgeCriterion", "verdict_channel"),
        ("CliCalledCriterion", "log"),
        ("ReferenceSource", "code"),
        ("ReferenceSource", "file"),
        ("ExperimentDefaults", "driver"),
        ("ExperimentVariant", "initial_prompt_file"),
        ("ExperimentVariant", "driver"),
        ("TaskDefinition", "initial_prompt_file"),
        ("TaskDefinition", "working_directory_prefix"),
        ("TaskDefinition", "environment_notes"),
        ("BaseAgentConfig", "system_prompt_file"),
        ("BaseAgentConfig", "context_window"),
        ("ReferenceComparisonCriterion", "similarity_threshold"),
        ("DockerDriverConfig", "egress_allowlist"),
        ("DockerDriverConfig", "grading_network"),
        ("DockerDriverConfig", "grading_egress_allowlist"),
        ("CodexAgentConfig", "tool_output_token_limit"),
        ("CodexAgentConfig", "sdk_options"),
        ("OpenCodeAgentConfig", "sdk_options"),
        ("OpenCodeAgentConfig", "require_token_telemetry"),
        ("AntigravityAgentConfig", "sdk_options"),
        ("DelegateAgentConfig", "sdk_options"),
        ("DelegateAgentConfig", "session_id"),
    }


@pytest.mark.parametrize(
    ("model", "key"), CHANGELOG_KEYS, ids=[f"{model.__qualname__}-{key}" for model, key in CHANGELOG_KEYS]
)
def test_each_removed_key_is_in_the_changelog(model: type[Input], key: str) -> None:
    """A key or a criterion type that 0.20 refuses is named, in backticks, in the 0.20.0 section."""
    assert f"`{key}`" in changelog_0200(), (
        f"the 0.20.0 section of CHANGELOG.md does not name {model.__qualname__}.{key}"
    )


@pytest.mark.parametrize(
    "phrase",
    [
        "a `max_turns` that a task sets",
        "that target is `expected_tool_calls`",
        "`pass_threshold: 0` fails when its checker cannot measure",
        "lowers that criterion's `completion_rate`",
        "the mean over the replicates that are not errors",
        "refuses an `extra_mounts` source that overlaps the grading material",
        "gets no grading material between turns",
    ],
)
def test_each_0_12_change_the_corpus_meets_is_in_the_changelog(phrase: str) -> None:
    assert phrase in " ".join(changelog_0200().split())


def test_the_changelog_states_the_reference_comparison_default() -> None:
    default = ReferenceComparisonCriterion.model_fields["pass_threshold"].default
    assert f"its own `pass_threshold`, default {default}" in " ".join(changelog_0200().split())


def test_each_key_that_is_no_0_20_change_is_still_refused() -> None:
    assert REFUSED_PAIRS >= NOT_A_0_20_CHANGE


@pytest.mark.parametrize(
    ("model", "key", "hint"), REMOVED_ROWS, ids=[f"{model.__qualname__}-{key}" for model, key, _ in REMOVED_ROWS]
)
def test_a_removed_key_is_refused_with_its_own_message_before_the_generic_error(
    model: type[Input], key: str, hint: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        model.model_validate({key: "anything", "an_unknown_key": 1})
    errors = caught.value.errors()
    assert [error["msg"] for error in errors] == [f"Value error, {hint}"]
    assert "Extra inputs are not permitted" not in str(caught.value)


@pytest.mark.parametrize(
    ("model", "key", "hint"), REMOVED_ROWS, ids=[f"{model.__qualname__}-{key}" for model, key, _ in REMOVED_ROWS]
)
def test_a_removed_key_set_to_null_is_dropped_not_refused(model: type[Input], key: str, hint: str) -> None:
    """A record written before the removal stored the key as ``null``; it must still load."""
    with pytest.raises(ValidationError) as caught:
        model.model_validate({key: None, "an_unknown_key": 1})
    messages = [error["msg"] for error in caught.value.errors()]
    assert f"Value error, {hint}" not in messages
    assert [tuple(error["loc"]) for error in caught.value.errors() if error["type"] == "extra_forbidden"] == [
        ("an_unknown_key",)
    ]


def test_a_task_stored_with_the_removed_prompt_file_keys_as_null_loads() -> None:
    stored = {
        "task_id": "t",
        "description": "d",
        "success_criteria": [{"type": "file_exists", "path": "a.txt", "description": "a"}],
        "initial_prompt": "do it",
        "initial_prompt_file": None,
        "agent": {"type": "claude-code", "system_prompt_file": None},
    }
    task = TaskDefinition.model_validate(stored)
    dumped = task.model_dump()
    assert "initial_prompt_file" not in dumped
    assert "system_prompt_file" not in dumped["agent"]


@pytest.mark.parametrize(
    ("model", "key", "phrase"),
    [
        (LLMJudgeCriterion, "verdict_channel", "verdict_channel is not a field"),
        (AgentJudgeCriterion, "verdict_channel", "verdict_channel is not a field"),
        (CliCalledCriterion, "log", "cli_called has no `log` field"),
        (ReferenceSource, "code", "reference.code is not a field: a reference is always a DIRECTORY"),
        (ReferenceSource, "file", "reference.file is not a field: a reference is always a DIRECTORY"),
    ],
    ids=["llm-judge", "agent-judge", "cli-called", "reference-code", "reference-file"],
)
def test_each_model_a_yaml_names_refuses_its_removed_key(model: type[Input], key: str, phrase: str) -> None:
    with pytest.raises(ValidationError) as caught:
        model.model_validate({key: "anything"})
    errors = caught.value.errors()
    assert len(errors) == 1
    assert phrase in errors[0]["msg"]


def test_a_reference_with_both_removed_forms_names_the_first() -> None:
    with pytest.raises(ValidationError, match=r"reference\.code is not a field") as caught:
        ReferenceSource.model_validate({"code": "x", "file": "y"})
    assert "reference.file" not in str(caught.value)


@pytest.mark.parametrize("data", ["get", 3, None], ids=["str", "int", "none"])
def test_a_value_that_is_not_a_mapping_passes_the_base_unchanged(data: Any) -> None:
    class Probe(Input):
        removed_keys = MappingProxyType({"get": "never read"})

    with pytest.raises(ValidationError) as caught:
        Probe.model_validate(data)
    assert [error["type"] for error in caught.value.errors()] == ["model_type"]


def test_a_cli_match_shorthand_still_names_its_own_fix() -> None:
    with pytest.raises(ValidationError, match="must be a mapping, not a bare string"):
        CliMatch.model_validate("projects get")


_WRAPPERS = frozenset({"default", "nullable", "function-before", "function-after", "function-wrap", "function-plain"})


def _resolve(node: Any, defs: Mapping[str, dict[str, Any]]) -> Any:
    while isinstance(node, dict) and node.get("type") == "definition-ref":
        node = defs[node["schema_ref"]]
    return node


def _unwrap(node: Any, defs: Mapping[str, dict[str, Any]]) -> Any:
    node = _resolve(node, defs)
    while isinstance(node, dict) and node.get("type") in _WRAPPERS and "schema" in node:
        node = _resolve(node["schema"], defs)
    return node


def _core_kinds(node: Any, defs: Mapping[str, dict[str, Any]]) -> set[str]:
    node = _unwrap(node, defs)
    if not isinstance(node, dict):
        return set()
    if node.get("type") == "union":
        return {
            kind
            for choice in node["choices"]
            for kind in _core_kinds(choice[0] if isinstance(choice, tuple) else choice, defs)
        }
    if node.get("type") == "literal":
        return {type(value).__name__ for value in node["expected"]}
    return {node["type"]}


def _is_core_number(kinds: set[str]) -> bool:
    return bool(kinds & {"int", "float"}) and "bool" not in kinds


def _core_fields(model: type[BaseModel]) -> tuple[dict[str, Any], Mapping[str, dict[str, Any]]]:
    schema: dict[str, Any] = dict(model.__pydantic_core_schema__)
    defs = {d["ref"]: d for d in schema.get("definitions", [])} if schema.get("type") == "definitions" else {}
    node = _resolve(schema, defs)
    while node.get("type") != "model":
        node = _resolve(node.get("schema", node), defs)
    inner = node["schema"]
    while inner.get("type") != "model-fields":
        inner = _resolve(inner["schema"], defs)
    return inner["fields"], defs


def core_number_fields(model: type[BaseModel]) -> dict[str, str]:
    """Field name -> ``"scalar"`` or ``"map"``, read from the pydantic core schema, not the annotation."""
    fields, defs = _core_fields(model)
    found: dict[str, str] = {}
    for name, field in fields.items():
        node = _unwrap(field["schema"], defs)
        if _is_core_number(_core_kinds(node, defs)):
            found[name] = "scalar"
        elif (
            isinstance(node, dict)
            and node.get("type") == "dict"
            and _is_core_number(_core_kinds(node["values_schema"], defs))
        ):
            found[name] = "map"
    return found


NUMBER_FIELDS = [(model, name, kind) for model in MODELS for name, kind in sorted(core_number_fields(model).items())]


@pytest.mark.parametrize(
    ("annotation", "number", "number_map"),
    [
        (int, True, False),
        (float, True, False),
        (int | None, True, False),
        (FiniteFloat | None, True, False),
        (Literal["root"] | Annotated[StrictInt, Field(gt=0)], True, False),
        (bool, False, False),
        (int | bool, False, False),
        (str, False, False),
        (Literal["a", "b"], False, False),
        (list[int], False, False),
        (dict[str, float], False, True),
        (dict[str, FiniteFloat], False, True),
        (dict[str, FiniteFloat] | None, False, True),
        (dict[str, str], False, False),
    ],
)
def test_the_walk_tells_a_number_from_a_bool_and_a_generic(annotation: object, number: bool, number_map: bool) -> None:
    assert (is_number(annotation), is_number_map(annotation)) == (number, number_map)


def test_the_core_walk_finds_number_fields() -> None:
    assert len(NUMBER_FIELDS) >= 100
    assert {kind for _, _, kind in NUMBER_FIELDS} == {"scalar", "map"}


@pytest.mark.parametrize(
    ("model", "field", "kind"),
    NUMBER_FIELDS,
    ids=[f"{model.__qualname__}-{field}" for model, field, _ in NUMBER_FIELDS],
)
def test_a_bool_in_a_number_field_is_refused_naming_the_field(model: type[BaseModel], field: str, kind: str) -> None:
    value: object = True if kind == "scalar" else {"k": True}
    with pytest.raises(ValidationError) as caught:
        model.model_validate({field: value})
    assert any(error["type"] == "bool_not_number" and error["loc"][0] == field for error in caught.value.errors())


_COMMAND = {"type": "run_command", "command": "true", "description": "d"}


@pytest.mark.parametrize(
    ("given", "loc"),
    [
        (yaml.safe_load("weight: no"), ("weight",)),
        ({"timeout": True}, ("timeout",)),
        ({"pass_threshold": True}, ("pass_threshold",)),
        ({"suite_thresholds": {"accuracy": True}}, ("suite_thresholds", "accuracy")),
    ],
    ids=["yaml-no", "timeout", "pass-threshold", "suite-threshold"],
)
def test_a_criterion_refuses_a_bool_number_at_its_loc(given: dict[str, Any], loc: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError) as caught:
        RunCommandCriterion.model_validate({**_COMMAND, **given})
    assert [(error["type"], error["loc"]) for error in caught.value.errors()] == [("bool_not_number", loc)]


def test_run_limits_refuses_a_bool_tool_call_cap() -> None:
    with pytest.raises(ValidationError, match="not a bool") as caught:
        RunLimits.model_validate({"max_tool_calls": True})
    assert [error["loc"] for error in caught.value.errors()] == [("max_tool_calls",)]


def test_the_same_fields_take_numbers() -> None:
    criterion = RunCommandCriterion.model_validate(
        {**_COMMAND, "weight": 0.5, "timeout": 5, "pass_threshold": 1, "suite_thresholds": {"accuracy": 0.5}}
    )
    assert (criterion.weight, criterion.timeout, criterion.pass_threshold) == (0.5, 5, 1)
    assert criterion.suite_thresholds == {"accuracy": 0.5}
    assert RunLimits.model_validate({"max_tool_calls": 3}).max_tool_calls == 3
