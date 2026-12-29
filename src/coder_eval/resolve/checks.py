"""The plan-time checks of a fully merged task, run once by `validate_resolved_task`.

Three groups, in order: what the task itself asks for (the driver's host, checkers, judges,
early stop, the harness contract, plugins); the host files it names (extra mounts, `json_check`
schemas, `reference_comparison` files, between-turn material) and the refused `$TASK_DIR`; and
what the harness it resolves to needs (registration, routes, the priced budget, preflight). The
warnings `plan` prints are here too.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from coder_eval.env import host
from coder_eval.env.docker_args import validate_extra_mount
from coder_eval.grading.checkers import CheckerMisuseError
from coder_eval.grading.json_check import HostSchemaError, load_host_schema
from coder_eval.grading.judge_context import check_host_files, iter_reference_files
from coder_eval.grading.reference import ReferenceFileError, read_reference_file
from coder_eval.grading.registry import servable_types
from coder_eval.harness.base import Harness
from coder_eval.resolve.contract import (
    RESOLUTION_FAILURES,
    HarnessContractError,
    TaskResolutionError,
    honoring_kinds,
    registration_for,
    tool_name_violations,
    validate_budget_priced,
    validate_harness_contract,
)
from coder_eval.resolve.material import grading_paths, overlaps, validate_build_and_template_sources
from coder_eval.resolve.plugins import PluginReads, validate_plugins
from coder_eval.resolve.routes import route_for_task, validate_judge_temperature, validate_simulator_effort
from coder_eval.schema.inputs.container_paths import (
    REFERENCE_DIR_TOKEN,
    REFERENCE_DIR_VAR,
    TASK_DIR_TOKEN,
    command_uses_token,
    path_uses_token,
    resolve_host_path,
)
from coder_eval.schema.inputs.criteria import (
    AgentJudgeCriterion,
    CliCalledCriterion,
    CommandExecutedCriterion,
    JsonCheckCriterion,
    LLMJudgeCriterion,
    ReferenceComparisonCriterion,
)
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.inputs.dataset import Dataset
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import Routes
from coder_eval.schema.settings import HarnessSettings, Settings


SENSITIVE_HOME_PATHS = (".ssh", ".aws", ".gnupg", ".config/gh", ".kube", ".docker/run/docker.sock")
"""Under the host HOME: credentials a mount would hand the agent (0.12.7's list), and Docker
Desktop's socket on macOS."""

SENSITIVE_HOST_PATHS = ("/etc", "/var/run/docker.sock", "/run/docker.sock")
"""The host's configuration, and the docker socket, which is root on the host."""

JSON_SCHEMA_IN_WORKSPACE_WARNING = (
    "success_criteria[{index}] json_check reads json_schema {path!r} from the workspace, which the agent "
    + f"can rewrite; start it with {REFERENCE_DIR_TOKEN}/ to read it from the task's reference"
)

TASK_DIR_NOT_STAGED = (
    f"{TASK_DIR_TOKEN} is not staged; put the file in the task's reference and use {REFERENCE_DIR_TOKEN}"
)

INEFFECTIVE_TASK_TIMEOUT_WARNING = (
    "A larger task_timeout cannot extend the agent's single iteration; the agent budget is turn_timeout."
)


def validate_resolved_task(
    task: TaskDefinition,
    *,
    task_dir: Path,
    environ: Mapping[str, str],
    settings: Settings,
    harness_cls: type[Harness] | None,
    contract: HarnessContract | None,
    harness_settings: Mapping[str, HarnessSettings] = MappingProxyType({}),
    dataset: Dataset | None = None,
    plugin_reads: PluginReads | None = None,
    checked_references: set[Path] | None = None,
    for_this_host: bool = True,
) -> tuple[type[Harness], Routes]:
    """Every plan-time refusal, each check run once in this order, and what the last ones resolve.

    The order: the driver's host (only with ``for_this_host``, a plan that runs on this host),
    checkers, judge kinds, judge route, `cli_called` recorders, the scripted user,
    early stop, task-level `agent.ignore_patterns`, harness contract, plugins, extra mounts, build context and
    template sources,
    `$TASK_DIR` readers, host `json_check` schemas, `reference_comparison` files, between-turn material, the
    harness registration, the routes, the judge temperature, the
    priced budget and the harness `preflight`. Every check runs and each reports its
    first problem. The registration is the one place an unset or unregistered kind is refused;
    without a class, the priced budget and `preflight` do not run, and without routes the judge
    temperature and the priced budget do not run. `preflight` runs only on a task
    the harness contract accepts, because a harness may read its config as valid. ``harness_cls``
    is the registered class of the task's kind, or ``None``, for the early-stop and contract checks;
    ``contract`` is its resolved contract (`resolved_contract`), ``None`` exactly when ``harness_cls`` is.
    ``dataset`` is the file's own dataset (expansion clears the task's); ``plugin_reads`` is the
    compile's memo of the plugin trees, else read afresh, and ``checked_references`` that of
    `validate_reference_files`.

    Returns:
        The task's harness class and its routes.

    Raises:
        TaskResolutionError: several checks failed; its ``errors`` lists their refusals in order.
        OSError | ValueError: one check failed (`RESOLUTION_FAILURES`); its own refusal, as raised.
    """
    errors: list[Exception] = []
    if for_this_host:
        _collect(errors, validate_driver_host, task)
    _collect(errors, validate_checkers, task)
    _collect(errors, validate_judge_kinds, task)
    _collect(errors, validate_judge_route, task)
    _collect(errors, validate_cli_called, task)
    _collect(errors, validate_scripted_user, task)
    _collect(errors, validate_simulator_effort, task)
    _collect(errors, validate_early_stop, task, contract=contract)
    _collect(errors, validate_agent_ignore_patterns, task)
    refused_before_contract = len(errors)
    _collect(errors, validate_harness_contract, task, harness_cls=harness_cls, contract=contract)
    contract_held = len(errors) == refused_before_contract
    _collect(
        errors, validate_plugins, task, environ=environ, reads=PluginReads() if plugin_reads is None else plugin_reads
    )
    _collect(errors, validate_mount_sources, task, task_dir=task_dir, environ=environ, dataset=dataset)
    _collect(errors, validate_build_and_template_sources, task, task_dir=task_dir, dataset=dataset)
    _collect(errors, validate_no_task_dir, task)
    _collect(errors, validate_host_json_schemas, task, task_dir=task_dir)
    _collect(errors, validate_reference_files, task, task_dir=task_dir, checked=checked_references)
    _collect(errors, validate_between_turn_material, task, task_dir=task_dir)
    registered = _collect(errors, registration_for, _kind(task) or None, requirement="The plan")
    routes = _collect(
        errors,
        route_for_task,
        task,
        settings,
        honours_route=contract is None or contract.honours_route,
    )
    if routes is not None:
        _collect(errors, validate_judge_temperature, task, route=routes.judge)
    if registered is not None and contract is not None and routes is not None:
        _collect(
            errors,
            validate_budget_priced,
            task,
            harness_cls=registered,
            contract=contract,
            route=routes.agent,
            harness_settings=harness_settings.get(_kind(task)),
        )
    if registered is not None and contract_held:
        _collect(errors, _refuse_preflight_problems, registered, task, settings, harness_settings.get(_kind(task)))
    if errors or registered is None or routes is None:
        raise TaskResolutionError.every(errors)
    return registered, routes


def _collect[**P, T](errors: list[Exception], check: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T | None:
    """``check``'s value, or ``None`` with the refusal it raised appended to ``errors``."""
    try:
        return check(*args, **kwargs)
    except RESOLUTION_FAILURES as exc:
        errors.append(exc)
        return None


def _kind(task: TaskDefinition) -> str:
    return str(task.agent.type) if task.agent is not None and task.agent.type is not None else ""


def _refuse_preflight_problems(
    harness_cls: type[Harness], task: TaskDefinition, settings: Settings, harness_settings: HarnessSettings | None
) -> None:
    """Ask the harness what it cannot honour, and refuse the task with the first field it names."""
    assert task.agent is not None  # noqa: S101 — registration_for already refused a kindless task
    problems = harness_cls.preflight(task.agent, settings, harness_settings)
    if problems:
        raise HarnessContractError("; ".join(problem.message for problem in problems), path=problems[0].path)


class EarlyStopConfigError(TaskResolutionError):
    """A task arms early stop in a way the run cannot honour."""


def validate_early_stop(task: TaskDefinition, *, contract: HarnessContract | None) -> None:
    """Refuse an early-stop arming the run cannot honour; a no-op when the task is unarmed.

    ``run_limits.stop_early: false`` is the run-level kill switch; ``true`` was the removed master
    arm. The raise order: the removed master arm, then arming under simulation, then a harness
    that does not stop cooperatively (by the task's resolved ``contract``; ``None`` for an
    unregistered kind), then a degenerate gate threshold.

    Raises:
        EarlyStopConfigError: an unsupported armed configuration.
    """
    limits = task.run_limits
    if limits is not None and limits.stop_early is True:
        raise EarlyStopConfigError(
            "run_limits.stop_early: true is not supported: arming is per-criterion. "
            + "Put a stop_early: block on the live-observable criterion instead "
            + "(e.g. stop_early: {} / {on_pass: stop} / {decide_within: N}); "
            + "run_limits.stop_early: false remains available as the run-level kill switch.",
            path="run_limits.stop_early",
        )

    if not task.arms_early_stop:
        return

    if task.simulated:
        raise EarlyStopConfigError(
            "criterion-level stop_early arming is not supported together with simulation.enabled "
            + "(early-stop v1 is single-shot only); use simulation.stop_on_criteria_pass "
            + "for dialog-mode criteria stopping, or disarm with run_limits.stop_early: false.",
            path="simulation.enabled",
        )

    kind = _kind(task)
    if contract is not None and not contract.cooperative_stop:
        raise EarlyStopConfigError(
            "criterion-level stop_early arming requires an agent that supports cooperative stopping "
            + f"({honoring_kinds(lambda c: c.cooperative_stop)}); agent type {kind!r} does not. "
            + "Disarm with run_limits.stop_early: false to run this agent anyway.",
            path="agent.type",
        )

    # A threshold of exactly 0 trivially satisfies the armed gate whether or not any criterion
    # decided, which would neutralise a CI gate with one YAML line.
    if limits is not None and limits.stop_early_gate_threshold <= 0.0:
        raise EarlyStopConfigError(
            f"run_limits.stop_early_gate_threshold ({limits.stop_early_gate_threshold}) must be "
            + "> 0.0 on an armed task (a threshold of 0 trivially passes the armed gate "
            + "regardless of whether any armed criterion actually decided).",
            path="run_limits.stop_early_gate_threshold",
        )


def validate_driver_host(task: TaskDefinition) -> None:
    """Refuse the docker driver on a host that is not POSIX (ADR 0010#docker-needs-a-posix).

    `evaluate` compiles a task file the same way, so it refuses one here even with
    ``--allow-host-grading``.

    Raises:
        TaskResolutionError: the driver is docker and ``env.host.POSIX`` is false.
    """
    if task.sandbox.driver == "docker" and not host.POSIX:
        raise TaskResolutionError(
            "sandbox.driver docker needs a Linux or macOS host; on Windows use driver: tempdir",
            path="sandbox.driver",
        )


def validate_checkers(task: TaskDefinition) -> None:
    """Refuse a criterion type nothing can grade, before a run is paid for.

    The registry is the one list of servable types, so a vendor criterion behind an extra reads
    as a missing install rather than as a bad task.

    Raises:
        TaskResolutionError: a declared criterion type has no registered checker.
    """
    servable = servable_types()
    for index, criterion in enumerate(task.success_criteria):
        if criterion.type not in servable:
            extra = criterion.extra
            hint = f"pip install 'coder-eval[{extra}]'" if extra else "install the package that registers it"
            raise TaskResolutionError(
                f"criterion type {criterion.type!r} has no registered checker: {hint}",
                path=f"success_criteria[{index}].type",
            )


def validate_agent_ignore_patterns(task: TaskDefinition) -> None:
    """Refuse a non-empty resolved ``agent.ignore_patterns``: nothing reads it there.

    ``task`` is resolved, so a value from the task, the experiment defaults or a variant is
    refused. Only an ``agent_judge`` criterion's own ``agent:`` block reads the field. The empty
    default stays valid.

    Raises:
        TaskResolutionError: the resolved ``agent.ignore_patterns`` is not empty.
    """
    if task.agent is not None and task.agent.ignore_patterns:
        raise TaskResolutionError(
            "agent.ignore_patterns is read only inside an agent_judge criterion's agent: block; "
            + "use sandbox.ignore_patterns for the template copy",
            path="agent.ignore_patterns",
        )


def validate_judge_kinds(task: TaskDefinition) -> None:
    """Refuse an agent judge on a kind that cannot host its verdict tool, or with a tool name it cannot address.

    The judge's ``agent:`` block is not a task's agent, so the contract check never reads its
    tool lists; on Claude Code ``allowed_tools`` is the set the judge is offered, so a misspelt
    name would take a tool away without a word.

    Raises:
        TaskResolutionError: the judge's ``agent.type`` names a harness that does not set
            `hosts_in_process_tools`, or its ``allowed_tools`` or ``disallowed_tools`` names a tool that
            harness cannot address.
    """
    for index, criterion in enumerate(task.success_criteria):
        if not isinstance(criterion, AgentJudgeCriterion):
            continue
        harness_cls = registration_for(criterion.agent.type, requirement="An agent_judge criterion")
        if not harness_cls.hosts_in_process_tools:
            raise TaskResolutionError(
                f"agent_judge on agent.type {harness_cls.kind!r}: this harness cannot host the submit_verdict "
                + "tool in-process; only a harness that hosts in-process tools can",
                path=f"success_criteria[{index}].agent.type",
            )
        tool_names = harness_cls.tool_names
        at = f"success_criteria[{index}].agent"
        for field in ("allowed_tools", "disallowed_tools"):
            names = getattr(criterion.agent, field)
            if names and tool_names is not None:
                for violation in tool_name_violations(field, names, tool_names, harness_cls.kind, at=at):
                    raise TaskResolutionError(str(violation), path=violation.path)


def validate_judge_route(task: TaskDefinition) -> None:
    """Refuse ``checker_context.api_route.route: litellm`` beside an enabled agent judge.

    The route reaches only an ``llm_judge``. The agent judge runs the Claude CLI, which ignores the
    route's ``params``/``env_params`` and would use the agent's own proxy.

    Raises:
        TaskResolutionError: the route is ``litellm`` and an ``agent_judge`` is enabled.
    """
    api_route = task.checker_context.api_route if task.checker_context else None
    if api_route is None or api_route.route != ApiBackend.LITELLM:
        return
    if _has_enabled_agent_judge(task):
        raise TaskResolutionError(
            "checker_context.api_route.route: litellm is llm_judge-only (it dispatches through the litellm "
            + "library in-process), but this task also has an enabled agent_judge criterion, which runs the "
            + "Claude CLI and needs an Anthropic-compatible endpoint. Use route: bedrock or direct, or remove "
            + "or disable the agent_judge criterion",
            path="checker_context.api_route.route",
        )


def validate_cli_called(task: TaskDefinition) -> None:
    """Refuse a ``cli_called`` that no ``sandbox.record_cli`` shim records.

    An empty ``record_cli`` records nothing, the same as none.

    Raises:
        TaskResolutionError: the task records no CLI, or the criterion's ``tool`` is not recorded.
    """
    recorded = {cli.tool for cli in task.sandbox.record_cli or ()}
    for index, criterion in enumerate(task.success_criteria):
        if not isinstance(criterion, CliCalledCriterion):
            continue
        if not recorded:
            raise TaskResolutionError(
                "cli_called reads the calls a sandbox.record_cli shim records, and this task records no CLI: "
                + "a max_count bound would pass on nothing",
                path=f"success_criteria[{index}]",
            )
        if criterion.tool is not None and criterion.tool not in recorded:
            raise TaskResolutionError(
                f"cli_called tool {criterion.tool!r} is not recorded: sandbox.record_cli records {sorted(recorded)}",
                path=f"success_criteria[{index}].tool",
            )


def validate_scripted_user(task: TaskDefinition) -> None:
    """Refuse a model-user field beside ``simulation.turns``: no model plays a scripted user
    (ADR 0015#scripted-dialog-sends-turns).

    Raises:
        TaskResolutionError: a scripted task sets a model-user field to a value other than its default;
            the message names each one.
    """
    simulation = task.simulation
    if simulation is None or not simulation.scripted:
        return
    if clash := simulation.changed_model_user_fields:
        raise TaskResolutionError(
            f"simulation.turns scripts the user, so {', '.join(clash)} must be left out",
            path=f"simulation.{clash[0]}",
        )


def task_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """The warnings that both ``run`` and ``plan`` print for a task: mounts, json schema, limits, stop
    gate, advisory threshold, unbounded zero.

    ``plan`` also prints `run_limit_warnings`; ``run`` does not.
    """
    return (
        *mount_warnings(task),
        *json_schema_warnings(task),
        *limits_warnings(task),
        *stop_gate_warnings(task),
        *advisory_threshold_warnings(task),
        *unbounded_zero_warnings(task),
    )


LIMITS_TIMEOUT_WARNING = (
    "sandbox.limits.timeout bounds nothing; bound the agent with run_limits, and a uipath_eval command with "
    + "its own timeout"
)
"""The warning for a task that sets ``sandbox.limits.timeout``."""

DOCKER_ONLY_LIMIT_WARNING = "sandbox.limits.{field} is applied only under driver: docker, not {driver}"
"""The warning for a docker resource limit under another driver."""

_DOCKER_ONLY_LIMITS = ("max_memory_mb", "max_cpus", "max_pids", "max_disk_mb")


def limits_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """One warning per ``sandbox.limits`` field that nothing applies.

    It tests ``is not None``, not ``model_fields_set``: a plan read back from ``plan.json`` must
    print the same warnings.
    """
    limits = task.sandbox.limits
    found = [LIMITS_TIMEOUT_WARNING] if limits.timeout is not None else []
    if task.sandbox.driver != "docker":
        found += [
            DOCKER_ONLY_LIMIT_WARNING.format(field=name, driver=task.sandbox.driver)
            for name in _DOCKER_ONLY_LIMITS
            if getattr(limits, name) is not None
        ]
    return tuple(found)


def run_limit_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """Non-blocking warnings about the fully resolved run limits.

    The comparison belongs after the merge because either timeout may come from any layer. The
    warning is about one agent call: even when a dialog makes several, a larger task-wide
    timeout cannot extend any one call past its turn timeout.
    """
    limits = task.run_limits
    if limits is None or limits.task_timeout is None or limits.turn_timeout is None:
        return ()
    if limits.task_timeout <= limits.turn_timeout:
        return ()
    return (
        f"run_limits.task_timeout ({limits.task_timeout}s) exceeds "
        + f"run_limits.turn_timeout ({limits.turn_timeout}s). "
        + INEFFECTIVE_TASK_TIMEOUT_WARNING,
    )


def json_schema_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """One warning per ``json_check`` whose ``json_schema`` is a workspace path."""
    return tuple(
        JSON_SCHEMA_IN_WORKSPACE_WARNING.format(index=index, path=c.json_schema)
        for index, c in enumerate(task.success_criteria)
        if isinstance(c, JsonCheckCriterion)
        and c.json_schema is not None
        and not path_uses_token(c.json_schema, REFERENCE_DIR_TOKEN)
    )


REFERENCE_REACH_WARNING = (
    "success_criteria[{index}] runs {rel}, which reaches {above} directory level(s) above reference.directory "
    + "({directory}); only that directory is staged as ${var}, so a module it imports from there is missing at "
    + "grade time"
)

_REFERENCE_SCRIPT = re.compile(rf"\$\{{?{REFERENCE_DIR_VAR}\}}?/([\w./-]+\.py)")
"""A Python script that a command runs from the staged reference."""

_WALK_UP: tuple[tuple[re.Pattern[str], int | None], ...] = (
    (re.compile(r"dirname\(\s*(?:os\.path\.)?dirname\(\s*(?:os\.path\.)?(?:abspath|realpath)?\(?\s*__file__"), 2),
    (re.compile(r"dirname\(\s*(?:os\.path\.)?(?:abspath\(|realpath\()?__file__\)?\)\s*,\s*['\"]\.\.['\"]"), 2),
    (re.compile(r"__file__\)(?:\.resolve\(\))?\.parent\.parent"), 2),
    (re.compile(r"__file__\)(?:\.resolve\(\))?\.parents\[(\d)\]"), None),
)
"""How many directory levels a script's path walks up from ``__file__``; ``None``: ``parents[N]`` is N + 1."""

_SYS_PATH = re.compile(r"sys\.path\.(?:insert|append)\(")


def reference_reach_warnings(task: TaskDefinition, *, task_dir: Path) -> tuple[str, ...]:
    """One warning per criterion that runs a ``$REFERENCE_DIR`` script which puts a directory above
    the reference on ``sys.path``.

    A heuristic, so a warning and not a refusal: it reads the four walk-up forms of `_WALK_UP` and
    only a script that also changes ``sys.path``. A script it cannot read gives no warning.
    """
    if task.reference is None:
        return ()
    root = task.reference.under(task_dir)
    warnings: list[str] = []
    for index, criterion in enumerate(task.success_criteria):
        scripts = (
            rel
            for name in criterion.token_fields(REFERENCE_DIR_TOKEN)
            for rel in _REFERENCE_SCRIPT.findall(str(getattr(criterion, name)))
        )
        reach = next(((rel, above) for rel in scripts if (above := _levels_above(root, rel)) > 0), None)
        if reach is not None:
            warnings.append(
                REFERENCE_REACH_WARNING.format(
                    index=index,
                    rel=reach[0],
                    above=reach[1],
                    directory=task.reference.directory,
                    var=REFERENCE_DIR_VAR,
                )
            )
    return tuple(warnings)


def _levels_above(root: Path, rel: str) -> int:
    """How many directory levels above ``root`` the script ``root/rel`` puts on ``sys.path``; 0 for none."""
    parents = PurePosixPath(rel).parent.parts
    script = root / rel
    if ".." in parents:
        return 0
    try:
        if not script.is_file():
            return 0
        text = script.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0
    if not _SYS_PATH.search(text):
        return 0
    levels = max(
        (
            n if n is not None else int(match.group(1)) + 1
            for pattern, n in _WALK_UP
            for match in pattern.finditer(text)
        ),
        default=0,
    )
    return max(0, levels - 1 - len(parents))


def validate_no_task_dir(task: TaskDefinition) -> None:
    """Refuse a ``pre_run``/``post_run`` command or a criterion field that reads ``$TASK_DIR``.

    No environment sets it, so the shell would expand it to an empty string and the step would
    fail late, or act on the wrong path.

    Raises:
        TaskResolutionError: the first command or criterion field that names ``$TASK_DIR``; its
            ``path`` names the field.
    """
    for phase, steps in (("pre_run", task.pre_run), ("post_run", task.post_run)):
        for index, step in enumerate(steps):
            if command_uses_token(step.command, TASK_DIR_TOKEN):
                path = f"{phase}[{index}].command"
                raise TaskResolutionError(f"{path}: {TASK_DIR_NOT_STAGED}", path=path)
    for index, criterion in enumerate(task.success_criteria):
        if fields := criterion.token_fields(TASK_DIR_TOKEN):
            path = f"success_criteria[{index}].{fields[0]}"
            raise TaskResolutionError(f"{path}: {TASK_DIR_NOT_STAGED}", path=path)


def validate_between_turn_material(task: TaskDefinition, *, task_dir: Path) -> None:
    """Refuse a criterion that reads the staged grading material when criteria run between turns.

    Between turns nothing is staged, so such a check reads a path that does not exist and always
    fails. Under ``end_of_dialog`` only the final grade runs the criteria, and it stages the
    material, so it is not refused.

    Raises:
        TaskResolutionError: ``check_criteria`` is ``every_turn`` or ``both`` and a criterion has a
            ``staged_material_field(reference_dir)``.
    """
    simulation = task.simulation
    if simulation is None or not simulation.enabled or simulation.check_criteria == "end_of_dialog":
        return
    reference_dir = task.reference.under(task_dir) if task.reference is not None else None
    for index, criterion in enumerate(task.success_criteria):
        if (field := criterion.staged_material_field(reference_dir)) is not None:
            raise TaskResolutionError(
                f"{criterion.type}.{field} needs the grading material ({REFERENCE_DIR_TOKEN}), which is "
                + f"not staged between turns, so check_criteria: {simulation.check_criteria} would always fail "
                + 'it; set check_criteria: end_of_dialog (see "A check between turns gets no grading material" in '
                + "docs/DIALOG_MODE.md for a run_command)",
                path=f"success_criteria[{index}].{field}",
            )


def validate_host_json_schemas(task: TaskDefinition, *, task_dir: Path) -> None:
    """Refuse a ``$REFERENCE_DIR`` ``json_check`` schema that will not load.

    The file must read as UTF-8 JSON, pass ``check_schema``, and not nest or refer to itself too deep
    to check. Grade still escalates on the same faults, and on a ``$ref`` that does not resolve, which
    this check does not refuse.

    Raises:
        TaskResolutionError: a host schema is missing, unreadable, not JSON, not a JSON Schema, or
            nests or refers to itself too deep to check.
    """
    reference_dir = task.reference.under(task_dir) if task.reference is not None else None
    for index, criterion in enumerate(task.success_criteria):
        if not isinstance(criterion, JsonCheckCriterion) or criterion.json_schema is None:
            continue
        schema_path = resolve_host_path(criterion.json_schema, reference_dir)
        if schema_path is None:
            continue
        try:
            load_host_schema(criterion.json_schema, schema_path)
        except HostSchemaError as exc:
            raise TaskResolutionError(str(exc), path=f"success_criteria[{index}].json_schema") from exc


def validate_reference_files(task: TaskDefinition, *, task_dir: Path, checked: set[Path] | None = None) -> None:
    """Refuse a declared ``reference:`` whose directory is missing or holds no file or more than its
    judge can get (ADR 0031#judge-gets-whole-reference), and a ``reference_comparison.reference_file``
    or a ``$REFERENCE_DIR`` entry of an enabled judge's ``files`` that grade would refuse.

    A file is read with grade's own ``read_reference_file``; grade still checks it, for a plan
    graded later from a changed checkout. Load already refused a criterion with no ``reference``
    block. ``checked`` is a compile's memo of the directories that a judge can get: one in it is not
    walked again, so its skipped files are named once.

    Raises:
        TaskResolutionError: the reference directory is missing, holds no file, or is over a judge's
            limits or not readable for it, a judge file will not read, or the compared file escapes
            the reference, will not read, is empty or is not Python.
    """
    if task.reference is None:
        return
    reference_dir = task.reference.under(task_dir)
    if not reference_dir.is_dir() or not any(path.is_file() for path in reference_dir.rglob("*")):
        raise TaskResolutionError(
            f"reference.directory {task.reference.directory!r} holds no file at {reference_dir}: "
            + "it is missing or empty",
            path="reference.directory",
        )
    checked = set() if checked is None else checked
    if reference_dir not in checked and _a_judge_gets_the_reference(task):
        try:
            for _ in iter_reference_files(reference_dir):
                pass
        except CheckerMisuseError as exc:
            raise TaskResolutionError(str(exc), path="reference.directory") from exc
        checked.add(reference_dir)
    for index, criterion in enumerate(task.success_criteria):
        if isinstance(criterion, LLMJudgeCriterion | AgentJudgeCriterion) and criterion.enabled:
            try:
                check_host_files(criterion.files, reference_dir)
            except CheckerMisuseError as exc:
                raise TaskResolutionError(str(exc), path=f"success_criteria[{index}].files") from exc
        if not isinstance(criterion, ReferenceComparisonCriterion):
            continue
        try:
            read_reference_file(reference_dir, criterion.reference_file)
        except ReferenceFileError as exc:
            raise TaskResolutionError(str(exc), path=f"success_criteria[{index}].reference_file") from exc


def _a_judge_gets_the_reference(task: TaskDefinition) -> bool:
    return any(
        isinstance(c, LLMJudgeCriterion | AgentJudgeCriterion) and c.enabled and c.include_reference
        for c in task.success_criteria
    )


def _has_enabled_agent_judge(task: TaskDefinition) -> bool:
    return any(isinstance(c, AgentJudgeCriterion) and c.enabled for c in task.success_criteria)


def mount_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """A warning per docker extra mount whose source is, holds or sits inside a sensitive host
    path or the HOME.

    ``~`` is expanded and both sides are compared as real paths (``..`` and symlinks collapsed);
    a ``$VAR`` source is not expanded (a refusal at execute sees the expansion; this warning does
    not guess it).
    """
    if task.sandbox.driver != "docker":
        return ()
    home = Path.home()
    sensitive = [real_path(home / relative) for relative in SENSITIVE_HOME_PATHS]
    sensitive += [real_path(Path(path)) for path in SENSITIVE_HOST_PATHS]
    warnings: list[str] = []
    for index, entry in enumerate(task.sandbox.docker.extra_mounts):
        written = entry.split(":")[0]
        if "$" in written:
            continue
        source = real_path(Path(written).expanduser())
        if source == real_path(home) or any(overlaps(source, path) for path in sensitive):
            warnings.append(
                f"sandbox.docker.extra_mounts[{index}] mounts {written!r}, a sensitive host path, "
                + "into the agent's container"
            )
    return tuple(warnings)


def real_path(path: Path) -> Path:
    """``path`` with ``..`` and symlinks collapsed, whether or not it exists."""
    return Path(os.path.realpath(path))


def validate_mount_sources(
    task: TaskDefinition, *, task_dir: Path, environ: Mapping[str, str], dataset: Dataset | None = None
) -> None:
    """Refuse a docker extra mount whose source is, holds or sits inside a `grading_paths` entry.

    The grading material must not enter the agent's container (arch#two-environments-per-task). An entry
    `validate_extra_mount` refuses is skipped here: execute refuses it.

    Raises:
        TaskResolutionError: a mount source overlaps the grading material.
    """
    if task.sandbox.driver != "docker":
        return
    guarded = [path.resolve() for path in grading_paths(task, task_dir=task_dir, dataset=dataset)]
    for index, entry in enumerate(task.sandbox.docker.extra_mounts):
        try:
            source = Path(validate_extra_mount(entry, environ=environ).source).resolve()
        except ValueError:
            continue
        held = next((path for path in guarded if overlaps(source, path)), None)
        if held is not None:
            raise TaskResolutionError(
                f"sandbox.docker.extra_mounts[{index}] {entry!r} overlaps the grading material ({held}); "
                + "mount a directory outside it",
                path="sandbox.docker.extra_mounts",
            )


UNWEIGHED_GATING_WARNING = (
    "success_criteria[{index}] ({type}) is gating, but a run that stops early on a pass does not weigh it, "
    + "so it cannot fail that run. Set weight: 0 if it is informational, or remove on_pass: stop"
)
"""The warning for a gating criterion that a pass-stop does not weigh."""


def stop_gate_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """One warning per gating, unarmed criterion of a task that can stop early on a pass."""
    if not task.arms_early_stop or not any(
        isinstance(c, LiveSuccessCriterion) and c.can_pass_stop for c in task.success_criteria
    ):
        return ()
    return tuple(
        UNWEIGHED_GATING_WARNING.format(index=index, type=c.type)
        for index, c in enumerate(task.success_criteria)
        if c.is_gating and not c.is_stop_armed
    )


ADVISORY_THRESHOLD_WARNING = (
    "success_criteria[{index}] ({type}) has pass_threshold: 0, but a result the checker could not measure (an "
    + "unreadable artifact, an unparseable score, no verdict) still fails it at any threshold; a measured 0 "
    + "passes. Set weight: 0 if it is informational"
)
"""The warning for a gating criterion whose ``pass_threshold`` is 0 (ADR 0013#result-not-ordinary-score)."""


def advisory_threshold_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """One warning per gating criterion with ``pass_threshold: 0``."""
    return tuple(
        ADVISORY_THRESHOLD_WARNING.format(index=index, type=c.type)
        for index, c in enumerate(task.success_criteria)
        if c.is_gating and c.pass_threshold == 0
    )


UNBOUNDED_ZERO_WARNING = (
    "success_criteria[{index}] ({type}) has min_count: 0 and no max_count, so every agent passes it. Set "
    + "max_count: 0 for a negative guard, or raise min_count for a positive assertion"
)
"""The warning for a ``command_executed`` that every trajectory meets (ADR 0013#criterion-that-cannot-fail)."""


def unbounded_zero_warnings(task: TaskDefinition) -> tuple[str, ...]:
    """One warning per ``command_executed`` with ``min_count: 0`` and no ``max_count``."""
    return tuple(
        UNBOUNDED_ZERO_WARNING.format(index=index, type=c.type)
        for index, c in enumerate(task.success_criteria)
        if isinstance(c, CommandExecutedCriterion) and c.min_count == 0 and c.max_count is None
    )
