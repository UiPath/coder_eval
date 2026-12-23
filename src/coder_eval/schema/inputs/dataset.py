"""``dataset:``: the rows one task fans out into. `resolve/dataset.py` does the fan-out."""

from __future__ import annotations

from typing import Any, Self

from pydantic import Field, model_validator

from coder_eval.schema.inputs.base import Input


class Dataset(Input):
    """Dataset that fans out a single task into N sub-tasks, one per row.

    Exactly one of ``rows`` (inline list of dicts) or ``paths`` (one or more
    JSONL files concatenated in declared order) must be provided. Each row
    must contain the field named by ``id_field``; that value is used as the
    stable row identifier and becomes a suffix on the task_id
    ("<task_id>/<row.id>").

    Row values are substituted into the task's ``initial_prompt`` and into
    string fields of each ``success_criteria`` entry using ``${row.<field>}``
    syntax. Substitution happens in ``task_loader.expand_dataset`` before
    variant resolution, so variants cannot override the dataset.
    """

    paths: list[str] | None = Field(
        default=None,
        description=(
            "JSONL file paths (relative to the task YAML), concatenated into a single "
            "row stream in declared order. Mutually exclusive with 'rows'."
        ),
    )
    rows: list[dict[str, Any]] | None = Field(
        default=None,
        description="Inline list of row dicts. Mutually exclusive with 'paths'.",
    )
    id_field: str = Field(
        default="id",
        description="Field in each row to use as the row identifier (default: 'id').",
    )
    sample_per_stratum: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Stratified random sample: keep up to N rows per stratum, where the stratum is the "
            "value of 'stratify_field' on each row. Strata with <= N rows are taken whole. "
            "Designed for classification datasets (e.g. activation) where the metric is computed "
            "per stratum, so a uniform sample would starve rare strata. CLI '--sample' (a flat "
            "uniform-random N over the whole dataset) overrides this when set."
        ),
    )
    stratify_field: str = Field(
        default="expected_skill",
        description="Row field whose value defines the stratum for 'sample_per_stratum' (default: 'expected_skill').",
    )
    sample_seed: int | None = Field(
        default=None,
        description=(
            "Seed for the stratified 'sample_per_stratum' draw. When None, the draw is seeded from "
            "the run id and the task id: every new run draws again, which broadens coverage for the "
            "nightly suites, and --resume of the same run draws the same rows. A --run-dir whose name "
            "has the run-id shape is the run id, so each run into a directory of that name draws the "
            "same rows. This holds whether the "
            "per-stratum count comes from YAML or the CLI --sample-per-stratum flag. Set an integer "
            "here to pin one sample across runs."
        ),
    )

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if self.paths is None and self.rows is None:
            raise ValueError("Dataset must specify either 'paths' or 'rows'")
        if self.paths is not None and self.rows is not None:
            raise ValueError("Dataset must specify only one of 'paths' or 'rows'")
        if self.paths is not None and not self.paths:
            raise ValueError("Dataset.paths must be a non-empty list")
        return self
