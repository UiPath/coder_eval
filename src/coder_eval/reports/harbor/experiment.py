"""``coder-eval export -e``: one Harbor task per plan entry, laid out as a run directory is.

Harbor has no variant: an experiment of N variants over M tasks, with repeats and dataset rows,
becomes one independent task directory per plan entry, at ``replicate_dir(out_dir, key)``. An
entry that cannot export is a skip with its reason, so one bad variant does not stop the rest;
a path that would leave ``out_dir`` stops the whole export before anything is written.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from coder_eval.pipeline.run_layout import replicate_dir
from coder_eval.reports.harbor.packager import (
    CriteriaNotExportableError,
    ExportTree,
    TaskNotExportableError,
    render_export,
)
from coder_eval.resolve.plan import Plan
from coder_eval.schema.records.common import ReplicateKey


class ExportCollisionError(Exception):
    """Two plan entries would share one export directory."""


@dataclass(frozen=True)
class SkippedExport:
    """One plan entry that was not exported, and why."""

    key: ReplicateKey
    reason: str


@dataclass(frozen=True)
class ExperimentExport:
    """Every entry's tree with the directory it goes to, and every entry skipped."""

    exported: list[tuple[Path, ExportTree]]
    skipped: list[SkippedExport]


def render_experiment(plan: Plan, out_dir: Path, *, version: str, environ: Mapping[str, str]) -> ExperimentExport:
    """One tree per exportable plan entry, at ``<out_dir>/<variant>/<task>/<NN>/``.

    Raises:
        RunStoreError: a variant or task id would address a path outside ``out_dir``.
        ExportCollisionError: two entries address one directory on a case-insensitive filesystem.
    """
    targets = [replicate_dir(out_dir, entry.key) for entry in plan.tasks]
    folded = [target.as_posix().casefold() for target in targets]
    if len(set(folded)) != len(folded):
        raise ExportCollisionError(f"two plan entries under {out_dir} differ only in case; rename a variant or task")
    exported: list[tuple[Path, ExportTree]] = []
    skipped: list[SkippedExport] = []
    for entry, target in zip(plan.tasks, targets, strict=True):
        try:
            tree = render_export(entry, version=version, environ=environ)
        except (TaskNotExportableError, CriteriaNotExportableError) as exc:
            skipped.append(SkippedExport(entry.key, str(exc)))
        else:
            exported.append((target, tree))
    return ExperimentExport(exported=exported, skipped=skipped)
