"""Which checker serves which YAML ``type``, declared once (arch#grading and arch#extension-spi).

:data:`BUILTIN_ENTRIES` is the one tuple of built-in `(model, checker)` pairs, and an
out-of-tree package adds its own through the ``coder_eval.criteria`` entry-point group. The model
names the type and the extra that serves it.
:func:`criteria` merges them and :func:`checkers` projects arch#grading's ``CHECKERS`` map out of that
one registry, so nothing in the package hand-feeds a second list.
"""

from __future__ import annotations

import importlib.metadata
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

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
)
from coder_eval.schema.inputs.criteria.plugins import install_criterion_models
from coder_eval.schema.inputs.task import NORMALIZED_CRITERION_ALIASES, REMOVED_CRITERION_TYPES, TaskDefinition


logger = logging.getLogger(__name__)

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

    export_refusal: str | None = None
    """Why a Harbor export cannot grade the type; ``None`` when it can."""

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
    CriterionEntry(CliCalledCriterion, CliCalled(), read_only=True, export_refusal="the export has no CLI recorder"),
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


def load_criteria(*, entry_points: EntryPoints = importlib.metadata.entry_points) -> Mapping[str, CriterionEntry[Any]]:
    """The built-in entries plus every registered one, with each registered model installed, so that a
    task can declare its type.

    An entry point that will not load, or that `validate_entry` refuses, is logged as a WARNING and left
    out. A task or a stored run that uses its type is refused with the reason.

    Raises:
        CriterionRegistryError: two entry points claim one type, or one claims a built-in type.
    """
    global _loaded
    built_in = {entry.type_name: entry for entry in BUILTIN_ENTRIES}
    plugins: dict[str, CriterionEntry[Any]] = {}
    broken: dict[str, str] = {}

    def leave_out(name: str, error: EntryPointError) -> None:
        cause = error.__cause__
        broken[name] = str(error) if cause is None else f"{error} {type(cause).__name__}: {cause}"

    found = load_group(CRITERIA_GROUP, entry_points=entry_points, error=CriterionRegistryError, on_broken=leave_out)
    for name, loaded in found.items():
        try:
            plugins[name] = validate_entry(name, loaded)
        except CriterionRegistryError as error:
            leave_out(name, error)
    if shadowed := sorted(built_in.keys() & (plugins.keys() | broken.keys())):
        raise CriterionRegistryError(f"criterion type {shadowed[0]!r} is a built-in; a package must not shadow it.")
    for name, reason in broken.items():
        logger.warning("criterion type %r is not available: %s", name, reason)
    install_criterion_models({name: entry.model for name, entry in plugins.items()}, broken=broken)
    _CRITERIA.clear()
    _CRITERIA.update(built_in | plugins)
    _loaded = True
    return _VIEW


def validate_entry(name: str, loaded: object) -> CriterionEntry[Any]:
    """``loaded`` as the entry of the type ``name``.

    Raises:
        CriterionRegistryError: it is not a :class:`CriterionEntry` of a criterion model, an annotation of the
            model does not resolve, the model admits an unknown key or gives a field an alias, its checker's
            module declares no SPI version or another one, its model's ``type`` default disagrees with ``name``,
            that type is a removed or an old name, or its live verdict and its model disagree about being
            live-observable.
    """
    if not isinstance(loaded, CriterionEntry):
        raise CriterionRegistryError(
            f"criterion type {name!r}: the entry point must name a CriterionEntry, got {loaded!r}."
        )
    _check_model(name, loaded.model)
    _check_fields(name, loaded.model)
    declared = loaded.type_name
    if declared != name:
        raise CriterionRegistryError(
            f"criterion type {name!r}: {loaded.model.__name__} declares type {declared!r}. The entry-point "
            + "name and the model must name one type, or a task resolves against a checker it never runs."
        )
    if name in REMOVED_CRITERION_TYPES or name in NORMALIZED_CRITERION_ALIASES:
        raise CriterionRegistryError(
            f"criterion type {name!r} is a removed or an old name that the task loader refuses or rewrites; "
            + "register the criterion under another type."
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


def _check_model(name: str, model: object) -> None:
    if not (isinstance(model, type) and issubclass(model, BaseSuccessCriterion)):
        named = model.__name__ if isinstance(model, type) else repr(model)
        raise CriterionRegistryError(
            f"criterion type {name!r}: {named} is not a BaseSuccessCriterion, so no task can use it."
        )
    if model.model_rebuild(raise_errors=False) is False:
        raise CriterionRegistryError(
            f"criterion type {name!r}: pydantic cannot resolve an annotation of {model.__name__}; "
            + "import each name that a field uses outside `if TYPE_CHECKING:`."
        )


def _check_fields(name: str, model: type[BaseSuccessCriterion]) -> None:
    if model.model_config.get("extra") != "forbid":
        raise CriterionRegistryError(
            f"criterion type {name!r}: {model.__name__} must keep extra='forbid', so a misspelled key is refused."
        )
    renamed = [
        key
        for key, info in model.model_fields.items()
        if info.alias or info.validation_alias or info.serialization_alias
    ]
    if renamed or model.model_config.get("alias_generator") is not None:
        named = ", ".join(renamed) or "alias_generator"
        raise CriterionRegistryError(
            f"criterion type {name!r}: {model.__name__} gives a field an alias ({named}); "
            + "a plan is read again by field name."
        )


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


def checkers() -> Mapping[str, AnyChecker]:
    """arch#grading's ``CHECKERS``: every registered type's checker, keyed by type name.

    Derived from :func:`criteria`, so a criterion an entry point added is served exactly as a
    built-in is. A map built from :data:`BUILTIN_ENTRIES` alone would let `plan` accept a vendor
    type the grade could then not check.
    """
    return MappingProxyType({name: entry.checker for name, entry in criteria().items()})


def criteria() -> Mapping[str, CriterionEntry[Any]]:
    """Every registered criterion type, loading the entry points on the first call."""
    if not _loaded:
        load_criteria()
    return _VIEW


def _reset_for_tests() -> None:  # pyright: ignore[reportUnusedFunction] - the test suite is its caller
    """Forget every registration so the next `criteria()` loads again. Tests only."""
    global _loaded
    _CRITERIA.clear()
    install_criterion_models({})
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
