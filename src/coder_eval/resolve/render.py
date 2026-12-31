"""What ``coder-eval plan`` prints: one block per planned replicate, or one line per refusal.

Plain text, no colour: the output is a frozen snapshot in the test suite, and a terminal's
width should not change what a reviewer reads. A host CLI is probed here rather than in
``compile_plan`` because a missing one is a warning, not a refusal; the version gate
is the harness's ``probe(env)``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from coder_eval.env.host import HostCli, host_cli
from coder_eval.grading.judge import judge_model
from coder_eval.harness.registry import registry
from coder_eval.kernel.pricing import is_priced
from coder_eval.resolve.checks import reference_reach_warnings, run_limit_warnings, task_warnings
from coder_eval.resolve.contract import GATED_ROWS, listed_tool
from coder_eval.resolve.material import template_reach_warnings
from coder_eval.resolve.plan import PlanErrors
from coder_eval.resolve.routes import direct_evaluation_calls
from coder_eval.schema.inputs.criteria.judges import LLMJudgeCriterion
from coder_eval.schema.inputs.harness_contract import Enforcement
from coder_eval.schema.inputs.routing import ApiRoute
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import LineageEntry, LineageSource, Plan, TaskPlan


_MAX_VALUE_CHARS = 100
"""How much of one value a block shows. The whole of it is in ``plan.json``."""


def _one_line(value: object) -> str:
    """One field's value on one line, whatever it holds.

    A block is read line by line, so a value that spans lines — a multi-line ``system_prompt``,
    say — would break the block apart and leave its own text where a field is expected.
    """
    text = str(value)
    if "\n" not in text and len(text) <= _MAX_VALUE_CHARS:
        return text
    collapsed = text.replace("\n", "\\n")
    return collapsed if len(collapsed) <= _MAX_VALUE_CHARS else collapsed[: _MAX_VALUE_CHARS - 1] + "…"


def _lineage_suffix(entry: LineageEntry | None) -> str:
    if entry is None:
        return ""
    detail = f": {entry.source_detail}" if entry.source_detail else ""
    return f" [{entry.source}{detail}]"


def _resolved_value(entry: TaskPlan, path: str) -> object:
    """The resolved value at a dotted path, or the lineage's own record of it.

    Reading the task is preferred because it is the value that will run; the lineage entry is
    the fallback for a path the task does not carry (a nested key under a deep field).
    """
    root, _, field = path.partition(".")
    block = getattr(entry.task, root, None) if entry.task is not None else None  # noqa: R13 reason: a dotted lineage path is looked up by name docs/design/architecture.md#resolution-plan
    if block is not None and "." not in field and hasattr(block, field):
        return getattr(block, field)
    lineage = entry.lineage.get(path)
    return lineage.value if lineage is not None else None


def _resolved_lines(entry: TaskPlan) -> list[str]:
    """Every field a layer set, with the layer that set it, sorted by path.

    Every root the merge recorded, not only ``agent``: ``sandbox.driver`` decides where a task
    runs and ``repeats`` decides how many replicates there are, so a block that omitted them
    could not explain itself.

    The lineage decides which fields appear, not ``model_fields_set``: a plan is written to disk
    and read back, and ``model_fields_set`` does not survive that round trip, while the lineage
    is a recorded fact.
    """
    paths = sorted(entry.lineage)
    return [
        f"  {path} = {_one_line(_resolved_value(entry, path))}{_lineage_suffix(entry.lineage.get(path))}"
        for path in paths
    ]


def _contract_line(entry: TaskPlan) -> str:
    """Each gated field as the plan checked it: enforced, unsupported, or never set.

    "Set" is read from the lineage for the same reason :func:`_agent_lines` does, and then from
    the value: an empty tool list restricts nothing, exactly as the contract check decides it.
    """
    contract = entry.harness.contract
    if contract is None or entry.task is None or entry.task.agent is None:
        return "  contract: unknown"
    states = []
    for field, row in GATED_ROWS.items():
        value = _resolved_value(entry, f"agent.{field}")
        if f"agent.{field}" not in entry.lineage or value is None or value == []:
            states.append(f"{field} not set")
        else:
            states.append(f"{field} {getattr(contract, row).value}")
    return "  contract: " + "; ".join(states)


def _harness_line(entry: TaskPlan, probe: Callable[[str], HostCli | None]) -> str:
    kind = entry.harness.kind
    if entry.driver == "docker":
        return f"  harness: {kind} probed at execute"
    harness_cls = registry().get(kind)
    executable = harness_cls.executable if harness_cls is not None else None
    if executable is None:
        return f"  harness: {kind} no host CLI needed"
    found = probe(executable)
    if found is None:
        return f"  harness: {kind} no host CLI (warning)"
    return f"  harness: {kind} {found.path} {found.version or 'version unknown'}"


def _route_name(route: ApiRoute | None) -> str:
    """A route's kind, or ``none``."""
    return route.kind if route is not None else "none"


def _routes_line(entry: TaskPlan) -> str:
    routes = entry.routes
    parts = [
        f"agent {routes.agent.kind if routes.agent else 'none'}",
        f"judge {_route_name(routes.judge)}",
        f"simulator {_route_name(routes.simulator)}",
    ]
    return "  routes: " + "; ".join(parts)


_ROUTE_CONSEQUENCES = {
    "judge": "the judge escalates and the row stays ungraded unless the host that grades has the key",
    "simulator": "the dialog cannot start without the key",
}


def _route_warnings(entry: TaskPlan, *, anthropic_key: bool) -> list[str]:
    """An ``llm_judge`` or simulator route that is direct while the planning host has no key.

    A warning, not a refusal: the host that grades or runs the dialog may have the key; `run`
    refuses it at `admit`.
    """
    if anthropic_key:
        return []
    return [
        f"the {name} resolves to a direct route and this host has no ANTHROPIC_API_KEY: {_ROUTE_CONSEQUENCES[name]}"
        for name in direct_evaluation_calls(entry)
    ]


def _priced(model: str) -> str:
    return "priced" if is_priced(model) else "not priced"


def _evaluator_parts(task: TaskDefinition, judge_route: ApiRoute | None) -> list[str]:
    """One part per distinct ``llm_judge`` model, then one for a model-played user."""
    judges = dict.fromkeys(
        judge_model(c, judge_route) for c in task.success_criteria if isinstance(c, LLMJudgeCriterion) and c.enabled
    )
    parts = [f"judge {model} {_priced(model)}" for model in judges]
    if task.simulated and task.simulation is not None and not task.simulation.scripted:
        parts.append(f"simulator {task.simulation.model} {_priced(task.simulation.model)}")
    return parts


def _pricing_line(entry: TaskPlan) -> str:
    if entry.task is None:
        return "  pricing: unknown"
    model = entry.task.agent.model if entry.task.agent is not None else None
    max_usd = entry.task.run_limits.max_usd if entry.task.run_limits is not None else None
    model_part = f"model {model} {_priced(model)}" if model else "model not set"
    budget_part = f"max_usd {max_usd}" if max_usd is not None else "max_usd: not set"
    return "  pricing: " + "; ".join([model_part, *_evaluator_parts(entry.task, entry.routes.judge), budget_part])


def _dialog_lines(task: TaskDefinition | None) -> list[str]:
    """The turn cap and the token budget of a simulated task's dialog; no line for another task."""
    if task is None or not task.simulated or task.simulation is None:
        return []
    budget = task.simulation.max_total_tokens
    tokens = f"{budget} uncached tokens" if budget is not None else "no token budget"
    return [f"  dialog: at most {task.simulation.turn_limit} turn(s); {tokens}"]


def _plugin_lines(entry: TaskPlan) -> list[str]:
    staged = entry.staged_plugins
    if staged is None:
        return ["  plugins: none"]
    sources = ", ".join(staged.sources)
    lines = [f"  plugins: {len(staged.skills_offered)} skill(s) from {sources}"]
    lines += [f"    skill {name} {staged.digests.get(name, 'no digest')}" for name in sorted(staged.skills_offered)]
    return lines


def _image_line(entry: TaskPlan) -> str:
    if entry.image is None:
        return f"  image: none ({entry.driver})"
    return f"  image: {entry.image.name} {entry.image.digest or 'digest unknown'}"


def ignored_warnings(entry: TaskPlan) -> tuple[str, ...]:
    """One warning line per input the plan ignored for this replicate; the only builder of the text."""
    return tuple(
        f"{i.path} ignored{f' (set by {i.layer})' if i.layer else ''}: {i.reason} Pass --strict to refuse it."
        for i in entry.ignored
    )


INHERITED_RESTRICTION_LAYERS: frozenset[LineageSource] = frozenset({"default", "experiment-defaults"})
"""The layers that rank below the task: a tool list from one of them is not a choice made for this task.

``task``, ``variant`` and ``cli`` are deliberate choices; ``mutation`` only rewrites ``initial_prompt``."""


def reach_warnings(entry: TaskPlan) -> tuple[str, ...]:
    """`reference_reach_warnings` and `template_reach_warnings` for an entry with a task and a task
    directory on this host."""
    if entry.task is None or entry.task_dir is None:
        return ()
    return (
        *reference_reach_warnings(entry.task, task_dir=entry.task_dir),
        *template_reach_warnings(entry.task, task_dir=entry.task_dir),
    )


def task_labelled(entries: Iterable[TaskPlan], warnings_of: Callable[[TaskPlan], tuple[str, ...]]) -> tuple[str, ...]:
    """Each distinct ``<task_id>: <warning>`` that ``warnings_of`` gives for ``entries``, in their order."""
    return tuple(dict.fromkeys(f"{entry.key.task_id}: {w}" for entry in entries for w in warnings_of(entry)))


def restriction_warnings(entry: TaskPlan) -> tuple[str, ...]:
    """One warning when an inherited ``agent.allowed_tools`` restricts the tools the harness offers."""
    contract = entry.harness.contract
    lineage = entry.lineage.get("agent.allowed_tools")
    if entry.task is None or contract is None or lineage is None or contract.allowed_tools is not Enforcement.ENFORCED:
        return ()
    if lineage.source not in INHERITED_RESTRICTION_LAYERS:
        return ()
    value = _resolved_value(entry, "agent.allowed_tools")
    listed = value if isinstance(value, list) else []
    names = sorted({tool for name in listed if (tool := listed_tool(str(name))) is not None})
    if not names:
        return ()
    return (
        f"agent.allowed_tools (set by {lineage.source}) restricts the {entry.harness.kind} agent to "
        + f"{len(names)} built-in tool(s): {', '.join(names)}; with no list the harness offers its own set. "
        + "Remove the list, or set it on the task to keep the restriction.",
    )


def _task_block(entry: TaskPlan, *, anthropic_key: bool, probe: Callable[[str], HostCli | None]) -> list[str]:
    key = entry.key
    lines = [key.label]
    lines += _resolved_lines(entry)
    lines.append(_contract_line(entry))
    lines.append(_harness_line(entry, probe))
    lines.append(_routes_line(entry))
    lines.append(_pricing_line(entry))
    lines += _dialog_lines(entry.task)
    lines += _plugin_lines(entry)
    lines.append(_image_line(entry))
    lines.append(f"  template digest: {entry.template_digest or 'none'}")
    task = entry.task
    warnings = (*run_limit_warnings(task), *task_warnings(task)) if task is not None else ()
    lines += [
        f"  warning: {warning}"
        for warning in (
            *warnings,
            *reach_warnings(entry),
            *_route_warnings(entry, anthropic_key=anthropic_key),
            *restriction_warnings(entry),
            *ignored_warnings(entry),
        )
    ]
    return lines


def render_plan(
    plan: Plan | PlanErrors, *, anthropic_key: bool = False, probe: Callable[[str], HostCli | None] = host_cli
) -> str:
    """The plan as a reviewer reads it, or the refusals that stopped it.

    Args:
        plan: What ``compile_plan`` returned.
        anthropic_key: Whether the planning host has ``ANTHROPIC_API_KEY``; without it a direct
            judge or simulator route is warned about.
        probe: How to find a harness's host CLI; the default asks this machine.

    Returns:
        The rendering, ending in one summary line.
    """
    if isinstance(plan, PlanErrors):
        lines = [error.line for error in plan.errors]
        files = len({error.task_file for error in plan.errors if error.task_file})
        where = f" in {files} task file(s)" if files else ""
        lines.append(f"plan refused: {len(plan.errors)} error(s){where}; nothing was planned")
        return "\n".join(lines)

    lines = []
    for entry in plan.tasks:
        lines += _task_block(entry, anthropic_key=anthropic_key, probe=probe)
    lines += [f"skipped: {skipped.path} — {skipped.reason}" for skipped in plan.skipped]
    lines.append(f"{len(plan.tasks)} replicate(s) planned, {len(plan.skipped)} skipped, 0 error(s)")
    return "\n".join(lines)
