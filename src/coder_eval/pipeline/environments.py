"""The one place an `Environment` is built from a plan entry.

`execute` and the detached grades differ only in the workspace, the preservation mode and, for
an adopted directory, the driver; the `EnvSpec` itself is spelled once, here. A detached grade of
a docker row runs in a container of the recorded image, refused when its digest differs.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path

from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_args import forwarded_names
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import AdapterFiles, BuildError, EnvError, Environment, EnvSpec
from coder_eval.env.workspace import require_task
from coder_eval.harness.launch import first_credential, inherited_credentials, is_direct
from coder_eval.harness.registry import harness_home_names, model_credential_names
from coder_eval.schema.inputs.credentials import is_credential_name
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxDriverName
from coder_eval.schema.records.plan import TaskPlan


class GradeRefusedError(EnvError):
    """The grade environment is not the one the execution ran in."""


def environment_for(
    task_plan: TaskPlan,
    *,
    environ: Mapping[str, str],
    workspace: Path,
    preservation: PreservationMode,
    driver: SandboxDriverName | None = None,
    skill_trees: Path | None = None,
    adapter: AdapterFiles | None = None,
    vendor_dir: Path | None = None,
) -> Environment:
    """An unstarted environment for ``task_plan``: docker when the driver says so, else local.

    ``driver`` overrides the plan's, which is how a detached grade adopts a directory on the
    host. ``skill_trees`` is the run's host directory of skill trees; only a task that stages
    plugins gets it, so a task without skills sees no other task's. ``adapter`` is the agent's
    session adapter files and ``vendor_dir`` the harness's vendor install, which only the execute
    phase passes. The caller starts and stops it.

    Raises:
        BuildError: the entry carries no resolved task, so there is no sandbox to build from; or a
            task secret's value holds a newline.
    """
    offers_skills = task_plan.staged_plugins is not None and bool(task_plan.staged_plugins.sources)
    spec = dataclasses.replace(
        env_spec(task_plan, environ=environ, workspace=workspace, preservation=preservation, driver=driver),
        skill_trees=skill_trees if offers_skills else None,
        adapter=adapter,
        vendor_dir=vendor_dir,
    )
    if (driver or task_plan.driver) == "docker":
        return DockerEnvironment(spec)
    return LocalEnvironment(spec)


def env_spec(
    task_plan: TaskPlan,
    *,
    environ: Mapping[str, str],
    workspace: Path,
    preservation: PreservationMode,
    driver: SandboxDriverName | None = None,
) -> EnvSpec:
    """The one `EnvSpec` a plan entry gives, over ``workspace``; on docker it carries the task secrets.

    ``driver`` overrides the plan's, as in `environment_for`. Every spec carries `harness_home_names`,
    the union over every registered kind, so a capture drops another kind's login too.

    Raises:
        BuildError: the entry carries no resolved task, so there is no sandbox to build from; or a
            task secret's value holds a newline.
    """
    task = require_task(task_plan)
    on_docker = (driver or task_plan.driver) == "docker"
    return EnvSpec(
        workspace=workspace,
        preservation=preservation,
        sandbox=task.sandbox,
        task_id=task_plan.key.task_id,
        environ=environ,
        task_timeout_seconds=task.run_limits.task_timeout if task.run_limits else None,
        secrets=task_secrets(task.sandbox.docker, environ) if on_docker else {},
        capture_ignore=harness_home_names(),
    )


def task_secrets(docker: DockerDriverConfig, environ: Mapping[str, str]) -> dict[str, str]:
    """Each forwarded credential-named variable of ``environ`` that is not a model credential.

    A model credential (`model_credential_names`) reaches a container only through a launch
    (ADR 0009#sandbox-docker-env-passthrough).

    Raises:
        BuildError: a task secret's value holds a newline, which no exec's env-file line can carry.
    """
    model = model_credential_names()
    secrets = {
        name: environ[name]
        for name in forwarded_names(docker, environ)
        if is_credential_name(name) and name.upper() not in model
    }
    if multiline := sorted(name for name, value in secrets.items() if "\n" in value):
        raise BuildError(
            f"the task secret(s) {multiline} hold a newline: each exec gets a task secret through an "
            + "env-file, whose line cannot carry one. Store the value without newlines (base64, for example)."
        )
    return secrets


def launch_credentials(task_plan: TaskPlan, environ: Mapping[str, str]) -> dict[str, str]:
    """The one credential the agent's launch carries: the first of `agent_credentials`, with its value."""
    contract = task_plan.harness.contract
    if task_plan.task is None or contract is None:
        return {}
    return first_credential(contract.credential_variables, task_plan.routes.agent, environ)


def agent_credentials(task_plan: TaskPlan, environ: Mapping[str, str]) -> tuple[str, ...] | None:
    """The harness's credential variables with a value that the agent may use, in the enforced order.

    ``None`` when the entry is unresolved, the agent route is not direct (a harness that reads no
    route counts as direct), or the harness declares none. On docker, as on a local driver, a
    declared name counts when the host sets it; none reaches the container's config: the first
    reaches the agent through its launch. A variable set to ``""`` is unset. Only names are
    returned, never a value. `withheld_credentials` are the rest.
    """
    contract = task_plan.harness.contract
    route = task_plan.routes.agent
    if task_plan.task is None or contract is None or not contract.credential_variables or not is_direct(route):
        return None
    return inherited_credentials(contract.credential_variables, route, environ)


def withheld_credentials(task_plan: TaskPlan, environ: Mapping[str, str]) -> tuple[str, ...]:
    """The declared credential variables after the first, which the agent must not see: on a local
    driver it inherits them and the launch blanks them; on docker none reaches the container."""
    found = agent_credentials(task_plan, environ)
    return found[1:] if found else ()


async def grade_environment_for_artifacts(spec: EnvSpec, *, image: str, recorded_digest: str | None) -> Environment:
    """A started container of the recorded image over a stored workspace (a copy of `artifacts/`).

    What `evaluate <run_dir>` and `run --resume` grade in. The caller stops it.

    Raises:
        GradeRefusedError: the image is not the one the run executed in.
        EnvError: the container could not be started.
    """
    env = DockerEnvironment(spec, image=image)
    await env.start()
    try:
        check_image_digest(recorded_digest, env.image_digest)
    except Exception:
        await env.stop()
        raise
    return env


def check_image_digest(recorded: str | None, actual: str | None) -> None:
    """Refuse a detached grade in an image that is not the executed one; an unknown digest passes.

    A grade in a different image is a grade of a different environment, and the difference is
    invisible in the result.

    Raises:
        GradeRefusedError: the digests differ.
    """
    if recorded is None or actual is None or recorded == actual:
        return
    raise GradeRefusedError(
        f"the run executed in image {recorded} but this grade would run in {actual}. "
        + "Pass --allow-host-grading to grade on the host instead; it is stamped on the record."
    )
