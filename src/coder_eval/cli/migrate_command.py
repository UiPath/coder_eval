"""``coder-eval migrate``: convert a run directory of coder-eval 0.12 or earlier into the current layout."""

from pathlib import Path
from typing import Annotated

import typer

from coder_eval.cli.console import exits_on, session_of
from coder_eval.cli.summary import echo_failures, tally_line
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.run_layout import RunStoreError, is_run_root
from coder_eval.reports.publish import publish


VNEXT_SUFFIX = "-vnext"

INCOMPLETE_EXIT = 1
"""Something the old run held did not migrate: a torn record, a replicate with no directory, or two
directories for one replicate."""

REFUSED_EXIT = 2
"""Nothing was written: the source is already in the current layout, the destination already holds
something or is inside the old run, or the store refused the plan (a directory name that not
every host can hold)."""


def migrate(
    ctx: typer.Context,
    old_run_dir: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=False,
            dir_okay=True,
            readable=True,
            help="A run directory that coder-eval 0.12 or earlier wrote.",
        ),
    ],
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Where to write the migrated run. Default: <OLD_RUN_DIR>-vnext beside it."),
    ] = None,
) -> None:
    """Convert a run directory of coder-eval 0.12 or earlier into the current record layout.

    Every replicate's `task.json` becomes an `execution.json`, a `trajectory.json` and, when the
    old run graded it, a `grades.jsonl` line, and the run gets one `plan.json` and one `run.json`.
    A replicate that cannot be read is kept as a quarantined row rather than dropped, and the
    command exits 1 so a script notices. Exit 2 means nothing was written at all.

    The records, the plan and the copied logs are redacted as a run's are; the copied
    workspace is not. A migrated run is as sensitive as the one it came from.
    """
    if is_run_root(old_run_dir):
        typer.echo(
            f"{old_run_dir} is already in the current layout (it has plan.json); there is nothing to migrate", err=True
        )
        raise typer.Exit(code=REFUSED_EXIT)
    destination = out or old_run_dir.parent / f"{old_run_dir.name}{VNEXT_SUFFIX}"
    if destination.resolve().is_relative_to(old_run_dir.resolve()):
        typer.echo(f"{destination} is inside the run it would copy ({old_run_dir})", err=True)
        raise typer.Exit(code=REFUSED_EXIT)
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        typer.echo(f"{destination} already exists and is not empty", err=True)
        raise typer.Exit(code=REFUSED_EXIT)

    with exits_on(RunStoreError, code=REFUSED_EXIT):
        result = migrate_run(old_run_dir, destination, redactor=session_of(ctx).redactor)
    quarantined = sum(1 for row in result.index.rows if row.quarantine is not None)
    typer.echo(tally_line(result.index))
    echo_failures(publish(result.store, result.index))
    if result.absent:
        typer.echo(f"{len(result.absent)} replicate(s) the old index lists have no directory to migrate", err=True)
    if result.shadowed:
        typer.echo(
            f"{len(result.shadowed)} old replicate director(y/ies) address a key another directory already has; "
            + "skipped",
            err=True,
        )
    typer.echo(str(destination))
    if quarantined or result.absent or result.shadowed:
        raise typer.Exit(code=INCOMPLETE_EXIT)


__all__ = ["migrate"]
