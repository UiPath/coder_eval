"""The detached-grading consent gate: what grading a stored plan would make this host do.

A run directory is a shareable artifact, so its recorded plan is untrusted input. `recorded_commands`
lists every criterion whose entry is not read-only, each `env_packages` install the grade repeats,
the host material it copies in and the container it launches; `check_recorded_commands` refuses
them unless allowed. `check_recorded_route` refuses a recorded LiteLLM judge route that could choose
the host this host's credentials go to, whatever the consent. `check_recorded_task` refuses a
recorded task that reads `$TASK_DIR`, as `plan` refuses it.
"""

from __future__ import annotations

import logging
from pathlib import Path

from coder_eval.env.host import host_inside
from coder_eval.env.registry import builder_steps
from coder_eval.env.steps import declared_trees
from coder_eval.env.workspace import require_task
from coder_eval.grading.judge import judge_model
from coder_eval.grading.registry import criteria
from coder_eval.pipeline.grade import grade_material
from coder_eval.pipeline.run_layout import PLAN_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.resolve.checks import validate_no_task_dir
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.schema.inputs.criteria import (
    AgentJudgeCriterion,
    BaseSuccessCriterion,
    LLMJudgeCriterion,
    RunCommandCriterion,
)
from coder_eval.schema.inputs.routing import (
    RECORDED_ROUTE_PARAMS,
    ApiRoute,
    LiteLLMRoute,
    host_in_model,
    unrecorded_params,
)
from coder_eval.schema.records.plan import TaskPlan, plan_digest


logger = logging.getLogger(__name__)


class DetachedGradeError(RuntimeError):
    """A detached grade that cannot run, and why. Refused before any environment starts."""


class RecordedCommandsRefusedError(DetachedGradeError):
    """The stored plan would run shell commands on this host, and nobody allowed it."""


class RecordedRouteRefusedError(DetachedGradeError):
    """The stored plan's judge route chooses the host that gets this host's credentials.

    Refused whatever the consent flag.
    """


def recorded_commands(
    task_plan: TaskPlan, *, workspace: Path, image: str | None = None, trusted_root: Path | None = None
) -> list[str]:
    """What grading this entry over ``workspace`` would make this host do that the operator did not write.

    One line per criterion whose entry is not ``read_only``, or whose type no installed entry
    serves — a ``run_command`` by its command, an agent judge by its prompt and its whole
    ``agent:`` block (the tools, and a hook that runs a command), an LLM judge by
    what it spends, any other type by name — one per ``env_packages`` install the grade will repeat because
    ``workspace`` lost its tree, one for a reference outside ``trusted_root`` that the grade would
    copy in, and, for a container grade, the container launch with its image, mounts and
    network. With ``mock_path_dirs`` declared, each registered workspace step is listed: it runs
    with ``workspace`` mocks on its PATH.

    The gate reads the host view of ``workspace``: a tree is there when its path exists.
    """
    task = require_task(task_plan)
    lines = [
        _criterion_line(criterion, task_plan.routes.judge)
        for criterion in task.success_criteria
        if not _read_only(criterion)
    ]
    lines.extend(
        f"install env_packages {' '.join(packages)} into {tree} (the graded workspace {workspace} has none)"
        for tree, packages in declared_trees(task.sandbox).items()
        if workspace.is_dir() and not (workspace / tree).exists()
    )
    mocks = task.sandbox.mock_path_dirs or ()
    if mocks:
        lines.extend(
            f"<workspace step {step.__name__}: runs with {', '.join(mocks)} of {workspace} on its PATH>"
            for step in builder_steps()
        )
    reference = grade_material(task_plan).reference_dir
    if reference is not None and (trusted_root is None or not host_inside(reference, trusted_root)):
        lines.append(f"<copies {reference} from this host into the grade>")
    if image is not None:
        docker = task.sandbox.docker
        mounts = "".join(f" -v {mount}" for mount in docker.extra_mounts or ())
        lines.append(f"docker run --network {docker.network}{mounts} {image} (the grade runs inside it)")
    return lines


def _read_only(criterion: BaseSuccessCriterion) -> bool:
    entry = criteria().get(criterion.type)
    return entry is not None and entry.read_only


def _criterion_line(criterion: BaseSuccessCriterion, route: ApiRoute | None) -> str:
    """The disclosure for one criterion, in 0.12.7's words where it had them."""
    if isinstance(criterion, RunCommandCriterion):
        return criterion.command
    if isinstance(criterion, AgentJudgeCriterion):
        agent = criterion.agent.model_dump(mode="json", exclude_none=True)
        return (
            f"<{criterion.type}: spawns a tool-using agent — {criterion.description!r}, "
            + f"with prompt {criterion.prompt!r} and agent {agent!r}>"
        )
    if isinstance(criterion, LLMJudgeCriterion):
        return f"<llm_judge: sends artifacts to {judge_model(criterion, route)} on your credentials{_overrides(route)}>"
    return f"<{criterion.type}: runs beyond the read-only checks — {criterion.description}>"


def _overrides(route: ApiRoute | None) -> str:
    """What a LiteLLM route chooses beyond the model: its other kwargs by name and the variables it reads.

    No value is printed: a detached `evaluate` refused a recorded host before this line,
    and a `resume` route is the operator's own compile.
    """
    if not isinstance(route, LiteLLMRoute) or not (route.params or route.env_params):
        return ""
    params = route.params or {}
    return f", with params {sorted(params)} and the values of {sorted((route.env_params or {}).values())}"


def check_recorded_route(store: RunStore, task_plan: TaskPlan) -> None:
    """Refuse a stored LiteLLM judge route whose ``params`` go beyond :data:`RECORDED_ROUTE_PARAMS`,
    or whose ``model`` or ``small_model`` may name a host.

    Raises:
        RecordedRouteRefusedError: the route sets a key outside the allow-list, or a model id may
            name a host (`host_in_model`).
    """
    route = task_plan.routes.judge
    if not isinstance(route, LiteLLMRoute):
        return
    if (field := host_in_model(route)) is not None:
        raise RecordedRouteRefusedError(
            f"The judge route recorded in {store.run_dir / PLAN_JSON} names a host in its {field}; the host "
            + "a judge sends this host's credentials to must come from this host. Pass the task file "
            + "explicitly: coder-eval evaluate <task.yaml> <run_dir>"
        )
    refused = unrecorded_params(route.params)
    if refused:
        raise RecordedRouteRefusedError(
            f"The judge route recorded in {store.run_dir / PLAN_JSON} sets LiteLLM params {refused}; a "
            + f"recorded route may keep only {sorted(RECORDED_ROUTE_PARAMS)}, because the host a judge sends "
            + "this host's credentials to must come from this host. Pass the task file explicitly: "
            + "coder-eval evaluate <task.yaml> <run_dir>"
        )


def check_recorded_task(store: RunStore, task_plan: TaskPlan) -> None:
    """Refuse a stored task that reads ``$TASK_DIR``, as `plan` does (`validate_no_task_dir`).

    A stored plan is not compiled again, and a migrated 0.12.7 plan can name the variable.

    Raises:
        DetachedGradeError: the task reads ``$TASK_DIR``; the message names the field and the fix.
    """
    try:
        validate_no_task_dir(require_task(task_plan))
    except TaskResolutionError as exc:
        raise DetachedGradeError(
            f"The task recorded in {store.run_dir / PLAN_JSON} cannot be graded: {exc}. Pass the edited task file "
            + "explicitly: coder-eval evaluate <task.yaml> <run_dir>"
        ) from exc


def check_recorded_commands(
    store: RunStore, task_plan: TaskPlan, *, workspace: Path, allowed: bool, image: str | None = None
) -> None:
    """Refuse what the stored plan would do over ``workspace`` unless ``allowed``; warn when allowed.

    Host material under the working directory is the operator's own checkout and is not listed.

    Raises:
        RecordedCommandsRefusedError: the list is not empty and ``allowed`` is false.
    """
    commands = recorded_commands(task_plan, workspace=workspace, image=image, trusted_root=Path.cwd())
    if not commands:
        return
    rendered = "; ".join(commands)
    digest = plan_digest(store.read_plan())
    if not allowed:
        raise RecordedCommandsRefusedError(
            f"The config recorded in {store.run_dir / PLAN_JSON} (plan {digest[:12]}) would run {len(commands)} "
            + f"shell command(s) on this host with your environment: {rendered}\n"
            + "A run directory is a shareable artifact, so its recorded config is untrusted input. "
            + "Re-run with --allow-recorded-commands to accept them, or pass the task file "
            + "explicitly: coder-eval evaluate <task.yaml> <run_dir>"
        )
    logger.warning(
        "Grading %s runs %d shell command(s) taken from that run's own recorded config: %s",
        store.run_dir,
        len(commands),
        rendered,
    )
