"""Which checker serves which YAML ``type``, declared once (arch#grading and arch#extension-spi).

:data:`BUILTIN_ENTRIES` is the one tuple of built-in `(model, checker)` pairs, and an
out-of-tree package adds its own through the ``coder_eval.criteria`` entry-point group. The model
names the type and the extra that serves it.
:func:`criteria` merges them and :func:`checkers` projects arch#grading's ``CHECKERS`` map out of that
one registry, so nothing in the package hand-feeds a second list.
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, get_args

from coder_eval.grading.agent_judge import AgentExecutor
from coder_eval.grading.checkers import AnyChecker, Checker
from coder_eval.grading.classification import ClassificationMatch
from coder_eval.grading.commands import RunCommand
from coder_eval.grading.files import FileCheck, FileContains, FileExists, FileMatchesRegex
from coder_eval.grading.json_check import JsonCheck
from coder_eval.grading.judge import LLMExecutor
from coder_eval.grading.live import CommandExecutedVerdict, SkillTriggeredVerdict
from coder_eval.grading.live_cases import COMMAND_EXECUTED_CASES, SKILL_TRIGGERED_CASES, LiveCase
from coder_eval.grading.reference import ReferenceComparison
from coder_eval.grading.trajectory import CliCalled, CommandExecuted, CommandsEfficiency, SkillTriggered
from coder_eval.kernel.entry_points import EntryPointError, EntryPoints, check_spi_version, load_group
from coder_eval.kernel.ports import LiveVerdict
from coder_eval.schema.inputs.criteria import (
    AgentJudgeCriterion,
    BaseSuccessCriterion,
    ClassificationMatchCriterion,
    CliCalledCriterion,
    CommandExecutedCriterion,
    CommandsEfficiencyCriterion,
    FileCheckCriterion,
    FileContainsCriterion,
    FileExistsCriterion,
    FileMatchesRegexCriterion,
    JsonCheckCriterion,
    LiveSuccessCriterion,
    LLMJudgeCriterion,
    ReferenceComparisonCriterion,
    RunCommandCriterion,
    SkillTriggeredCriterion,
    SuccessCriterion,
)
from coder_eval.schema.inputs.task import TaskDefinition


CRITERIA_GROUP = "coder_eval.criteria"
"""The entry-point group a criterion package registers its :class:`CriterionEntry` in."""


class CriterionRegistryError(EntryPointError):
    """A criterion registration the framework cannot trust."""


@dataclass(frozen=True)
class CriterionEntry[C: BaseSuccessCriterion]:
    """One criterion type, end to end: its YAML model, its checker, and its live half.

    ``C`` binds the three: pyright refuses an entry whose checker or live verdict takes another
    criterion type than ``model``. A registry keyed by ``type`` name holds ``CriterionEntry[Any]``.
    ``live`` and ``cases`` are set only on a :class:`LiveSuccessCriterion` type; the live verdicts fill
    them and rule R08 replays the cases against the verdict.
    """

    model: type[C]
    checker: Checker[C]
    live: Callable[[C], LiveVerdict] | None = None
    cases: tuple[LiveCase, ...] = field(default_factory=tuple)
    read_only: bool = False
    """The checker only reads the workspace or the stored trajectory: no command, no model call, no
    write. The detached-grading consent gate does not list it. It is not the ``read_only`` of a
    `RunCommandCriterion`: a ``run_command`` stays on the consent list whatever its flag."""

    @property
    def type_name(self) -> str:
        """The YAML ``type`` this entry serves: its model's ``type`` default."""
        return self.model.model_fields["type"].default


BUILTIN_ENTRIES = (
    CriterionEntry(FileExistsCriterion, FileExists(), read_only=True),
    CriterionEntry(FileContainsCriterion, FileContains(), read_only=True),
    CriterionEntry(FileMatchesRegexCriterion, FileMatchesRegex(), read_only=True),
    CriterionEntry(FileCheckCriterion, FileCheck(), read_only=True),
    CriterionEntry(JsonCheckCriterion, JsonCheck(), read_only=True),
    CriterionEntry(ClassificationMatchCriterion, ClassificationMatch(), read_only=True),
    CriterionEntry(RunCommandCriterion, RunCommand()),
    CriterionEntry(ReferenceComparisonCriterion, ReferenceComparison(), read_only=True),
    CriterionEntry(
        CommandExecutedCriterion,
        CommandExecuted(),
        live=CommandExecutedVerdict,
        cases=COMMAND_EXECUTED_CASES,
        read_only=True,
    ),
    CriterionEntry(CliCalledCriterion, CliCalled(), read_only=True),
    CriterionEntry(CommandsEfficiencyCriterion, CommandsEfficiency(), read_only=True),
    CriterionEntry(
        SkillTriggeredCriterion,
        SkillTriggered(),
        live=SkillTriggeredVerdict,
        cases=SKILL_TRIGGERED_CASES,
        read_only=True,
    ),
    CriterionEntry(LLMJudgeCriterion, LLMExecutor()),
    CriterionEntry(AgentJudgeCriterion, AgentExecutor()),
)
"""The built-in criterion types, in the order the union declares them.

The tuple has no declared type on purpose: under a declared ``CriterionEntry[Any]``, pyright solves
``C`` as ``Any`` and no longer checks that each checker and live verdict take its model."""


_CRITERIA: dict[str, CriterionEntry[Any]] = {}
_VIEW: Mapping[str, CriterionEntry[Any]] = MappingProxyType(_CRITERIA)
_loaded = False


def _union_models() -> tuple[type[BaseSuccessCriterion], ...]:
    return get_args(get_args(SuccessCriterion)[0])


def union_type_names() -> frozenset[str]:
    """Every ``type`` tag the ``SuccessCriterion`` union admits."""
    names: set[str] = set()
    for model in _union_models():
        default = model.model_fields["type"].default
        if isinstance(default, str):
            names.add(default)
    return frozenset(names)


def extra_types() -> frozenset[str]:
    """The union members an extra serves: each model whose ``extra`` names one.

    The models are in the core, so this answers when the extra is not installed, and `plan`'s
    refusal names the install.
    """
    return frozenset(model.model_fields["type"].default for model in _union_models() if model.extra is not None)


def load_criteria(*, entry_points: EntryPoints = importlib.metadata.entry_points) -> Mapping[str, CriterionEntry[Any]]:
    """The built-in entries plus every registered one, validated as a whole.

    Raises:
        CriterionRegistryError: two entry points claim one type, an entry point will not load, an
            entry is not a :class:`CriterionEntry`, its checker's module declares no SPI version
            or another one, its model's ``type`` default disagrees with the name it registered
            under, that type is not a ``SuccessCriterion`` union member, its live verdict and its
            model disagree about being live-observable, it shadows a built-in, or a union member is
            left with no checker.
    """
    global _loaded
    discovered: dict[str, CriterionEntry[Any]] = {entry.type_name: entry for entry in BUILTIN_ENTRIES}
    for name, loaded in load_group(CRITERIA_GROUP, entry_points=entry_points, error=CriterionRegistryError).items():
        entry = _validated(name, loaded)
        if name in discovered:
            raise CriterionRegistryError(f"criterion type {name!r} is a built-in; a package must not shadow it.")
        discovered[name] = entry
    _refuse_an_unserved_type(discovered)
    _CRITERIA.clear()
    _CRITERIA.update(discovered)
    _loaded = True
    return _VIEW


def _validated(name: str, loaded: object) -> CriterionEntry[Any]:
    if not isinstance(loaded, CriterionEntry):
        raise CriterionRegistryError(
            f"criterion type {name!r}: the entry point must name a CriterionEntry, got {loaded!r}."
        )
    declared = loaded.type_name
    if declared != name:
        raise CriterionRegistryError(
            f"criterion type {name!r}: {loaded.model.__name__} declares type {declared!r}. The entry-point "
            + "name and the model must name one type, or a task resolves against a checker it never runs."
        )
    if name not in union_type_names():
        raise CriterionRegistryError(
            f"criterion type {name!r} is not a member of the SuccessCriterion union, so no task can declare it; "
            + "add the model to the SuccessCriterion union."
        )
    _check_spi(name, loaded)
    if loaded.live is not None and not issubclass(loaded.model, LiveSuccessCriterion):
        raise CriterionRegistryError(
            f"criterion type {name!r}: {loaded.model.__name__} carries a live verdict but is not a "
            + "LiveSuccessCriterion, so nothing arms it and the monitor would never ask."
        )
    if loaded.live is None and issubclass(loaded.model, LiveSuccessCriterion):
        raise CriterionRegistryError(
            f"criterion type {name!r}: {loaded.model.__name__} is a LiveSuccessCriterion with no live verdict, "
            + "so the first armed run would stop with nothing to ask (R08)."
        )
    return loaded


def _check_spi(name: str, entry: CriterionEntry[Any]) -> None:
    """The checker's module must declare ``spi_version``, and it must be the one this coder_eval provides.

    A package that never says which SPI it was written against cannot be told apart from one
    written against the wrong one, so silence is refused as a mismatch is.
    """
    module = importlib.import_module(type(entry.checker).__module__)
    check_spi_version(
        getattr(module, "spi_version", None),
        subject=f"criterion type {name!r}: {module.__name__}",
        package="criterion",
        error=CriterionRegistryError,
    )


def _refuse_an_unserved_type(discovered: Mapping[str, CriterionEntry[Any]]) -> None:
    """Every ``type`` the union admits must have a checker, or the plan would refuse a valid task."""
    missing = sorted(union_type_names() - set(discovered) - extra_types())
    if missing:
        raise CriterionRegistryError(
            f"the SuccessCriterion union admits {missing} with no registered checker; "
            + "every type a task may declare must be servable or behind a named extra."
        )


def checkers() -> Mapping[str, AnyChecker]:
    """arch#grading's ``CHECKERS``: every registered type's checker, keyed by type name.

    Derived from :func:`criteria`, so a criterion an entry point added is served exactly as a
    built-in is. A map built from :data:`BUILTIN_ENTRIES` alone would let `plan` accept a vendor
    type the grade could then not check.
    """
    return MappingProxyType({name: entry.checker for name, entry in criteria().items()})


def servable_types() -> frozenset[str]:
    """Every ``type`` a task may declare today: exactly the registered ones.

    ``plan`` refuses anything else, and a union member that is missing here is an uninstalled
    extra, which the refusal names.
    """
    return frozenset(criteria())


def criteria() -> Mapping[str, CriterionEntry[Any]]:
    """Every registered criterion type, loading the entry points on the first call."""
    if not _loaded:
        load_criteria()
    return _VIEW


def _reset_for_tests() -> None:  # pyright: ignore[reportUnusedFunction] - the test suite is its caller
    """Forget every registration so the next `criteria()` loads again. Tests only."""
    global _loaded
    _CRITERIA.clear()
    _loaded = False


def live_verdicts() -> dict[str, Callable[[Any], LiveVerdict]]:
    """Criterion type -> its verdict factory, for every registered entry that carries one."""
    return {name: entry.live for name, entry in criteria().items() if entry.live is not None}


def armed_verdicts(task: TaskDefinition) -> list[LiveVerdict]:
    """The monitor's armed set: one verdict per armed criterion, in declaration order.

    Empty unless `TaskDefinition.arms_early_stop`, so a kill switch disarms every criterion at
    once. A criterion whose type registers no verdict cannot be armed: `is_stop_armed` is only
    ever true on a `LiveSuccessCriterion`, and every live type ships its verdict (R08).
    """
    if not task.arms_early_stop:
        return []
    factories = live_verdicts()
    return [
        factories[criterion.type](criterion)
        for criterion in task.success_criteria
        if isinstance(criterion, LiveSuccessCriterion) and criterion.is_stop_armed
    ]
