"""The grade environment: where the checkers run, and what the grading material may reach.

The boundary this module holds is that the material is not in the agent's environment while the
agent runs. It arrives here, after the reap and the sweep, as a read-only copy under the scratch
directory, and leaves with `close()`. `post_run` runs only through `post_run_after_grade`, after
the staged reference path is removed again.

`prepare_grade` takes a `SweepReport` it never reads. The signature is the enforcement: a grade
that has not swept is not a grade this design offers, and a required argument is cheaper to hold
than a rule in prose.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker_args import CONTAINER_PATHSEP
from coder_eval.env.protocol import EnvError, Environment, SweepReport
from coder_eval.env.workspace import EnvWorkspace, apply_step, post_run_step
from coder_eval.kernel.cancel import finished
from coder_eval.kernel.digests import digest_tree
from coder_eval.schema.inputs.container_paths import PLUGIN_DIRS_VAR, REFERENCE_DIR_VAR, REFERENCES_SUBDIR
from coder_eval.schema.inputs.sandbox import GradeIsolation
from coder_eval.schema.records.grade import Integrity
from coder_eval.schema.records.plan import TaskPlan


logger = logging.getLogger(__name__)


READ_ONLY_MODE = 0o555
"""Files arrive read-only. Not a control against root -- it turns an accidental write by a
checker's own command into an error, rather than a silent edit of the material the next
replicate grades against."""


UNSTAGED_MATERIAL_PATH = "/coder-eval-grading-material-is-not-staged-between-turns"
"""What `$REFERENCE_DIR` names when nothing is staged. Nothing creates it, so a
command that uses it fails, where an unset variable would expand to ``""`` and turn
``"$REFERENCE_DIR"/.`` into ``/.``."""


CHECKER_ENV: Final[Mapping[str, str]] = {"PYTHONDONTWRITEBYTECODE": "1"}
"""In every criterion command's environment. A checker that imports a helper from the staged
reference would otherwise write `__pycache__` into it, and `verify_reference` would refuse the
grade."""


@dataclass(frozen=True)
class GradeMaterial:
    """What a grade is allowed to see besides the workspace: the task's reference, which may be absent."""

    reference_dir: Path | None = None


@dataclass
class GradeEnvironment:
    """A prepared place to grade in, and what the criteria are told about it."""

    env: Environment
    workspace: EnvWorkspace
    criterion_env: dict[str, str] = field(default_factory=dict)
    diff: asyncio.Task[list[str] | None] | None = None
    reference_digest: str | None = None
    host_reference: Path | None = None
    staged_reference: str | None = None
    staged: tuple[str, ...] = ()
    owns_env: bool = False
    _closed: bool = False

    async def close(self) -> None:
        """Remove the copies and, under `fresh`, stop the environment this made. Idempotent.

        Removal first and always, every copy even after one fails: a failed `stop()` must not
        leave the material behind, and a half-staged environment still has something to take
        away.

        Raises:
            EnvError: a copy could not be removed; the first such failure, after every attempt.
        """
        if self._closed:
            return
        self._closed = True
        failure: Exception | None = None
        try:
            for path in self.staged:
                try:
                    await self.env.remove(path)
                except Exception as exc:  # noqa: BLE001 reason: re-raised below, after the other copies docs/adr/0012-the-grade-environment.md
                    failure = failure or exc
        finally:
            try:
                await _settle(self.diff)
            finally:
                if self.owns_env:
                    await self.env.stop()
        if failure is not None:
            raise failure

    async def integrity(self) -> Integrity | None:
        """The integrity record, once the diff has finished; ``None`` when nothing measured it.

        Raises:
            EnvError: the diff was cancelled. A failed diff re-raises its own exception. Only
                here: a command and `close()` do not raise it.
        """
        if self.diff is None:
            return None
        await _settle(self.diff)
        if self.diff.cancelled():
            raise EnvError("the integrity diff was cancelled")
        return Integrity(toolset="grader_layer", changed_outside_workspace=self.diff.result())


async def _settle(diff: asyncio.Task[list[str] | None] | None) -> None:
    """Wait for the diff to end, without cancelling it and without raising its failure.

    A cancel of the caller still raises here; a cancel of the diff alone does not.
    """
    if diff is None:
        return
    await asyncio.wait({diff})
    if not diff.cancelled():
        _ = diff.exception()


async def prepare_grade(
    env: Environment,
    build: WorkspaceBuild,
    material: GradeMaterial,
    *,
    swept: SweepReport,
    isolation: GradeIsolation = "same",
    final: bool = True,
    integrity: bool = False,
) -> GradeEnvironment:
    """Bring the grading material into an environment the agent has stopped running in.

    ``swept`` is the caller's proof that the agent's process tree is gone. It is required and
    unread: see the module docstring. A ``final`` grade stages the material; with ``integrity`` on a
    grader layer it also measures the integrity diff: it starts at once, as a task, and runs while
    the material is staged and read; `GradeEnvironment.integrity()` waits for it. A between-turns
    check (``final=False``) copies nothing in, ``REFERENCE_DIR`` names `UNSTAGED_MATERIAL_PATH`
    (``host_reference`` is still set), and takes no diff. Every grade gets ``PLUGIN_DIRS`` when the
    build stages a plugin (ADR 0012#grade-command-gets-plugin).

    Raises:
        EnvError: the environment could not be restored, or the staging failed (the
            staging error; a removal that also failed is logged).
    """
    _ = swept
    diff = asyncio.create_task(env.diff()) if final and integrity and env.capabilities.grader_layer else None
    try:
        graded, owns = await _environment_for(env, isolation)
    except BaseException:
        await finished(_settle(diff))
        raise
    prepared = GradeEnvironment(
        env=graded,
        workspace=EnvWorkspace(graded, _rebased(build, graded), commands_after=diff),
        criterion_env={**CHECKER_ENV, **_plugin_dirs(graded, build)},
        diff=diff,
        host_reference=material.reference_dir,
        owns_env=owns,
    )
    if not final:
        prepared.criterion_env[REFERENCE_DIR_VAR] = UNSTAGED_MATERIAL_PATH
        return prepared
    try:
        await _stage(prepared, material)
    except BaseException:
        try:
            await finished(prepared.close())
        except Exception:
            logger.exception("the failed staging could not remove its grading material")
        raise
    return prepared


async def _environment_for(env: Environment, isolation: GradeIsolation) -> tuple[Environment, bool]:
    """The environment to grade in, and whether this call now owns it."""
    if isolation == "same":
        return env, False
    restored = await env.restored()
    try:
        await restored.start()
    except BaseException:
        await finished(restored.stop())
        raise
    return restored, True


def _plugin_dirs(env: Environment, build: WorkspaceBuild) -> dict[str, str]:
    """``PLUGIN_DIRS`` for ``build``'s plugin folders in ``env``, in declaration order; nothing when no
    plugin is staged. A folder whose path holds the separator is named as it is, as in ``PATH``."""
    if not build.plugin_dirs:
        return {}
    separator = CONTAINER_PATHSEP if env.capabilities.isolation == "container" else os.pathsep
    return {PLUGIN_DIRS_VAR: separator.join(build.plugin_dirs)}


def _rebased(build: WorkspaceBuild, graded: Environment) -> WorkspaceBuild:
    """``build`` as the grade environment sees it.

    A restored environment has its own roots, and a `Workspace` built on the executed run's paths
    would read the wrong directory.

    `replace`, not a field-by-field rebuild: a field added to `WorkspaceBuild` later would be
    dropped by the second, and only under `grade_isolation: fresh`, with no error to find it by.
    """
    return replace(
        build,
        root=graded.workspace_root,
        scratch=graded.scratch_root,
        path_prepend=list(build.path_prepend),
        installed_tools=dict(build.installed_tools),
    )


async def _stage(prepared: GradeEnvironment, material: GradeMaterial) -> None:
    """Copy the reference in read-only and name it in ``criterion_env``."""
    if material.reference_dir is None:
        return
    remote = staged_reference_path(prepared.env)
    await prepared.env.remove(remote)
    # Recorded BEFORE the upload: an upload that fails part way still left files behind, and
    # `close()` on the failure path would otherwise walk away from a reference copy sitting in the
    # execute container.
    prepared.staged = (remote,)
    await prepared.env.upload(material.reference_dir, remote, mode=READ_ONLY_MODE)
    prepared.criterion_env[REFERENCE_DIR_VAR] = remote
    prepared.reference_digest = await asyncio.to_thread(digest_tree, material.reference_dir)
    prepared.staged_reference = remote


def staged_reference_path(env: Environment) -> str:
    """Where a final grade stages the reference in ``env``."""
    return f"{env.scratch_root}/{REFERENCES_SUBDIR}"


async def post_run_after_grade(env: Environment, build: WorkspaceBuild, task_plan: TaskPlan) -> None:
    """Remove the staged reference (again, because the grade's own `close()` can have failed), then run
    the task's ``post_run``. Never raises for either."""
    try:
        await env.remove(staged_reference_path(env))
    except EnvError as exc:
        logger.error("%s: the grading material could not be removed, so post_run is skipped: %s", task_plan.key, exc)
        return
    try:
        await apply_step(env, build, post_run_step(task_plan))
    except Exception:
        logger.exception("post_run failed; the outcome stands")


async def verify_reference(prepared: GradeEnvironment) -> None:
    """Check the STAGED reference is the tree the source was, where the agent could reach it.

    The copy is digested, against the digest taken from the source when it was staged. That
    catches a copy that arrived wrong as well as one edited afterwards; digesting the source
    instead would only repeat what Detector A already asserts about the authored tree.

    Local only. Under docker the copy is inside a container that was swept before the copy was
    made, and the host original was never in the container at all; locally the copy and the
    agent's workspace are directories on one filesystem, and this is the only thing between them.

    Raises:
        EnvError: the reference changed during grading.
    """
    if prepared.env.capabilities.isolation != "none" or prepared.staged_reference is None:
        return
    current = await asyncio.to_thread(digest_tree, Path(prepared.staged_reference))
    if current != prepared.reference_digest:
        raise EnvError(
            f"reference modified during grading: {prepared.staged_reference} was staged as "
            + f"{prepared.reference_digest}, is now {current}"
        )
