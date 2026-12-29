"""The criteria registry: the built-ins, the entry-point group, and what it refuses."""

from __future__ import annotations

import importlib.metadata
import sys
import types
from collections.abc import Iterable, Sequence
from typing import Literal, get_args

import pydantic
import pytest
from jsonschema import Draft202012Validator
from pydantic import ConfigDict, Field, TypeAdapter, ValidationError

from coder_eval.grading import registry as registry_module
from coder_eval.grading.classification import ClassificationMatch
from coder_eval.grading.commands import RunCommand
from coder_eval.grading.registry import (
    BUILTIN_ENTRIES,
    CRITERIA_GROUP,
    CriterionEntry,
    CriterionRegistryError,
    checkers,
    criteria,
    load_criteria,
    validate_entry,
)
from coder_eval.schema.inputs.criteria import (
    BaseSuccessCriterion,
    BuiltinCriterion,
    FileExistsCriterion,
    JsonCheckCriterion,
    SuccessCriterion,
)
from coder_eval.schema.inputs.criteria import plugins as plugin_models
from coder_eval.schema.inputs.task import NORMALIZED_CRITERION_ALIASES, REMOVED_CRITERION_TYPES, TaskDefinition
from coder_eval.spi import SPI_VERSION
from tests.unit.grading.fake_plugin_criterion import DEMO_ENTRY, DemoChecker, DemoCriterion


BUILT_IN_TYPES = [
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
]
"""Every type the core registers. `uipath_eval` comes from the ``[uipath]`` extra (arch#uipath)."""

READ_ONLY_TYPES = {
    "classification_match",
    "cli_called",
    "command_executed",
    "commands_efficiency",
    "file_check",
    "file_contains",
    "file_exists",
    "file_matches_regex",
    "json_check",
    "reference_comparison",
    "skill_triggered",
}
"""The built-ins whose checker only reads the workspace or the stored trajectory."""


spi_version = SPI_VERSION
"""What a criterion package's module declares; the refusal cases below build modules that do not."""


def entry_point(name: str, value: str) -> importlib.metadata.EntryPoint:
    return importlib.metadata.EntryPoint(name=name, value=value, group=CRITERIA_GROUP)


def points(*entries: importlib.metadata.EntryPoint) -> object:
    def discover(*, group: str) -> Iterable[importlib.metadata.EntryPoint]:
        return list(entries) if group == CRITERIA_GROUP else []

    return discover


def loading(entries: Sequence[CriterionEntry], *, names: Sequence[str] | None = None) -> object:
    """A discovery function whose entry points load ``entries`` without importing anything."""

    class Fake(importlib.metadata.EntryPoint):
        def load(self) -> object:  # pyright: ignore[reportIncompatibleMethodOverride]
            return by_name[self.name]

    by_name = {name or entry.type_name: entry for name, entry in zip(names or [], entries, strict=False)} or {
        entry.type_name: entry for entry in entries
    }

    def discover(*, group: str) -> Iterable[importlib.metadata.EntryPoint]:
        if group != CRITERIA_GROUP:
            return []
        return [Fake(name=name, value=f"demo:{name}", group=CRITERIA_GROUP) for name in by_name]

    return discover


class NamesALaterClass(DemoCriterion):
    """Pydantic completes it at its first use, because ``Later`` does not exist yet."""

    later: Later | None = None


class Later(pydantic.BaseModel):
    pass


@pytest.fixture(autouse=True)
def _forget_the_registry() -> Iterable[None]:
    registry_module._reset_for_tests()
    yield
    load_criteria()


class TestTheBuiltIns:
    def test_every_built_in_checker_is_declared_once(self) -> None:
        assert sorted(entry.type_name for entry in BUILTIN_ENTRIES) == BUILT_IN_TYPES

    def test_the_checkers_map_is_derived_from_the_registry(self) -> None:
        served = checkers()
        assert set(BUILT_IN_TYPES) <= set(served)
        assert served["run_command"] is next(e.checker for e in BUILTIN_ENTRIES if e.type_name == "run_command")
        assert isinstance(served["classification_match"], ClassificationMatch)
        assert isinstance(served["run_command"], RunCommand)

    def test_a_registered_criterion_is_served_like_a_built_in(self) -> None:
        """A map built from the built-ins alone would let `plan` accept what grading cannot check."""
        demo = CriterionEntry(DemoCriterion, DemoChecker())
        load_criteria(entry_points=loading([demo]))  # type: ignore[arg-type]
        assert checkers()["demo_check"] is demo.checker

    def test_exactly_the_live_models_carry_a_verdict_and_cases(self) -> None:
        """A live half exists on every `LiveSuccessCriterion` type and on no other (R08 replays it)."""
        from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion

        live = {entry.type_name for entry in BUILTIN_ENTRIES if entry.live is not None}
        assert live == {entry.type_name for entry in BUILTIN_ENTRIES if issubclass(entry.model, LiveSuccessCriterion)}
        assert live == {"command_executed", "skill_triggered"}
        assert all(bool(entry.cases) == (entry.live is not None) for entry in BUILTIN_ENTRIES)

    def test_the_type_name_is_the_model_s_type(self) -> None:
        assert CriterionEntry(DemoCriterion, DemoChecker()).type_name == "demo_check"

    def test_exactly_the_built_ins_that_only_read_are_read_only(self) -> None:
        """The consent gate lists every other type."""
        assert {name for name, entry in criteria().items() if entry.read_only} == READ_ONLY_TYPES

    def test_an_entry_is_not_read_only_unless_it_says_so(self) -> None:
        assert CriterionEntry(DemoCriterion, DemoChecker()).read_only is False

    def test_the_installed_extra_serves_uipath_eval(self) -> None:
        pytest.importorskip("coder_eval_uipath")
        assert "uipath_eval" in criteria()


class TestLoading:
    def test_criteria_holds_the_built_ins(self) -> None:
        assert set(BUILT_IN_TYPES) <= set(criteria())

    def test_it_is_memoised_after_the_first_call(self) -> None:
        assert criteria() is criteria()

    def test_reset_makes_the_next_call_load_again(self) -> None:
        first = dict(criteria())
        registry_module._reset_for_tests()
        assert dict(criteria()) == first

    def test_an_entry_point_adds_its_type(self) -> None:
        demo = CriterionEntry(DemoCriterion, DemoChecker())
        loaded = load_criteria(entry_points=loading([demo]))  # type: ignore[arg-type]
        assert loaded["demo_check"] is demo
        assert set(BUILT_IN_TYPES) <= set(loaded)


class TestRefusals:
    def test_an_entry_that_is_not_a_criterion_entry_is_refused(self) -> None:
        with pytest.raises(CriterionRegistryError, match="must name a CriterionEntry"):
            validate_entry("demo_check", "/")

    def test_a_model_that_is_no_criterion_is_refused(self) -> None:
        class Plain(pydantic.BaseModel):
            type: Literal["plain"] = "plain"

        entry = CriterionEntry(Plain, DemoChecker())  # type: ignore[type-var]
        with pytest.raises(CriterionRegistryError, match="Plain is not a BaseSuccessCriterion"):
            validate_entry("plain", entry)

    def test_a_model_whose_type_disagrees_with_the_entry_name_is_refused(self) -> None:
        mismatched = CriterionEntry(JsonCheckCriterion, DemoChecker())
        with pytest.raises(CriterionRegistryError, match="declares type 'json_check'"):
            validate_entry("demo_check", mismatched)

    def test_a_checker_whose_module_declares_no_spi_version_is_refused(self) -> None:
        silent = types.ModuleType("silent_criterion_package")

        class Silent(DemoChecker):
            pass

        Silent.__module__ = silent.__name__
        sys.modules[silent.__name__] = silent
        try:
            with pytest.raises(CriterionRegistryError, match="declares no `spi_version`"):
                validate_entry("demo_check", CriterionEntry(DemoCriterion, Silent()))
        finally:
            del sys.modules[silent.__name__]

    def test_a_checker_written_against_another_spi_is_refused(self) -> None:
        stale = types.ModuleType("stale_criterion_package")
        stale.spi_version = SPI_VERSION + 1  # type: ignore[attr-defined]

        class Stale(DemoChecker):
            pass

        Stale.__module__ = stale.__name__
        sys.modules[stale.__name__] = stale
        try:
            with pytest.raises(CriterionRegistryError, match=f"written against coder_eval SPI {SPI_VERSION + 1}"):
                validate_entry("demo_check", CriterionEntry(DemoCriterion, Stale()))
        finally:
            del sys.modules[stale.__name__]

    def test_a_live_model_without_a_verdict_is_refused(self) -> None:
        from coder_eval.schema.inputs.criteria import CommandExecutedCriterion

        silent = CriterionEntry(CommandExecutedCriterion, DemoChecker())
        with pytest.raises(CriterionRegistryError, match="LiveSuccessCriterion with no live verdict"):
            validate_entry("command_executed", silent)

    def test_a_live_verdict_on_a_non_live_model_is_refused(self) -> None:
        class FakeVerdict:
            pass

        wrong = CriterionEntry(FileExistsCriterion, DemoChecker(), live=FakeVerdict)  # type: ignore[arg-type]
        with pytest.raises(CriterionRegistryError, match=r"not a\s+LiveSuccessCriterion"):
            validate_entry("file_exists", wrong)

    def test_a_package_may_not_shadow_a_built_in(self) -> None:
        shadow = CriterionEntry(FileExistsCriterion, DemoChecker())
        with pytest.raises(CriterionRegistryError, match="is a built-in"):
            load_criteria(entry_points=loading([shadow]))  # type: ignore[arg-type]

    def test_two_entry_points_for_one_type_are_refused(self) -> None:
        first = entry_point("demo_check", "os.path:sep")
        second = entry_point("demo_check", "os.path:altsep")
        with pytest.raises(CriterionRegistryError, match="claimed by two entry points"):
            load_criteria(entry_points=points(first, second))  # type: ignore[arg-type]

    def test_a_broken_package_may_not_claim_a_built_in(self) -> None:
        with pytest.raises(CriterionRegistryError, match="is a built-in"):
            load_criteria(entry_points=points(entry_point("file_exists", "coder_eval.nonesuch:x")))  # type: ignore[arg-type]

    def test_two_broken_entry_points_for_one_type_are_refused(self) -> None:
        gone = entry_point("demo_check", "coder_eval.nonesuch:x")
        with pytest.raises(CriterionRegistryError, match="claimed by two entry points"):
            load_criteria(entry_points=points(gone, gone))  # type: ignore[arg-type]

    def test_a_model_that_admits_an_unknown_key_is_refused(self) -> None:
        class Open(DemoCriterion):
            model_config = ConfigDict(extra="ignore")

        with pytest.raises(CriterionRegistryError, match="Open must keep extra='forbid'"):
            validate_entry("demo_check", CriterionEntry(Open, DemoChecker()))

    def test_a_model_with_an_alias_is_refused(self) -> None:
        class ByField(DemoCriterion):
            other: str = Field(default="", alias="Other")

        class ByGenerator(DemoCriterion):
            model_config = ConfigDict(alias_generator=str.upper)

        for model in (ByField, ByGenerator):
            with pytest.raises(CriterionRegistryError, match="gives a field an alias"):
                validate_entry("demo_check", CriterionEntry(model, DemoChecker()))

    @pytest.mark.parametrize("name", [*REMOVED_CRITERION_TYPES, *NORMALIZED_CRITERION_ALIASES])
    def test_a_name_the_task_loader_refuses_or_rewrites_is_refused(self, name: str) -> None:
        """The task would be refused, or graded by the built-in that the old name stands for."""
        renamed = pydantic.create_model("Renamed", __base__=BaseSuccessCriterion, type=(Literal[name], name))  # type: ignore[valid-type]
        with pytest.raises(CriterionRegistryError, match="register the criterion under another type"):
            validate_entry(name, CriterionEntry(renamed, DemoChecker()))


def _task(**criterion: object) -> TaskDefinition:
    return TaskDefinition.model_validate(
        {
            "task_id": "t",
            "description": "d",
            "initial_prompt": "p",
            "success_criteria": [{"type": "demo_check", "description": "x", **criterion}],
        }
    )


class TestTheInstalledModels:
    """`load_criteria` installs each plugin's model, so a task can declare its type."""

    def test_the_built_in_union_is_exactly_the_built_in_entries(self) -> None:
        members = get_args(get_args(BuiltinCriterion)[0])
        assert {entry.model for entry in BUILTIN_ENTRIES} == set(members)
        assert len(members) == len(BUILTIN_ENTRIES)

    def test_a_task_declares_a_registered_type(self) -> None:
        load_criteria(entry_points=loading([DEMO_ENTRY]))  # type: ignore[arg-type]
        task = _task(target="y")
        assert isinstance(task.success_criteria[0], DemoCriterion)
        assert task.success_criteria[0].target == "y"
        assert TaskDefinition.model_validate_json(task.model_dump_json()) == task

    def test_an_instance_of_a_registered_model_is_accepted(self) -> None:
        load_criteria(entry_points=loading([DEMO_ENTRY]))  # type: ignore[arg-type]
        demo = DemoCriterion(description="x", target="y")
        fields = {"task_id": "t", "description": "d", "initial_prompt": "p", "success_criteria": [demo]}
        assert TaskDefinition.model_validate(fields).success_criteria == [demo]

    def test_a_plugin_field_error_names_the_field(self) -> None:
        load_criteria(entry_points=loading([DEMO_ENTRY]))  # type: ignore[arg-type]
        with pytest.raises(ValidationError) as caught:
            _task(tarrget="y")
        assert [error["loc"] for error in caught.value.errors()] == [("success_criteria", 0, "tarrget")]

    def test_an_unregistered_type_is_refused_with_the_installed_types(self) -> None:
        load_criteria(entry_points=points())  # type: ignore[arg-type]
        with pytest.raises(ValidationError, match="unknown criterion type 'demo_check'") as caught:
            _task()
        assert "run_command" in str(caught.value)
        assert "uipath" in str(caught.value)

    def test_a_reload_forgets_the_models_of_the_last_load(self) -> None:
        load_criteria(entry_points=loading([DEMO_ENTRY]))  # type: ignore[arg-type]
        _task()
        load_criteria(entry_points=points())  # type: ignore[arg-type]
        with pytest.raises(ValidationError, match="unknown criterion type"):
            _task()

    def test_a_refused_load_keeps_the_models_of_the_last_one(self) -> None:
        load_criteria(entry_points=loading([DEMO_ENTRY]))  # type: ignore[arg-type]
        with pytest.raises(CriterionRegistryError):
            load_criteria(entry_points=points(entry_point("file_exists", "os.path:sep")))  # type: ignore[arg-type]
        assert isinstance(_task().success_criteria[0], DemoCriterion)


def test_uipath_eval_is_refused_without_the_extra() -> None:
    """With no entry point, a ``uipath_eval`` task does not load, and the error names the extra."""
    load_criteria(entry_points=points())  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=r"unknown criterion type 'uipath_eval'.*coder-eval\[<extra>\].*uipath"):
        _task(type="uipath_eval")


def test_a_type_read_before_any_load_names_the_load_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin_models, "_loaded", False)
    with pytest.raises(ValidationError, match=r"grading\.registry\.load_criteria\(\) first"):
        _task()


@pytest.mark.parametrize(
    ("criterion", "admitted"),
    [
        ({"type": "file_exists", "description": "d", "path": "p"}, True),
        ({"type": "file_exists", "description": "d", "path": "p", "pathh": "p"}, False),
        ({"type": "demo_check", "description": "d", "target": "y"}, True),
        ({"type": "demo_check"}, False),
    ],
)
def test_the_json_schema_checks_a_built_in_and_admits_a_plugin(criterion: dict[str, str], admitted: bool) -> None:
    schema = TypeAdapter(SuccessCriterion).json_schema()
    assert Draft202012Validator(schema).is_valid(criterion) is admitted


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("coder_eval.nonesuch:x", "ModuleNotFoundError: No module named 'coder_eval.nonesuch'"),
        ("os.path:sep", "must name a CriterionEntry"),
    ],
)
def test_a_broken_package_is_a_warning_and_a_task_that_uses_its_type_is_refused(
    value: str, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    loaded = load_criteria(entry_points=points(entry_point("demo_check", value)))  # type: ignore[arg-type]
    assert "demo_check" not in loaded
    (warning,) = caplog.messages
    assert "'demo_check' is not available" in warning
    assert reason in warning
    assert _task(type="file_exists", path="p").success_criteria[0].type == "file_exists"
    with pytest.raises(ValidationError, match="'demo_check' is installed, but its package did not load") as caught:
        _task()
    assert reason in str(caught.value)
    load_criteria(entry_points=points())  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="unknown criterion type 'demo_check'"):
        _task()


@pytest.mark.parametrize(
    ("model", "reason"),
    [
        (DemoCriterion(description="d"), "is not a BaseSuccessCriterion"),
        (pydantic.create_model("Unfinished", __base__=DemoCriterion, other=("NoSuchType", ...)), "cannot resolve"),
    ],
    ids=["an instance", "an unresolved annotation"],
)
def test_an_entry_whose_model_cannot_validate_refuses_only_its_own_type(model: object, reason: str) -> None:
    entry = CriterionEntry(model, DemoChecker())  # type: ignore[arg-type]
    assert "demo_check" not in load_criteria(entry_points=loading([entry], names=["demo_check"]))  # type: ignore[arg-type]
    assert _task(type="file_exists", path="p").success_criteria[0].type == "file_exists"
    with pytest.raises(ValidationError, match=reason):
        _task()


def test_a_model_that_names_a_later_class_of_its_module_is_registered() -> None:
    entry = CriterionEntry(NamesALaterClass, DemoChecker())
    assert "demo_check" in load_criteria(entry_points=loading([entry]))  # type: ignore[arg-type]
    assert _task(later={}).success_criteria[0].type == "demo_check"
