"""Detached grading: a stored execution, or a directory no run produced (arch#cli-compatibility-map).

`grade_stored` grades a copy of what a run left in ``artifacts/``, in a container of the recorded
image or on the host, and never re-runs a recorded `pre_run` or `post_run`. `grade_path` grades a
directory against a compiled one-entry plan, in place or over a filtered copy. Both install again the
`env_packages` trees the graded workspace lost. A run directory is a shareable artifact, so the
commands its recorded plan would run on this host are refused unless allowed.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from coder_eval.env import host
from coder_eval.env.grade_env import post_run_after_grade
from coder_eval.env.protocol import Environment
from coder_eval.env.workspace import (
    declared_dependency_trees,
    grade_workspace,
    prune_on_host,
    regrade_copy,
    require_task,
)
from coder_eval.grading.checkers import MISSING_EVIDENCE
from coder_eval.harness.launch import requested_of
from coder_eval.pipeline.environments import (
    GradeRefusedError,
    env_spec,
    environment_for,
    grade_environment_for_artifacts,
)
from coder_eval.pipeline.execute import graded_and_finalized
from coder_eval.pipeline.execute_records import joined_cost
from coder_eval.pipeline.fold import execution_cost
from coder_eval.pipeline.grade import grade
from coder_eval.pipeline.recorded_gate import (
    DetachedGradeError,
    check_recorded_commands,
    check_recorded_route,
    check_recorded_task,
)
from coder_eval.pipeline.run_layout import EXECUTION_JSON, PLAN_JSON, RunStoreError, key_of, run_root_of
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Executed, Graded
from coder_eval.resolve.plan import Plan
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Outcome, ReplicateKey
from coder_eval.schema.records.execution import CommandResult, EnvironmentInfo, ExecutionRecord, PlanRef, identity_of
from coder_eval.schema.records.extension import HarnessInfo, Requested
from coder_eval.schema.records.grade import Grade, GraderTrigger, is_unrunnable
from coder_eval.schema.records.plan import TaskPlan, plan_digest
from coder_eval.schema.records.replicate import Replicate


logger = logging.getLogger(__name__)

NOTHING_TO_READ = (
    "%s failed with nothing to read: pass --trajectory (with --format harbor) for a trajectory "
    + "criterion, or grade a stored run"
)
"""The warning of a directory grade whose gating criterion lacked its trajectory or its stream."""


@dataclass(frozen=True)
class StoredTarget:
    """The run a stored ``evaluate`` target belongs to, and the executed keys it asks to grade."""

    store: RunStore
    keys: tuple[ReplicateKey, ...]
    unexecuted: int
    """The planned replicates of a whole run that hold no execution to grade; 0 for one replicate."""


def stored_target(path: Path, *, whole_run: bool, session: Session) -> StoredTarget:
    """``path`` as a run root (``whole_run``), or as one replicate directory inside a run, opened
    through ``session``'s store.

    Raises:
        DetachedGradeError: no run root is above the replicate, the path is not one of its
            replicate directories, or its execution record is torn.
        RunStoreError: a whole run's plan cannot be read, or a key's status cannot be.
        ValidationError: a whole run's plan does not parse. One replicate's plan is read later,
            when it is graded.
    """
    if whole_run:
        store = session.store(path)
        tasks = store.read_plan().tasks
        keys = tuple(entry.key for entry in tasks if isinstance(store.status(entry.key), Executed | Graded))
        return StoredTarget(store, keys, len(tasks) - len(keys))
    root = run_root_of(path.resolve())
    if root is None:
        raise DetachedGradeError(f"{path} is not inside a run directory (no {PLAN_JSON} above it)")
    store = session.store(root)
    try:
        key = key_of(root, path)
    except RunStoreError as exc:
        raise DetachedGradeError(str(exc)) from exc
    if not isinstance(store.status(key), Executed | Graded):
        raise DetachedGradeError(f"{path} holds a torn or unreadable {EXECUTION_JSON}; nothing to grade")
    return StoredTarget(store, (key,), 0)


def entry_for(explicit: Sequence[TaskPlan], key: ReplicateKey, *, whole_run: bool) -> TaskPlan | None:
    """The explicit file's entry for ``key``'s task and variant; ``None`` without one.

    One replicate named by path takes the file's first entry when none matches — that is the
    edited-task case, whose task id may have changed. Over a whole run a key the file does not
    plan is not graded: another task's criteria would be appended to it as a verdict.
    """
    for entry in explicit:
        if (entry.key.task_id, entry.key.variant_id) == (key.task_id, key.variant_id):
            return entry
    return explicit[0] if explicit and not whole_run else None


@dataclass(frozen=True)
class OperatorTrust:
    """An entry the operator compiled: an explicit task file's, or the resumed run's admitted entry
    (which `admit` holds digest-equal to the stored one)."""

    task_plan: TaskPlan


@dataclass(frozen=True)
class RecordedTrust:
    """The stored plan, untrusted input: its recorded commands run only with ``allow_commands``."""

    allow_commands: bool


type Trust = OperatorTrust | RecordedTrust


@dataclass(frozen=True)
class Adopt:
    """Grade the directory where it is."""


@dataclass(frozen=True)
class Copy:
    """Grade a filtered copy of the directory; ``keep`` keeps it as ``artifacts/``."""

    keep: bool


type GradeMode = Adopt | Copy


@dataclass(frozen=True)
class GradeRequest:
    """What `evaluate` asks of one stored key: the trust it grades under, and the directory to grade
    in place of ``artifacts/`` (``--workspace``)."""

    trust: Trust
    workspace: Path | None = None


def grade_requests(
    keys: Sequence[ReplicateKey],
    explicit: Sequence[TaskPlan],
    *,
    whole_run: bool,
    workspace: Path | None,
    allow_recorded_commands: bool,
) -> tuple[dict[ReplicateKey, GradeRequest], tuple[ReplicateKey, ...]]:
    """One request per key, and the keys an explicit task file plans no entry for (`entry_for`).

    A key with the file's entry grades under `OperatorTrust`; without a file, under `RecordedTrust`.
    """
    requests: dict[ReplicateKey, GradeRequest] = {}
    unplanned: list[ReplicateKey] = []
    for key in keys:
        entry = entry_for(explicit, key, whole_run=whole_run)
        if explicit and entry is None:
            unplanned.append(key)
            continue
        trust: Trust = OperatorTrust(entry) if entry is not None else RecordedTrust(allow_recorded_commands)
        requests[key] = GradeRequest(trust, workspace)
    return requests, tuple(unplanned)


async def grade_stored(
    session: Session,
    store: RunStore,
    key: ReplicateKey,
    *,
    environ: Mapping[str, str],
    trust: Trust,
    trigger: GraderTrigger,
    allow_host_grading: bool,
    workspace: Path | None = None,
) -> Grade | None:
    """Grade a stored execution and append the grade; ``None`` when grading itself failed.

    `OperatorTrust` grades with the operator's entry: its criteria replace the stored plan's (the
    grade records them in `Grader.success_criteria` when they differ), its image comes first, and
    neither the recorded route check nor the recorded-commands gate applies. `RecordedTrust` grades
    the stored plan, which a run directory carries as untrusted input: the route is checked and its
    recorded commands run only with ``allow_commands``.
    The workspace is the agent user's while the criteria run, and the host user's after.
    ``trigger`` is only the `Grader.trigger` value. ``workspace`` grades that directory in place
    and never prunes it; otherwise an unfiltered copy of ``artifacts/`` is graded and removed, so
    no criterion writes into ``artifacts/``, and a recorded grade prunes ``artifacts/``'s
    dependency trees, as the in-run preserve does, except the ones either task declared.

    Raises:
        DetachedGradeError: nothing readable was executed, the plan refused the entry, there is
            no workspace, the gate refused, or under `RecordedTrust` the stored task reads
            ``$TASK_DIR``.
        RecordedRouteRefusedError: under `RecordedTrust`, the stored plan's LiteLLM judge route
            sets a ``params`` key a recorded route may not keep, whatever ``allow_commands`` says.
        GradeRefusedError: host grading was not allowed for a docker row, and this host is not
            POSIX or the row's image is not the recorded one.
        EnvError: the grade environment could not be started, or the copy of ``artifacts/`` failed.
        BuildError: an ``env_packages`` install failed, or the workspace could not be handed to the
            agent's user (an `EnvError`).
    """
    replicate = store.load(key)
    execution = replicate.execution
    if execution is None:
        raise DetachedGradeError(f"{store.replicate_dir(key)} holds no readable execution record to grade")
    if execution.outcome is Outcome.BUILD_FAILED:
        raise DetachedGradeError(f"{key} failed its build: no agent ran, so there is nothing to grade")
    if execution.outcome is Outcome.REFUSED:
        raise DetachedGradeError(f"{key} was refused at plan: nothing ran, so there is nothing to grade")
    container = execution.environment.kind == "docker" and not allow_host_grading
    if container and not host.POSIX:
        raise GradeRefusedError(
            f"{key} ran under docker; a docker grade needs a Linux or macOS host (ADR 0010#docker-needs-a-posix); "
            + "pass --allow-host-grading to grade on this host"
        )
    directory = workspace or _stored_workspace(store, key)
    match trust:
        case RecordedTrust(allow_commands=allowed):
            record_criteria = False
            task_plan = replicate.task_plan
            check_recorded_task(store, task_plan)
            check_recorded_route(store, task_plan)
            image = _image_of(task_plan, execution, operator_first=False) if container else None
            check_recorded_commands(store, task_plan, workspace=directory, allowed=allowed, image=image)
        case OperatorTrust(task_plan=given):
            task_plan = given.model_copy(update={"key": key})
            record_criteria = _log_a_changed_task(replicate.task_plan, task_plan)
            image = _image_of(task_plan, execution, operator_first=True) if container else None
        case _:
            assert_never(trust)
    if not directory.is_dir():
        raise DetachedGradeError(f"{directory} does not exist: the {execution.outcome} row kept no workspace to grade")
    copied = regrade_copy(directory) if workspace is None else contextlib.nullcontext(directory)
    async with copied as graded_dir:
        env = await _grade_environment(task_plan, execution, graded_dir, environ=environ, image=image)

        async def grading() -> Grade | None:
            rejoined, trajectory = await _rejoined(store, key, replicate, execution, session)
            build = await grade_workspace(env, task_plan, copy_from=None)
            await env.hand_over(build)
            try:
                return await grade(
                    task_plan,
                    rejoined,
                    trajectory,
                    env,
                    build,
                    swept=await env.sweep(),
                    store=store,
                    session=session,
                    trigger=trigger,
                    workspace_kind="path" if workspace is not None else "snapshot",
                    record_criteria=record_criteria,
                )
            finally:
                await env.give_back()

        graded = await graded_and_finalized(grading(), env, key, store=store, kept=lambda _graded: (None, None))
    if workspace is None and graded is not None:
        await asyncio.to_thread(prune_on_host, directory, _declared_by_either(replicate.task_plan, task_plan))
    return graded


def _declared_by_either(stored: TaskPlan, graded: TaskPlan) -> frozenset[str]:
    """The trees the executed task or the graded one declared, so a later grade of either installs none."""
    return declared_dependency_trees(require_task(stored)) | declared_dependency_trees(require_task(graded))


def _stored_workspace(store: RunStore, key: ReplicateKey) -> Path:
    """The replicate's ``artifacts/``, refused when a link points it outside the run directory.

    Raises:
        DetachedGradeError: the directory resolves outside the run, as a planted link would.
    """
    artifacts = store.artifacts_dir(key)
    if not host.host_inside(artifacts, store.run_dir):
        raise DetachedGradeError(f"{artifacts} resolves outside {store.run_dir}; it is not this run's workspace")
    return artifacts


def _image_of(task_plan: TaskPlan, execution: ExecutionRecord, *, operator_first: bool) -> str:
    """The image a docker row is graded in: the operator's first, else the one ``execution.json`` names.

    The operator's is an explicit task file's, or a resumed plan's — digest-equal to the plan the
    operator compiled. ``execution.json`` is outside that digest, so its image comes first only for
    a stored plan nobody recompiled, where the gate discloses it.

    Raises:
        DetachedGradeError: neither names an image.
    """
    planned = task_plan.image.name if task_plan.image is not None else None
    recorded = execution.environment.image
    image = (planned or recorded) if operator_first else (recorded or planned)
    if image is None:
        raise DetachedGradeError(f"{task_plan.key} ran under docker and records no image to grade in")
    return image


async def grade_path(
    session: Session,
    store: RunStore,
    plan: Plan,
    directory: Path,
    *,
    environ: Mapping[str, str],
    mode: GradeMode,
    trajectory: Trajectory | None = None,
) -> Grade | None:
    """Grade ``directory`` against the one entry of ``plan`` into ``store``, which holds ``plan``.

    ``environ`` is the environment the grade environment reads (the CLI passes the credential-free
    view). The caller reindexes.

    `Adopt` grades the directory itself; `Copy` builds a filtered copy, grades it, and then runs
    `post_run` there (a failed `post_run` is logged), and ``Copy(keep=True)`` keeps that copy as
    ``artifacts/``. Either way, a declared
    ``env_packages`` tree that is missing is installed again before the grade. No execution happened
    here, so the store gets a synthetic ``COMPLETED`` one. ``trajectory`` is an agent phase that ran
    elsewhere: it is stored as the replicate's ``trajectory.json`` and graded; without it the
    trajectory criteria have nothing to read.

    Raises:
        BuildError: the copy or an ``env_packages`` install failed.
    """
    (entry,) = plan.tasks
    adopted = isinstance(mode, Adopt)
    kept_copy = PreservationMode.MOVE_ON_WRITE if isinstance(mode, Copy) and mode.keep else None
    declared = declared_dependency_trees(require_task(entry))
    env = environment_for(
        entry,
        environ=environ,
        workspace=directory if adopted else store.artifacts_dir(entry.key),
        preservation=PreservationMode.DIRECT_WRITE if adopted else (kept_copy or PreservationMode.NONE),
        driver="tempdir",
    )
    await env.start()

    async def grading() -> Grade | None:
        build = await grade_workspace(env, entry, copy_from=None if adopted else directory)
        execution = path_execution(plan, entry, post_run=[])
        store.write_execution(entry.key, execution)
        if trajectory is not None:
            store.write_trajectory(entry.key, trajectory)
        graded = await grade(
            entry,
            execution,
            trajectory,
            env,
            build,
            swept=await env.sweep(),
            store=store,
            session=session,
            trigger="evaluate",
            workspace_kind="path",
        )
        if not adopted and require_task(entry).post_run:
            await post_run_after_grade(env, build, entry)
            store.write_execution(entry.key, path_execution(plan, entry, post_run=build.post_run))
        return graded

    graded = await graded_and_finalized(
        grading(),
        env,
        entry.key,
        store=store,
        kept=lambda appended: (kept_copy, declared if appended is not None else None),
    )
    _warn_unrunnable(graded)
    return graded


def _warn_unrunnable(graded: Grade | None) -> None:
    """Name the gating criteria that failed because the directory grade had no trajectory or stream."""
    missing = [
        res
        for res in (graded.criteria if graded is not None else ())
        if res.gating and is_unrunnable(res) and res.error in MISSING_EVIDENCE
    ]
    if missing:
        logger.warning(NOTHING_TO_READ, ", ".join(f"{res.type} ({res.description})" for res in missing))


def path_execution(plan: Plan, entry: TaskPlan, *, post_run: list[CommandResult]) -> ExecutionRecord:
    """The execution a directory grade files its grade under: nothing ran, nothing was spent."""
    key, task = entry.key, require_task(entry)
    return ExecutionRecord(
        identity=identity_of(key, run_id=plan.run_id, task=task),
        plan_ref=PlanRef(task_key=key, plan_digest=plan_digest(plan)),
        outcome=Outcome.COMPLETED,
        environment=EnvironmentInfo(kind="local", isolation="none", user=getpass.getuser()),
        harness=HarnessInfo(
            kind=entry.harness.kind,
            contract=entry.harness.contract,
            requested=requested_of(task.agent, entry.staged_plugins, model=task.agent.model)
            if task.agent is not None
            else Requested(),
        ),
        post_run=post_run,
    )


def _log_a_changed_task(stored: TaskPlan, given: TaskPlan) -> bool:
    """Name the difference an explicit task file makes, and say whether its criteria differ.

    It is the operator's call, not a refusal; a grade records the criteria it ran only when they
    differ from the plan's.
    """
    changed = require_task(stored).success_criteria != require_task(given).success_criteria
    if stored.task != given.task:
        logger.warning(
            "%s is graded with %s, which differs from the task the run executed (criteria %s)",
            given.key,
            given.source_file,
            "different: the grade records them" if changed else "the same",
        )
    return changed


async def _grade_environment(
    task_plan: TaskPlan,
    execution: ExecutionRecord,
    directory: Path,
    *,
    environ: Mapping[str, str],
    image: str | None,
) -> Environment:
    """A container of ``image`` over ``directory``, or the host when there is none, started.

    The container is the grade's own: it mounts ``directory`` as the workspace whatever
    ``working_dir`` the run used, and forwards no ``env_passthrough`` variable and no task secret. An
    ``env_packages`` install that needs a private index set through such a variable (for
    example ``UV_INDEX_URL``) thus fails at grade time.

    Raises:
        GradeRefusedError: the image's digest is not the recorded one.
    """
    if image is not None:
        task = require_task(task_plan)
        docker = task.sandbox.docker.model_copy(
            update={"working_dir": None, "env_passthrough": [], "env_passthrough_extra": []}
        )
        sandbox = task.sandbox.model_copy(update={"docker": docker})
        grade_plan = task_plan.model_copy(update={"task": task.model_copy(update={"sandbox": sandbox})})
        spec = env_spec(grade_plan, environ=environ, workspace=directory, preservation=PreservationMode.DIRECT_WRITE)
        return await grade_environment_for_artifacts(
            spec, image=image, recorded_digest=execution.environment.image_digest
        )
    env = environment_for(
        task_plan, environ=environ, workspace=directory, preservation=PreservationMode.DIRECT_WRITE, driver="tempdir"
    )
    await env.start()
    return env


async def _rejoined(
    store: RunStore, key: ReplicateKey, replicate: Replicate, execution: ExecutionRecord, session: Session
) -> tuple[ExecutionRecord, Trajectory | None]:
    """The records with the proxy's actual cost joined again, each rewritten only when it changed.

    A cost log that arrived after the run still books the real bill; a ``TIMEOUT``
    row's cost stays a floor.
    """
    trajectory = replicate.trajectory
    if trajectory is None:
        return execution, None
    identity = execution.identity
    joined, priced = await joined_cost(
        trajectory, run_id=identity.run_id, key=key, nonce=identity.execution_nonce, settings=session.settings
    )
    cost = execution_cost(priced, execution.outcome)
    if joined != trajectory:
        store.write_trajectory(key, joined)
    if cost != execution.cost:
        execution = execution.model_copy(update={"cost": cost})
        store.write_execution(key, execution)
    return execution, joined
