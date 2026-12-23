"""Reject, at ``plan``, any agent field or run limit the task's harness cannot honour with its meaning.

Outside ``--strict``, ``drop_unhonoured_fields`` removes the classes that lenient mode ignores instead.

arch#rule-honored-one-meaning: a setting is either enforced on the harness with its documented meaning, or refused
here. Nothing is silently mapped onto a near-equivalent.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Sequence
from typing import Self

from coder_eval.harness.base import Harness
from coder_eval.harness.registry import registry
from coder_eval.kernel.pricing import is_priced
from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES, PERMISSION_RULE, PermissionMode
from coder_eval.schema.inputs.harness_contract import Enforcement, HarnessContract, ToolNameMap
from coder_eval.schema.inputs.routing import ApiRoute, LiteLLMRoute
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import IgnoredInput
from coder_eval.schema.settings import HarnessSettings


RESOLUTION_FAILURES: tuple[type[Exception], ...] = (OSError, ValueError)
"""What makes one task x variant a refusal rather than a traceback.

Every refusal subclasses one of the two: ``TaskResolutionError``, ``MergeError``,
``OverrideError`` and pydantic's ``ValidationError`` are ``ValueError``s, and a file a check
reads may be missing or unreadable (``OSError``).
"""


class TaskResolutionError(ValueError):
    """A hard configuration error found at resolution; never demoted to a skipped task.

    ``path`` names the offending dotted field when the check knows it, so the plan can report
    which layer set the value. ``errors`` holds each refusal when one error stands for several;
    it is empty for a single refusal.
    """

    def __init__(self, message: str, *, path: str | None = None, errors: tuple[Exception, ...] = ()) -> None:
        super().__init__(message)
        self.path = path
        self.errors = errors

    @classmethod
    def every[E: Exception](cls, errors: Sequence[E]) -> E | Self:
        """One error for a non-empty list: the error itself, or all of them joined with "; "."""
        if len(errors) == 1:
            return errors[0]
        path = getattr(errors[0], "path", None)
        return cls(
            "; ".join(str(e) for e in errors), path=path if isinstance(path, str) else None, errors=tuple(errors)
        )


class TaskDefinitionError(TaskResolutionError):
    """A task the run cannot honour, not a file it could not read.

    The document is not a task mapping, or it parsed and failed its own schema, or it names a
    file it needs and does not have.
    """


class HarnessContractError(TaskResolutionError):
    """The agent config sets a field its harness declares unsupported, or names no known kind.

    ``errors`` holds each violation when the contract check found more than one.
    """


_MCP_NAME = re.compile(r"mcp__[^\W_](?:[^_\s]|_(?!_))*(?:__[^\W_]\S*)?")
"""``mcp__<server>`` (every tool of a server) or ``mcp__<server>__<tool>``: neither part is empty,
and the server name holds no ``__``."""

GATED_ROWS: dict[str, str] = {
    "system_prompt": "system_prompt",
    "plugins": "plugin_skills",
    "permission_mode": "permission_mode",
    "allowed_tools": "allowed_tools",
    "disallowed_tools": "disallowed_tools",
}
"""Agent field -> the contract row that gates it. The renderer reads the same table."""

MODEL_TURN_LIMITS: tuple[str, ...] = ("max_turns", "expected_turns")


def registration_for(kind: str | None, *, requirement: str) -> type[Harness]:
    """The registered harness class for one resolved agent kind.

    Args:
        kind: The resolved ``agent.type``, or ``None`` when no layer set one.
        requirement: What needs the harness; it opens each error message.

    Raises:
        HarnessContractError: there is no kind, or it names no registered harness.
    """
    if kind is None:
        raise HarnessContractError(
            f"{requirement} requires an agent block with a registered type; this task resolves without one.",
            path="agent.type",
        )
    harness_cls = registry().get(kind)
    if harness_cls is None:
        raise HarnessContractError(
            f"{requirement} requires a registered agent type; {kind!r} is not registered "
            + f"(registered kinds: {sorted(registry())}; is the providing plugin installed?).",
            path="agent.type",
        )
    return harness_cls


def validate_harness_contract(
    task: TaskDefinition, *, harness_cls: type[Harness] | None, contract: HarnessContract | None
) -> None:
    """Refuse agent config the task's harness cannot honour with its documented meaning.

    Six checks, in order: a gated field set on a harness whose contract marks it unsupported; a
    ``permission_mode`` value outside the contract's set; a tool name outside the canonical
    vocabulary; an allowlist entry the harness's tool map declares ungranted; a model-turn run limit
    on a harness that reports no per-response boundary; and ``simulation.enabled`` on a harness that
    cannot resume its own session. A field counts as set when a layer wrote it with a value that is
    neither ``None`` nor an empty tool list. A task with no agent type returns silently — the layer-5 guard reports
    that. Every check returns its violations rather than raising, so one pass reports them all.
    ``contract`` is the task's resolved contract (`resolved_contract`); the tool map is the class's. An
    unregistered kind (``harness_cls`` and ``contract`` are ``None``) also returns silently: the plan's
    registration check reports that.

    Raises:
        HarnessContractError: every violation, in check order (its ``errors`` lists them when
            there is more than one).
    """
    if task.agent is None or task.agent.type is None:
        return
    kind = str(task.agent.type)
    if harness_cls is None or contract is None:
        return
    set_fields = [field for field in GATED_ROWS if _is_set(task.agent, field)]
    violations = _unhonoured_violations(task.agent, contract, kind, set_fields)
    tool_names = harness_cls.tool_names
    for field in ("allowed_tools", "disallowed_tools"):
        if field in set_fields and tool_names is not None and getattr(contract, field) is Enforcement.ENFORCED:
            violations += tool_name_violations(field, getattr(task.agent, field), tool_names, kind)
    violations += _ungranted_violations(task.agent, contract, tool_names, kind)
    violations += _model_turn_limit_violations(task, contract, kind)
    violations += _simulation_violations(task, contract, kind)
    if violations:
        raise HarnessContractError.every(violations)


def drop_unhonoured_fields(
    task: TaskDefinition, *, harness_cls: type[Harness] | None, contract: HarnessContract | None
) -> tuple[TaskDefinition, list[IgnoredInput]]:
    """The task without the inputs its harness cannot honour, and one ``IgnoredInput`` per drop.

    The inputs are the classes that lenient mode ignores: a gated field on an unsupported row, a
    ``permission_mode`` value outside an enforced row's modes, an ungranted allowlist entry when the
    allowlist keeps another entry (an empty one would restrict nothing), and a model-turn run limit
    on a harness that counts no model turns; agent fields come first, then limits. Every other contract
    violation stays for ``validate_harness_contract`` to refuse. Each ``IgnoredInput`` has no
    ``layer``: the plan knows the lineage. The rows are those of ``contract``, the task's resolved
    contract. A task with no agent type, an unregistered one (``harness_cls`` and ``contract`` are
    ``None``; the plan's registration check refuses it), or nothing to drop is returned as it is.
    """
    agent = task.agent
    if agent is None or agent.type is None or harness_cls is None or contract is None:
        return task, []
    kind = str(agent.type)
    set_fields = [field for field in GATED_ROWS if _is_set(agent, field)]
    values = agent.model_dump(mode="json")
    ignored = [
        IgnoredInput(path=v.path, value=values.get(v.path.removeprefix("agent.")), reason=str(v))
        for v in _unhonoured_violations(agent, contract, kind, set_fields)
        if v.path is not None
    ]
    names = {i.path.removeprefix("agent.") for i in ignored}
    agent_update: dict[str, object] = {}
    ungranted = _ungranted_violations(agent, contract, harness_cls.tool_names, kind)
    entries = _ungranted_entries(agent, harness_cls.tool_names)
    kept_tools = [entry for entry in agent.allowed_tools or [] if entry not in entries]
    if ungranted and kept_tools:
        ignored += [
            IgnoredInput(path=f"agent.allowed_tools.{entry}", value=entry, reason=str(ungranted[0]))
            for entry in entries
        ]
        agent_update["allowed_tools"] = kept_tools
    limits = task.run_limits
    turn_limits = _model_turn_limit_violations(task, contract, kind)
    ignored += [
        IgnoredInput(path=v.path, value=getattr(limits, v.path.removeprefix("run_limits.")), reason=str(v))
        for v in turn_limits
        if v.path is not None
    ]
    if not ignored:
        return task, []
    update: dict[str, object] = {}
    if names or agent_update:
        dump = agent.model_dump(exclude_unset=True, exclude=names) | agent_update
        update["agent"] = type(agent).model_validate(dump)
    if turn_limits and limits is not None:
        dropped = {v.path.removeprefix("run_limits.") for v in turn_limits if v.path is not None}
        update["run_limits"] = type(limits).model_validate(limits.model_dump(exclude_unset=True, exclude=dropped))
    return task.model_copy(update=update), ignored


def _ungranted_entries(agent: BaseAgentConfig, tool_names: ToolNameMap | None) -> list[str]:
    """The ``allowed_tools`` entries the harness cannot grant, each once, in list order; bare names only.

    A permission rule such as ``Agent(x)`` is not one: on a harness whose native name for the tool
    is not the canonical one, the tool-name check refuses it, and a drop must not hide that refusal.
    """
    if tool_names is None:
        return []
    return list(dict.fromkeys(entry for entry in agent.allowed_tools or [] if entry in tool_names.ungranted))


def _ungranted_violations(
    agent: BaseAgentConfig, contract: HarnessContract, tool_names: ToolNameMap | None, kind: str
) -> list[HarnessContractError]:
    if not _is_set(agent, "allowed_tools") or contract.allowed_tools is not Enforcement.ENFORCED:
        return []
    entries = _ungranted_entries(agent, tool_names)
    if not entries:
        return []
    return [
        HarnessContractError(
            f"agent.allowed_tools names {entries} that the {kind!r} harness cannot grant: no tool "
            + "restriction holds what they do (see docs/agents/HARNESS_PARITY.md). Remove them, or move "
            + "them under by_type.<kind> for a harness that grants them.",
            path="agent.allowed_tools",
        )
    ]


def _unhonoured_violations(
    agent: BaseAgentConfig, contract: HarnessContract, kind: str, set_fields: list[str]
) -> list[HarnessContractError]:
    """A gated field on an unsupported row, and a ``permission_mode`` value outside an enforced
    row's modes: the two agent-field classes lenient mode drops.
    """
    violations = _unsupported_field_violations(set_fields, contract, kind)
    mode = agent.permission_mode
    if "permission_mode" in set_fields and mode is not None and contract.permission_mode is Enforcement.ENFORCED:
        violations += _permission_value_violations(mode, contract.permission_modes or frozenset(), kind)
    return violations


def _unsupported_field_violations(
    set_fields: list[str], contract: HarnessContract, kind: str
) -> list[HarnessContractError]:
    violations: list[HarnessContractError] = []
    for field in set_fields:
        row = GATED_ROWS[field]
        if getattr(contract, row) is Enforcement.UNSUPPORTED:
            honoring = honoring_kinds(lambda c, row=row: getattr(c, row) is Enforcement.ENFORCED)
            violations.append(
                HarnessContractError(
                    f"agent.{field} is set but the {kind!r} harness does not support it "
                    + "(see docs/agents/HARNESS_PARITY.md). Remove the field, or move it under by_type.<kind> "
                    + f"in the experiment for a harness that honors it ({honoring}).",
                    path=f"agent.{field}",
                )
            )
    return violations


def _model_turn_limit_violations(
    task: TaskDefinition, contract: HarnessContract, kind: str
) -> list[HarnessContractError]:
    limits = task.run_limits
    if limits is None or contract.counts_model_turns:
        return []
    return [
        HarnessContractError(
            f"run_limits.{field} is set but the {kind!r} harness reports no per-response turn boundary "
            + f"(usage_granularity={contract.usage_granularity.value}; see docs/agents/HARNESS_PARITY.md). "
            + "Remove the field, or set it only in a variant for a harness that counts model turns "
            + f"({honoring_kinds(lambda c: c.counts_model_turns)}).",
            path=f"run_limits.{field}",
        )
        for field in MODEL_TURN_LIMITS
        if getattr(limits, field) is not None
    ]


def validate_budget_priced(
    task: TaskDefinition,
    *,
    harness_cls: type[Harness],
    contract: HarnessContract,
    route: ApiRoute | None,
    harness_settings: HarnessSettings | None,
) -> None:
    """Refuse a ``max_usd`` that no rate prices: on a harness whose resolved ``contract`` reports no cost,
    and on a LiteLLM route, where the run prices every harness by the rate card. The model is the one the
    launch pins (`Harness.effective_model`), so a kind's default model counts.

    Raises:
        HarnessContractError: ``run_limits.max_usd`` is set and that model is unset or unpriced.
    """
    if task.run_limits is None or task.run_limits.max_usd is None or task.agent is None:
        return
    gateway = isinstance(route, LiteLLMRoute)
    if contract.reports_cost and not gateway:
        return
    model = harness_cls.effective_model(task.agent, route, harness_settings)
    if model and is_priced(model):
        return
    kind = harness_cls.kind
    subject = (
        f"the run's model {model!r} has no rate in coder_eval.pricing"
        if model
        else "agent.model is not set and the harness names no default model"
    )
    unpriced = (
        f"the {kind!r} harness's own cost is not used on a LiteLLM gateway route"
        if gateway
        else f"the {kind!r} harness does not report its own cost"
    )
    exempt = "" if gateway else f" Harnesses that report their own cost: {honoring_kinds(lambda c: c.reports_cost)}."
    raise HarnessContractError(
        f"run_limits.max_usd is set but {unpriced} and {subject}, so the budget cannot be priced. "
        + f"Pin a priced agent.model, register a rate with register_pricing, or remove max_usd.{exempt}",
        path="run_limits.max_usd",
    )


def _simulation_violations(task: TaskDefinition, contract: HarnessContract, kind: str) -> list[HarnessContractError]:
    """A dialog is one process per turn, so a harness that cannot resume forgets every answer.

    Refused here rather than at the first turn: the second turn would run with a fresh
    conversation, the agent would answer the simulated user with no memory of its own reply,
    and the record would look like a dialog.
    """
    if not task.simulated or contract.session_resume:
        return []
    return [
        HarnessContractError(
            f"simulation.enabled is true but the {kind!r} harness cannot resume its own session "
            + "(session_resume: no in docs/agents/HARNESS_PARITY.md), so every dialog turn would start a new "
            + "conversation. Disable simulation, or run the task on a harness that resumes "
            + f"({honoring_kinds(lambda c: c.session_resume)}).",
            path="simulation.enabled",
        )
    ]


def _is_set(agent: BaseAgentConfig, field: str) -> bool:
    """A layer wrote the field with a value that means something.

    An empty tool list restricts nothing, so it does not count as set.
    """
    value = getattr(agent, field)
    return field in agent.model_fields_set and value is not None and value != []


def honoring_kinds(honors: Callable[[HarnessContract], bool]) -> str:
    """The kinds that honour a row, sorted — an error message must not depend on map order."""
    return ", ".join(sorted(kind for kind, cls in registry().items() if honors(cls.contract))) or "none"


def _permission_value_violations(
    value: PermissionMode, honored: frozenset[PermissionMode], kind: str
) -> list[HarnessContractError]:
    if value in honored:
        return []
    return [
        HarnessContractError(
            f"agent.permission_mode={str(value)!r} has no documented meaning on the {kind!r} harness, which "
            + f"honors {sorted(str(m) for m in honored)} (see docs/agents/HARNESS_PARITY.md). Use one of those, "
            + "or move the value under by_type.<kind> for a harness that honors it "
            + f"({honoring_kinds(lambda c: value in (c.permission_modes or frozenset()))}).",
            path="agent.permission_mode",
        )
    ]


def listed_tool(name: str) -> str | None:
    """The tool a list entry names: ``Bash(git:*)`` -> ``Bash``; ``None`` for an MCP name."""
    if _MCP_NAME.fullmatch(name):
        return None
    rule = PERMISSION_RULE.fullmatch(name)
    return rule["tool"] if rule else name


def tool_name_violations(
    field: str, names: list[str], tool_names: ToolNameMap, kind: str, *, at: str = "agent"
) -> list[HarnessContractError]:
    """One refusal naming every entry of ``<at>.<field>`` that ``kind`` cannot address, or none."""

    def accepted(name: str) -> bool:
        tool = listed_tool(name)
        if tool is None:
            return tool_names.mcp_names
        # A permission rule reaches only a harness that speaks canonical names natively.
        base = tool if tool == name or tool_names.names.get(tool) == (tool,) else name
        return base in CANONICAL_TOOL_NAMES

    unknown = sorted(name for name in set(names) if not accepted(name))
    if not unknown:
        return []
    hints = {name: difflib.get_close_matches(name, CANONICAL_TOOL_NAMES, n=1) for name in unknown}
    did_you_mean = "; ".join(f"{name!r} -> did you mean {hint[0]!r}?" for name, hint in hints.items() if hint)
    return [
        HarnessContractError(
            f"{at}.{field} names unknown tool(s) {unknown} for the {kind!r} harness. Accepted names: "
            + f"{sorted(CANONICAL_TOOL_NAMES)} (see docs/agents/HARNESS_PARITY.md)."
            + (f" {did_you_mean}" if did_you_mean else ""),
            path=f"{at}.{field}",
        )
    ]
