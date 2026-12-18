"""The criteria registry: the built-ins, the entry-point group, and what it refuses."""

from __future__ import annotations

import importlib.metadata
import sys
import types
from collections.abc import Iterable, Sequence
from typing import Literal, get_args

import pytest

from coder_eval.grading import registry as registry_module
from coder_eval.grading.checkers import Evidence, result
from coder_eval.grading.classification import ClassificationMatch
from coder_eval.grading.commands import RunCommand
from coder_eval.grading.registry import (
    BUILTIN_ENTRIES,
    CRITERIA_GROUP,
    CriterionEntry,
    CriterionRegistryError,
    checkers,
    criteria,
    extra_types,
    load_criteria,
    servable_types,
    union_type_names,
)
from coder_eval.schema.inputs.criteria import (
    BaseSuccessCriterion,
    FileExistsCriterion,
    JsonCheckCriterion,
    SuccessCriterion,
    UiPathEvalCriterion,
)
from coder_eval.schema.records.grade import CriterionResult
from coder_eval.spi import SPI_VERSION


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


class Demo:
    async def check(self, criterion: BaseSuccessCriterion, ev: Evidence) -> CriterionResult:
        return result(criterion, score=1.0)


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


@pytest.fixture(autouse=True)
def _forget_the_registry() -> Iterable[None]:
    registry_module._reset_for_tests()
    yield
    registry_module._reset_for_tests()


class TestTheBuiltIns:
    def test_every_built_in_checker_is_declared_once(self) -> None:
        assert sorted(entry.type_name for entry in BUILTIN_ENTRIES) == BUILT_IN_TYPES

    def test_the_checkers_map_is_derived_from_the_registry(self) -> None:
        served = checkers()
        assert sorted(set(served) - extra_types()) == BUILT_IN_TYPES
        assert served["run_command"] is next(e.checker for e in BUILTIN_ENTRIES if e.type_name == "run_command")
        assert isinstance(served["classification_match"], ClassificationMatch)
        assert isinstance(served["run_command"], RunCommand)

    def test_a_registered_criterion_is_served_like_a_built_in(self) -> None:
        """A map built from the built-ins alone would let `plan` accept what grading cannot check."""
        demo = CriterionEntry(UiPathEvalCriterion, Demo())
        load_criteria(entry_points=loading([demo]))  # type: ignore[arg-type]
        assert checkers()["uipath_eval"] is demo.checker

    def test_exactly_the_live_models_carry_a_verdict_and_cases(self) -> None:
        """A live half exists on every `LiveSuccessCriterion` type and on no other (R08 replays it)."""
        from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion

        live = {entry.type_name for entry in BUILTIN_ENTRIES if entry.live is not None}
        assert live == {entry.type_name for entry in BUILTIN_ENTRIES if issubclass(entry.model, LiveSuccessCriterion)}
        assert live == {"command_executed", "skill_triggered"}
        assert all(bool(entry.cases) == (entry.live is not None) for entry in BUILTIN_ENTRIES)

    def test_the_union_and_the_registry_together_cover_every_declared_type(self) -> None:
        assert union_type_names() - servable_types() <= extra_types()

    def test_the_extra_served_types_come_from_the_models(self, monkeypatch: pytest.MonkeyPatch) -> None:
        members: tuple[type[BaseSuccessCriterion], ...] = get_args(get_args(SuccessCriterion)[0])
        expected = {model.model_fields["type"].default for model in members if model.extra is not None}
        assert expected
        assert extra_types() == expected
        monkeypatch.setattr(FileExistsCriterion, "extra", "alpha")
        assert extra_types() == {*expected, "file_exists"}

    def test_the_type_name_is_the_model_s_type(self) -> None:
        assert CriterionEntry(UiPathEvalCriterion, Demo()).type_name == "uipath_eval"

    def test_exactly_the_built_ins_that_only_read_are_read_only(self) -> None:
        """The consent gate lists every other type."""
        assert {name for name, entry in criteria().items() if entry.read_only} == READ_ONLY_TYPES

    def test_an_entry_is_not_read_only_unless_it_says_so(self) -> None:
        assert CriterionEntry(UiPathEvalCriterion, Demo()).read_only is False

    def test_the_installed_extra_serves_uipath_eval(self) -> None:
        pytest.importorskip("coder_eval_uipath")
        assert "uipath_eval" in criteria()
        assert "uipath_eval" in servable_types()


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
        demo = CriterionEntry(UiPathEvalCriterion, Demo())
        loaded = load_criteria(entry_points=loading([demo]))  # type: ignore[arg-type]
        assert loaded["uipath_eval"] is demo
        assert set(BUILT_IN_TYPES) <= set(loaded)


class TestRefusals:
    def test_an_entry_that_is_not_a_criterion_entry_is_refused(self) -> None:
        with pytest.raises(CriterionRegistryError, match="must name a CriterionEntry"):
            load_criteria(entry_points=points(entry_point("uipath_eval", "os.path:sep")))  # type: ignore[arg-type]

    def test_a_model_whose_type_disagrees_with_the_entry_name_is_refused(self) -> None:
        mismatched = CriterionEntry(JsonCheckCriterion, Demo())
        with pytest.raises(CriterionRegistryError, match="declares type 'json_check'"):
            load_criteria(entry_points=loading([mismatched], names=["uipath_eval"]))  # type: ignore[arg-type]

    def test_an_entry_outside_the_union_is_refused(self) -> None:
        class NotInUnion(BaseSuccessCriterion):
            type: Literal["not_in_union"] = "not_in_union"

        outsider = CriterionEntry(NotInUnion, Demo())
        with pytest.raises(CriterionRegistryError, match="not a member of the SuccessCriterion union"):
            load_criteria(entry_points=loading([outsider], names=["not_in_union"]))  # type: ignore[arg-type]

    def test_a_checker_whose_module_declares_no_spi_version_is_refused(self) -> None:
        silent = types.ModuleType("silent_criterion_package")

        class Silent(Demo):
            pass

        Silent.__module__ = silent.__name__
        sys.modules[silent.__name__] = silent
        try:
            with pytest.raises(CriterionRegistryError, match="declares no `spi_version`"):
                load_criteria(entry_points=loading([CriterionEntry(UiPathEvalCriterion, Silent())]))  # type: ignore[arg-type]
        finally:
            del sys.modules[silent.__name__]

    def test_a_checker_written_against_another_spi_is_refused(self) -> None:
        stale = types.ModuleType("stale_criterion_package")
        stale.spi_version = SPI_VERSION + 1  # type: ignore[attr-defined]

        class Stale(Demo):
            pass

        Stale.__module__ = stale.__name__
        sys.modules[stale.__name__] = stale
        try:
            with pytest.raises(CriterionRegistryError, match=f"written against coder_eval SPI {SPI_VERSION + 1}"):
                load_criteria(entry_points=loading([CriterionEntry(UiPathEvalCriterion, Stale())]))  # type: ignore[arg-type]
        finally:
            del sys.modules[stale.__name__]

    def test_a_live_model_without_a_verdict_is_refused(self) -> None:
        from coder_eval.schema.inputs.criteria import CommandExecutedCriterion

        silent = CriterionEntry(CommandExecutedCriterion, Demo())
        with pytest.raises(CriterionRegistryError, match="LiveSuccessCriterion with no live verdict"):
            load_criteria(entry_points=loading([silent], names=["command_executed"]))  # type: ignore[arg-type]

    def test_a_live_verdict_on_a_non_live_model_is_refused(self) -> None:
        class FakeVerdict:
            pass

        wrong = CriterionEntry(FileExistsCriterion, Demo(), live=FakeVerdict)  # type: ignore[arg-type]
        with pytest.raises(CriterionRegistryError, match=r"not a\s+LiveSuccessCriterion"):
            load_criteria(entry_points=loading([wrong], names=["file_exists"]))  # type: ignore[arg-type]

    def test_a_package_may_not_shadow_a_built_in(self) -> None:
        shadow = CriterionEntry(FileExistsCriterion, Demo())
        with pytest.raises(CriterionRegistryError, match="is a built-in"):
            load_criteria(entry_points=loading([shadow]))  # type: ignore[arg-type]

    def test_two_entry_points_for_one_type_are_refused(self) -> None:
        first = entry_point("uipath_eval", "os.path:sep")
        second = entry_point("uipath_eval", "os.path:altsep")
        with pytest.raises(CriterionRegistryError, match="claimed by two entry points"):
            load_criteria(entry_points=points(first, second))  # type: ignore[arg-type]

    def test_an_entry_point_that_will_not_load_is_refused(self) -> None:
        with pytest.raises(CriterionRegistryError, match="could not be loaded"):
            load_criteria(entry_points=points(entry_point("uipath_eval", "coder_eval.nonesuch:x")))  # type: ignore[arg-type]

    def test_a_union_type_with_no_checker_and_no_extra_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(UiPathEvalCriterion, "extra", None)
        with pytest.raises(CriterionRegistryError, match="with no registered checker"):
            load_criteria(entry_points=points())  # type: ignore[arg-type]


def test_uipath_eval_is_refused_without_the_extra() -> None:
    """With no ``coder_eval.criteria`` entry point, a ``uipath_eval`` task fails at `plan`, hinted."""
    from coder_eval.resolve.checks import validate_checkers
    from coder_eval.resolve.contract import TaskResolutionError
    from coder_eval.schema.inputs.task import TaskDefinition

    load_criteria(entry_points=points())  # type: ignore[arg-type]
    assert "uipath_eval" not in servable_types()
    assert "uipath_eval" in union_type_names()
    task = TaskDefinition(
        task_id="t",
        description="d",
        initial_prompt="p",
        success_criteria=[
            {  # type: ignore[list-item]
                "type": "uipath_eval",
                "description": "x",
                "agent_name": "a",
                "eval_set": "s.json",
                "thresholds": {"*": 0.5},
            },
        ],
    )
    with pytest.raises(TaskResolutionError, match="pip install 'coder-eval\\[uipath\\]'") as caught:
        validate_checkers(task)
    assert caught.value.path == "success_criteria[0].type"
