"""``PlanOptions``: everything a caller supplies to ``compile_plan`` that is not a file.

It holds only the fields that reach resolution — the run directory, grading and verbosity are
pipeline and CLI concerns. ``environ`` and ``cwd`` are here so ``compile_plan`` stays pure: the
CLI passes the session's credential-free environ and ``Path.cwd()`` once, and a test passes its
own.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from coder_eval.schema.inputs.enums import ApiBackend, PreservationMode


def resolve_preservation_mode(explicit: PreservationMode | None, driver: str) -> PreservationMode:
    """The effective preservation mode: an explicit choice, else the driver's default.

    ``docker`` writes straight to the bind-mounted artifacts directory, avoiding a cross-mount
    copy; every other driver keeps the run off the run directory, so a parent ``node_modules``
    cannot contaminate Node's tool resolution.
    """
    if explicit is not None:
        return explicit
    return PreservationMode.DIRECT_WRITE if driver == "docker" else PreservationMode.MOVE_ON_WRITE


class PlanOptions(BaseModel):
    """The run inputs that reach ``compile_plan``.

    ``extra="forbid"`` keeps a misspelled option loud; frozen because compiling a plan is pure.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    overrides: Mapping[str, Any] = Field(
        default_factory=dict, description="Layer-5 overrides, dotted path -> typed value."
    )
    agent_type: str | None = Field(default=None, description="The `--type` kind, for every task.")
    repeats: int | None = Field(default=None, ge=1, description="Replicates per (task, variant).")
    max_rows: int | None = Field(default=None, ge=1, description="`--sample`: cap rows per dataset task.")
    sample_per_stratum: int | None = Field(default=None, ge=1, description="Cap rows per stratum.")
    include_tags: frozenset[str] | None = Field(default=None, description="Keep only tasks carrying one of these.")
    exclude_tags: frozenset[str] | None = Field(default=None, description="Drop tasks carrying one of these.")
    include_skipped: bool = Field(default=False, description="Resolve tasks marked `skip: true` too.")
    preservation_mode: PreservationMode | None = Field(
        default=None, description="Explicit preservation; None derives it from the driver."
    )
    max_parallel: int = Field(default=1, ge=1, description="Configured concurrency for the run.")
    backend: ApiBackend | None = Field(default=None, description="Overrides `Settings.api_backend` for this plan.")
    environ: Mapping[str, str] = Field(
        default_factory=dict, description="The mapping `$VAR` in a YAML path expands from."
    )
    cwd: Path = Field(default=Path(), description="What a relative task file resolves against.")
    strict: bool = Field(
        default=False,
        description=(
            "Refuse the inputs lenient mode ignores: the legacy task keys and the agent fields and run limits "
            "a harness cannot honour."
        ),
    )
    for_this_host: bool = Field(
        default=True,
        description=(
            "False for `export`: the plan runs on another host, so a docker task is not refused on a Windows host "
            + "(ADR 0010#docker-needs-a-posix)."
        ),
    )
    refusals_as_rows: bool = Field(
        default=False,
        description=(
            "True for `run` and `execute`: a task file the plan refuses becomes one unresolved entry per variant, "
            + "and the other files still plan."
        ),
    )
