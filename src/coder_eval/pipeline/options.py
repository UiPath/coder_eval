"""`RunOptions`: what `run`, `execute` and `evaluate` hand the pipeline beyond the plan (arch#cli-compatibility-map).

The one declaration of the run inputs; the commands differ by ``phases`` alone (`evaluate` of a stored
run is `GRADE_ONLY`). What the CLI
consumes itself — the task files, ``-e``, ``--stream``, ``-v``, ``--log-file`` — is not here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from coder_eval.resolve.options import PlanOptions


type RunPhase = Literal["execute", "grade"]

EXECUTE_AND_GRADE: frozenset[RunPhase] = frozenset({"execute", "grade"})
EXECUTE_ONLY: frozenset[RunPhase] = frozenset({"execute"})
GRADE_ONLY: frozenset[RunPhase] = frozenset({"grade"})


class RunOptions(BaseModel):
    """The run inputs the phases read. Frozen; a misspelled option is refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan: PlanOptions = Field(default_factory=PlanOptions, description="What `compile_plan` resolves the plan with.")
    phases: frozenset[RunPhase] = Field(
        default=EXECUTE_AND_GRADE,
        description="`run` is execute and grade; `execute` grades nothing; `evaluate` of a stored run only grades.",
    )
    run_dir: Path | None = Field(default=None, description="`--run-dir`; None makes `<runs_dir>/<run_id>`.")
    resume: bool = Field(default=False, description="`--resume`: keep what the run directory already holds.")
    retry_errors: bool = Field(
        default=False, description="`--retry-errors`: with --resume, execute again every row in an error bucket."
    )
    allow_host_grading: bool = Field(
        default=False, description="`--allow-host-grading`: grade a docker row on the host (resume or evaluate)."
    )
    workspace_dir: Path | None = Field(
        default=None, description="`--workspace-dir`: run the one planned tempdir task in this directory."
    )

    @model_validator(mode="after")
    def _refuse_what_the_baseline_refused(self) -> Self:
        """The combinations 0.12.7's CLI refused, in its words, and a retry with nothing to retry in."""
        if self.resume and self.run_dir is None:
            raise ValueError("--resume requires --run-dir pointing at the run to continue.")
        if self.retry_errors and not self.resume:
            raise ValueError("--retry-errors requires --resume.")
        if self.allow_host_grading and not (self.resume or self.phases == GRADE_ONLY):
            raise ValueError(
                "--allow-host-grading applies to --resume only (it decides how an executed-but-ungraded "
                + "row is graded). A fresh `run` grades inside the driver the task asks for."
            )
        return self
