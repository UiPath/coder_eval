"""The ``coder-eval`` command line: `init`, `run`, `execute`, `plan`, `evaluate`, `report`, `aggregate`, `migrate`,
`export` and `harbor`.
"""

import logging
import os
from typing import Annotated

import typer
from pydantic import ValidationError

from coder_eval import __version__
from coder_eval.cli.aggregate_command import aggregate
from coder_eval.cli.console import configure_logging, first_message, redact_output
from coder_eval.cli.evaluate_command import evaluate
from coder_eval.cli.export_command import export
from coder_eval.cli.harbor_command import harbor_app
from coder_eval.cli.init_command import init
from coder_eval.cli.migrate_command import migrate
from coder_eval.cli.plan_command import plan
from coder_eval.cli.report_command import report
from coder_eval.cli.run_command import execute_tasks, run_tasks
from coder_eval.cli.telemetry import flush_telemetry, init_telemetry, track_command
from coder_eval.grading.registry import criteria
from coder_eval.harness.registry import load_harnesses
from coder_eval.kernel.entry_points import warn_legacy_plugin_group
from coder_eval.pipeline.session import Session
from coder_eval.schema.settings import Settings, environment_names


app = typer.Typer(name="coder-eval", help="A framework for evaluating AI coding agents", add_completion=False)

COMMANDS = (
    ("init", init),
    ("run", run_tasks),
    ("execute", execute_tasks),
    ("plan", plan),
    ("evaluate", evaluate),
    ("report", report),
    ("aggregate", aggregate),
    ("migrate", migrate),
    ("export", export),
)
"""Each top-level command and the name its usage event carries (``CoderEval.Cli.<name>``)."""

for name, command in COMMANDS:
    app.command(name)(track_command(name)(command))
app.add_typer(harbor_app, name="harbor")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"coder-eval {__version__}")
        raise typer.Exit


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    version: Annotated[  # noqa: ARG001 — typer needs the parameter; _version_callback does the work
        bool,
        typer.Option(
            "--version",
            help="Show the installed coder-eval version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """A framework for evaluating AI coding agents"""
    load_harnesses()
    try:
        session = Session.from_environ(os.environ)
    except ValidationError as exc:
        typer.echo(_setting_error(exc), err=True)
        raise typer.Exit(2) from exc
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    ctx.obj = session
    redact_output(session.redactor)
    configure_logging(session, verbose=0, log_file=None, floor=logging.WARNING)
    criteria()
    warn_legacy_plugin_group()
    init_telemetry(session.settings, version=__version__)
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit


def _setting_error(error: ValidationError) -> str:
    """``<VARIABLE>: <message>`` for the first refused setting; the message alone for a field `Settings` lacks."""
    loc = error.errors()[0]["loc"]
    field = str(loc[0]) if loc else ""
    if field not in Settings.model_fields:
        return first_message(error)
    return f"{' or '.join(environment_names(field, Settings.model_fields[field]))}: {first_message(error)}"


def main() -> None:
    try:
        app()
    finally:
        flush_telemetry()


__all__ = ["app", "main"]
