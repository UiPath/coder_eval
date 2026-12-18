"""``coder-eval aggregate``: rebuild a run's index from its records, and optionally the records first."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from coder_eval.cli.console import exits_on, session_of
from coder_eval.cli.interrupts import run_async
from coder_eval.cli.summary import echo_failures, tally_line
from coder_eval.pipeline.rederive import rederive
from coder_eval.pipeline.run_layout import RUN_MD, RunStoreError
from coder_eval.reports.publish import publish


def aggregate(
    ctx: typer.Context,
    run_dir: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=False,
            dir_okay=True,
            help="Run directory holding the replicates' records (e.g. runs/<run-id>).",
        ),
    ],
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            file_okay=False,
            dir_okay=True,
            help="Directory to write run.json and run.md into as well as run_dir (e.g. a merged output dir).",
        ),
    ] = None,
    rederive_records: Annotated[
        bool,
        typer.Option(
            "--rederive",
            help=(
                "Replay each replicate's stream.jsonl into trajectory.json and execution.json first "
                "(the repair path after a decoder fix). Every row is always rebuilt from the records."
            ),
        ),
    ] = False,
) -> None:
    """(Re)build run.json and run.md from each replicate's records.

    Examples:
        # Rebuild every row and the index in place
        coder-eval aggregate runs/<run-id>

        # Replay every stream and rebuild the derived records too
        coder-eval aggregate runs/<run-id> --rederive
    """
    session = session_of(ctx)
    store = session.store(run_dir)
    with exits_on(RunStoreError, ValidationError):
        if rederive_records:
            done = run_async(rederive(store, session))
            typer.echo(f"rederived {done.rebuilt}  kept {done.skipped}")
        index = store.reindex(rederive=True)
    typer.echo(tally_line(index))
    published = publish(store, index)
    echo_failures(published)
    if output is not None:
        typer.echo(str(store.export_index(output)))
        if published.run_md is not None:
            typer.echo(str(store.export_file(output / RUN_MD, published.run_md)))
