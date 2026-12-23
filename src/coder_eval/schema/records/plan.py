"""``plan.json``: the config record, written once, read by every phase after it.

Resolution runs once and the phases trust its output, so everything a run was configured to do
lives here and nothing downstream copies it — :class:`~coder_eval.schema.records.execution.PlanRef`
points back with the digest :func:`plan_digest` produces.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Literal, Self, cast

from pydantic import Field, field_validator, model_validator

from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.routing import ApiRoute
from coder_eval.schema.inputs.sandbox import SandboxDriverName
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import Part, Record, ReplicateKey, Stamp
from coder_eval.schema.records.extension import HarnessRef


LineageSource = Literal["default", "task", "experiment-defaults", "variant", "cli", "mutation"]
"""The five config layers, plus ``mutation`` for a value a mutation rewrote."""


class LineageEntry(Part):
    """Which layer supplied one resolved value."""

    value: Any = Field(default=None, description="The value that layer set.")
    source: LineageSource = Field(description="The layer it came from.")
    source_detail: str | None = Field(default=None, description="Which file or flag within that layer.")


class StagedPlugins(Part):
    """What the plan offered a replicate: the authored roots, and a content digest per skill.

    The staged tree itself is an execute-time fact; the execution record holds its root.
    """

    sources: list[str] = Field(
        default_factory=list, description="The resolved authored plugin roots, in declaration order."
    )
    skills_offered: list[str] = Field(default_factory=list, description="Skill names the agent was offered.")
    digests: dict[str, str] = Field(default_factory=dict, description="Skill name -> content digest.")


class Routes(Part):
    """Where each of the three kinds of LLM call goes. ``None`` means coder-eval routes no such call: the
    call never happens, or the harness uses its own provider settings."""

    agent: ApiRoute | None = Field(default=None, description="The subject agent's route.")
    judge: ApiRoute | None = Field(default=None, description="The judge criteria's route.")
    simulator: ApiRoute | None = Field(default=None, description="The simulated user's route.")


class ImageRef(Part):
    """The container image a replicate runs in."""

    name: str = Field(description="The image name and tag.")
    digest: str | None = Field(default=None, description="The digest, when the image is already built.")


class SkippedTask(Part):
    """A task YAML excluded from the run: ``skip: true``, or, in a run planned before a file the
    loader could not read became a refusal, that file."""

    path: str = Field(description="Path to the task YAML that was excluded.")
    reason: str = Field(description="Why: the ``skip: true`` marker and the task id, or the old run's reason.")


class IgnoredInput(Part):
    """One input the plan ignored instead of refusing: a legacy task key, an agent field or a run
    limit the harness cannot honour.
    """

    path: str = Field(
        description="The top-level key, the dotted field, or `agent.allowed_tools.<entry>` for one dropped list entry."
    )
    value: Any = Field(default=None, description="The value that was set.")
    layer: LineageSource | None = Field(default=None, description="The layer that set it, when it is known.")
    reason: str = Field(description="Why it has no effect: the reason the `--strict` refusal gives.")


class TaskPlan(Part):
    """One planned replicate: the resolved task and everything the phases need to run it."""

    key: ReplicateKey = Field(description="Which replicate this entry plans.")
    task: TaskDefinition | None = Field(
        default=None, description="The resolved task; None when the entry did not resolve."
    )
    load_error: str | None = Field(
        default=None,
        description=(
            "Why the entry did not resolve: the plan's refusal text, or the migrated record that could not be "
            "read; None when the task resolved."
        ),
    )
    authored: dict[str, Any] = Field(default_factory=dict, description="What the task YAML itself said.")
    source_yaml: str | None = Field(default=None, description="The raw YAML text of the task file.")
    source_file: str | None = Field(
        default=None, description="The task YAML's path, its directory made real (absolute, links resolved)."
    )
    lineage: dict[str, LineageEntry] = Field(default_factory=dict, description="Dotted field path -> its layer.")
    harness: HarnessRef = Field(description="The harness this replicate runs on.")
    effective_model: str | None = Field(
        default=None,
        description=(
            "The model the launch pins (Harness.effective_model), computed once at plan; None when the launch "
            "pins no model, for an entry that did not resolve, and in a migrated plan."
        ),
    )
    routes: Routes = Field(default_factory=Routes, description="The agent, judge and simulator routes.")
    staged_plugins: StagedPlugins | None = Field(default=None, description="The staged plugin tree, when there is one.")
    template_digest: str | None = Field(default=None, description="A digest over the materialised templates.")
    image: ImageRef | None = Field(default=None, description="The image, under driver: docker.")
    tags: list[str] | None = Field(
        default=None,
        description=(
            "The old row's value when `migrate` sets it; the file's authored tags on an entry the plan refused, "
            "when they can be read; else None."
        ),
    )
    task_path: str | None = Field(default=None, description="Set by `migrate` only: the old row's value.")
    preservation: PreservationMode = Field(description="How the workspace is kept after the run.")
    ignored: list[IgnoredInput] = Field(
        default_factory=list,
        description="Input the plan ignored instead of refusing (lenient mode); empty under --strict.",
    )

    @model_validator(mode="after")
    def _exactly_one_of_task_or_load_error(self) -> Self:
        if (self.task is None) == (self.load_error is None):
            raise ValueError("exactly one of task or load_error must be set")
        return self

    @property
    def driver(self) -> SandboxDriverName:
        """Which environment the replicate runs in: the task's driver, ``tempdir`` when it did not load."""
        return self.task.sandbox.driver if self.task is not None else "tempdir"

    @property
    def row_task_path(self) -> str | None:
        """The path a row names: the old row's when `migrate` kept one, else the task file's."""
        return self.task_path or self.source_file

    @property
    def row_tags(self) -> list[str]:
        """The tags a row names: the old row's when `migrate` kept them, the file's authored tags when the plan
        refused the entry, else the task's."""
        if self.tags is not None:
            return list(self.tags)
        return list(self.task.tags) if self.task is not None else []

    @property
    def task_dir(self) -> Path | None:
        """The directory of the task file; ``None`` when the entry names no file."""
        return Path(self.source_file).parent if self.source_file else None


class Plan(Record):
    """Everything one run was compiled to do. Written once, never edited."""

    run_id: str = Field(description="The run identifier.")
    created_at: Stamp = Field(description="When the plan was compiled.")
    experiment_id: str = Field(description="The experiment this run belongs to, or 'default'.")
    experiment_description: str | None = Field(
        default=None, description="The experiment's description, stripped; None when it has none or it is blank."
    )
    tasks: list[TaskPlan] = Field(default_factory=list, description="One entry per planned replicate.")
    skipped: list[SkippedTask] = Field(default_factory=list, description="Task YAMLs excluded before the run.")
    max_parallel: int = Field(default=1, ge=1, description="Configured concurrency for the run.")

    @field_validator("experiment_description")
    @classmethod
    def _strip_blank_to_none(cls, value: str | None) -> str | None:
        return (value or "").strip() or None

    @field_validator("tasks", mode="after")
    @classmethod
    def _one_entry_per_key(cls, tasks: list[TaskPlan]) -> list[TaskPlan]:
        """Refuse a replicate key that two entries share: every record of a run is keyed by it."""
        seen: set[ReplicateKey] = set()
        for entry in tasks:
            if entry.key in seen:
                raise ValueError(f"the plan holds the replicate key {entry.key.label} twice")
            seen.add(entry.key)
        return tasks


_IDENTITY_FIELDS = frozenset({"run_id", "created_at"})
"""The ``Plan`` fields that two compiles without ``--resume`` always differ in."""


def plan_differences(a: Plan, b: Plan, *, limit: int = 5) -> list[str]:
    """The dotted paths of the first ``limit`` fields where two plans differ, in key order.

    ``run_id`` and ``created_at`` are left out. A list of another length is one difference, at
    the list.
    """
    found: list[str] = []

    def walk(left: object, right: object, path: str) -> None:
        if len(found) >= limit or left == right:
            return
        if isinstance(left, dict) and isinstance(right, dict):
            left_map, right_map = cast("dict[str, object]", left), cast("dict[str, object]", right)
            for key in sorted(left_map.keys() | right_map.keys()):
                walk(left_map.get(key), right_map.get(key), f"{path}.{key}" if path else key)
        elif isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
            for index, (x, y) in enumerate(zip(cast("list[object]", left), cast("list[object]", right), strict=True)):
                walk(x, y, f"{path}[{index}]")
        else:
            found.append(path)

    walk(
        a.model_dump(mode="json", exclude=set(_IDENTITY_FIELDS)),
        b.model_dump(mode="json", exclude=set(_IDENTITY_FIELDS)),
        "",
    )
    return found


def plan_digest(plan: Plan) -> str:
    """sha256 over the plan's JSON. Two equal plans hash equal; one changed field does not."""
    return hashlib.sha256(plan.model_dump_json().encode("utf-8")).hexdigest()


def variant_ids(plan: Plan) -> tuple[str, ...]:
    """The plan's variant ids, each once, in plan order."""
    return tuple(dict.fromkeys(task_plan.key.variant_id for task_plan in plan.tasks))
