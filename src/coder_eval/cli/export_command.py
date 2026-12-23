"""``coder-eval export``: a task, resolved, written as another framework's task directory.

One target today, ``--format harbor``. Without ``-e`` the task files must plan exactly one
entry, written to ``-o``; with ``-e`` every plan entry is written to
``<output>/<variant>/<task>/<NN>/`` and an entry that cannot export is a skip.
"""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from coder_eval import __version__
from coder_eval.cli.console import compiled_or_exit, exits_on, session_of
from coder_eval.cli.options import FrameworkFormat
from coder_eval.cli.task_files import expand_task_files
from coder_eval.pipeline.redact import InlineCredentialError, refuse_inline_credentials
from coder_eval.pipeline.run_layout import RunStoreError
from coder_eval.pipeline.session import Session
from coder_eval.reports.harbor.experiment import ExportCollisionError, render_experiment
from coder_eval.reports.harbor.packager import (
    EXPORT_MARKER,
    CriteriaNotExportableError,
    TaskNotExportableError,
    render_export,
)
from coder_eval.reports.harbor.paths import WHEELS_DIR
from coder_eval.reports.harbor.write import UnsafeExportPathError, write_tree
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan


def export(
    ctx: typer.Context,
    task_files: Annotated[
        list[Path],
        typer.Argument(help="The coder-eval task YAML(s) to export (glob patterns allowed with --experiment)."),
    ],
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output", "-o", file_okay=False, help="Directory to write the exported task(s) into (created if missing)."
        ),
    ],
    experiment: Annotated[
        Path | None,
        typer.Option(
            "--experiment",
            "-e",
            exists=True,
            dir_okay=False,
            help=(
                "Experiment definition YAML. Resolves every (task, variant, replicate[, dataset row]) combination "
                "as `coder-eval run -e` does, and exports each as its own Harbor directory under --output."
            ),
        ),
    ] = None,
    export_format: Annotated[FrameworkFormat, typer.Option("--format", help="Target format.")] = FrameworkFormat.HARBOR,
) -> None:
    """Export a coder-eval task (or task x experiment.yaml variants) to another framework's directory format.

    Examples:
        coder-eval export tasks/my_task.yaml -o dist/harbor/my_task --format harbor
        coder-eval export tasks/my_task.yaml -e experiments/model-comparison.yaml -o dist/harbor/my_experiment
    """
    session = session_of(ctx)
    if experiment is not None:
        _export_experiment(task_files, experiment, output_dir, session=session, export_format=export_format)
        return
    if len(task_files) != 1:
        _fail("Without --experiment, pass exactly one task YAML.")
    plan = _compiled(task_files, session=session, experiment=None)
    if plan.skipped and not plan.tasks:
        _fail("; ".join(f"{skip.path}: {skip.reason}" for skip in plan.skipped))
    if len(plan.tasks) != 1:
        _fail(f"{task_files[0]} plans {len(plan.tasks)} entries; pass -e to export each one")
    try:
        tree = render_export(plan.tasks[0], version=__version__, environ=session.plan_environ)
        write_tree(tree, output_dir)
    except (TaskNotExportableError, CriteriaNotExportableError, UnsafeExportPathError, OSError) as exc:
        _fail(str(exc))
    typer.echo(f"Exported {task_files[0]} -> {output_dir} (format: {export_format})")
    _warn(tree.warnings + _source_warnings())


def _export_experiment(
    task_files: list[Path],
    experiment: Path,
    output_dir: Path,
    *,
    session: Session,
    export_format: FrameworkFormat,
) -> None:
    """One Harbor task per plan entry at ``<output>/<variant>/<task>/<NN>/``; exit 1 when none exported."""
    plan = _compiled(expand_task_files(task_files), session=session, experiment=experiment)
    try:
        result = render_experiment(plan, output_dir, version=__version__, environ=session.plan_environ)
        for directory, tree in result.exported:
            write_tree(tree, directory)
            typer.echo(f"Exported -> {directory} (format: {export_format})")
    except (RunStoreError, ExportCollisionError, UnsafeExportPathError, OSError) as exc:
        _fail(str(exc))
    if result.exported:
        _warn(
            tuple(dict.fromkeys(warning for _, tree in result.exported for warning in tree.warnings))
            + _source_warnings()
        )
    for skip in result.skipped:
        typer.echo(f"warning: skipped {skip.key.label}: {skip.reason}", err=True)
    for skip in plan.skipped:
        typer.echo(f"warning: skipped task file {skip.path}: {skip.reason}", err=True)
    written = {directory.resolve() for directory, _ in result.exported}
    for stale in sorted(marker.parent for marker in output_dir.rglob(EXPORT_MARKER.name)):
        if stale.resolve() not in written:
            typer.echo(f"warning: {stale} is from an earlier export and is not part of this one", err=True)
    typer.echo(
        f"{len(result.exported)} directories exported, {len(result.skipped)} plan entries skipped, "
        + f"{len(plan.skipped)} task file(s) marked skip: true."
    )
    if not result.exported:
        raise typer.Exit(1)


def _compiled(task_files: list[Path], *, session: Session, experiment: Path | None) -> Plan:
    """The plan, lenient as ``plan`` is by default and for another host, so a docker task compiles
    on any host (ADR 0010#docker-needs-a-posix); exit 1 when it does not compile or holds a
    credential inline, which an exported task would carry in its text."""
    options = PlanOptions(environ=session.plan_environ, cwd=Path.cwd(), for_this_host=False)
    plan = compiled_or_exit(task_files, session=session, experiment=experiment, options=options)
    with exits_on(InlineCredentialError):
        refuse_inline_credentials(plan, session.redactor)
    return plan


def _installed_from_index() -> bool:
    """True when coder-eval came from a package index (ADR 0002#export-warns-off-index).

    PEP 610 writes ``direct_url.json`` for each direct-URL install: editable, path, wheel file, VCS."""
    try:
        return importlib.metadata.distribution("coder-eval").read_text("direct_url.json") is None
    except importlib.metadata.PackageNotFoundError:
        return False


def _source_warnings() -> tuple[str, ...]:
    if _installed_from_index():
        return ()
    return (
        f"this coder-eval was not installed from PyPI, and the export installs coder-eval=={__version__} "
        + "from PyPI: build the wheels into the export before Harbor builds it: "
        + f"uv build --all-packages --wheel -o <export>/environment/{WHEELS_DIR}",
    )


def _warn(warnings: tuple[str, ...]) -> None:
    for warning in warnings:
        typer.echo(f"warning: {warning}", err=True)


def _fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)
