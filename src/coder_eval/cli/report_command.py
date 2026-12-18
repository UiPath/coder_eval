"""``coder-eval report``: render a run's report again, from its records.

It composes the index with ``RunStore.index()`` and writes no ``run.json``, so it works on a
read-only run; only the page it is asked to write touches the run directory.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.markdown import Markdown

from coder_eval.cli.console import session_of
from coder_eval.cli.options import removed_option_callback
from coder_eval.cli.summary import echo_failures
from coder_eval.pipeline.run_layout import JUNIT_XML, RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.extract import extracts
from coder_eval.reports.publish import (
    Published,
    junit_text,
    publish_pages,
    publish_variants,
    run_md_text,
    variant_md_text,
)
from coder_eval.schema.records.index import RunIndex
from coder_eval.schema.records.plan import Plan, variant_ids


HINT = "Hint: use 'coder-eval run' to create a run, or 'coder-eval migrate' to convert a run of an older release."


RebuildOption = Annotated[
    bool,
    typer.Option(
        "--rebuild",
        hidden=True,
        callback=removed_option_callback("run `coder-eval aggregate <run_dir>` to rebuild run.json and the reports"),
    ),
]


class ReportFormat(StrEnum):
    """``report --format``'s three pages."""

    MD = "md"
    HTML = "html"
    JUNIT = "junit"


def report(
    ctx: typer.Context,
    run_dir: Annotated[
        Path,
        typer.Argument(exists=True, help="Path to a run directory (e.g., runs/latest or runs/<run-id>)"),
    ],
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Output file (default: display markdown to stdout)."),
    ] = None,
    report_format: Annotated[
        ReportFormat,
        typer.Option(
            "--format",
            "-f",
            case_sensitive=False,
            help=(
                "Output format: 'md' (default markdown), 'html' (render the replicate records as HTML), "
                "'junit' (JUnit XML from run.json)."
            ),
        ),
    ] = ReportFormat.MD,
    variants: Annotated[
        list[str] | None,
        typer.Option(
            "--variant",
            metavar="ID",
            help=(
                "Render the page of this variant only; repeatable. With -f html, write <variant>/variant.html. "
                "Not with -f junit."
            ),
        ),
    ] = None,
    rebuild: RebuildOption = False,  # noqa: ARG001 — typer needs the parameter; the callback refuses it
) -> None:
    """Display or export a run report.

    The run command automatically generates a report during execution.
    This command allows you to view or export that report later.

    Examples:
        # Display latest run report
        coder-eval report runs/latest

        # Export specific run to markdown file
        coder-eval report runs/<run-id> -o summary.md

        # Write run.html, one task.html per executed replicate and one variant.html per variant
        coder-eval report runs/latest --format html

        # Display the page of one variant
        coder-eval report runs/latest --variant sonnet

        # Write the variant.html of two variants
        coder-eval report runs/latest --variant sonnet --variant opus -f html

        # Write a JUnit XML report (defaults to <run-dir>/junit.xml)
        coder-eval report runs/latest --format junit
    """
    if report_format is ReportFormat.HTML and output is not None:
        raise typer.BadParameter(
            "cannot hold HTML reports: run.html links each task.html by a relative path, "
            + "so -f html writes them into the run directory",
            param_hint="--output",
        )
    if variants and report_format is ReportFormat.JUNIT:
        raise typer.BadParameter(
            "-f junit has one testsuite per variant already; drop --variant", param_hint="--variant"
        )
    store = session_of(ctx).store(run_dir)
    try:
        chosen = _chosen_variants(store.read_plan(), variants) if variants else ()
        if chosen and report_format is ReportFormat.HTML:
            _echo_html(publish_variants(store, chosen, formats=frozenset({"html"})))
        elif chosen:
            _variant_markdown(store, chosen, output)
        elif report_format is ReportFormat.JUNIT:
            _junit(store, store.index(), output)
        elif report_format is ReportFormat.HTML:
            _html(store, store.index())
        else:
            _markdown(store, store.index(), output)
    except (RunStoreError, ValidationError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        typer.echo(HINT, err=True)
        raise typer.Exit(1) from exc
    except OSError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _chosen_variants(plan: Plan, variants: list[str]) -> tuple[str, ...]:
    """The named variants, each once, in the given order. An id the plan does not have is refused."""
    known = variant_ids(plan)
    for variant_id in variants:
        if variant_id not in known:
            raise typer.BadParameter(
                f"no variant {variant_id!r} in this run; its variants: {', '.join(known)}", param_hint="--variant"
            )
    return tuple(dict.fromkeys(variants))


def _markdown(store: RunStore, index: RunIndex, output: Path | None) -> None:
    _show(store, run_md_text(store, index, extracts(store, index)), output)


def _variant_markdown(store: RunStore, chosen: tuple[str, ...], output: Path | None) -> None:
    plan = store.read_plan()
    index = store.index(where=lambda key: key.variant_id in chosen)
    pulled = extracts(store, index)
    _show(store, "\n\n".join(variant_md_text(store, plan, index, v, pulled) for v in chosen), output)


def _show(store: RunStore, text: str, output: Path | None) -> None:
    if output is None:
        Console().print(Markdown(text))
        return
    typer.echo(f"[OK] Report saved to {store.export_file(output, text)}")


def _junit(store: RunStore, index: RunIndex, output: Path | None) -> None:
    text = junit_text(store, index, extracts(store, index))
    written = store.export_file(output, text) if output is not None else store.write_report(JUNIT_XML, text)
    typer.echo(f"[OK] JUnit report written to {written}")


def _html(store: RunStore, index: RunIndex) -> None:
    _echo_html(publish_pages(store, index, formats=frozenset({"html"})))


def _echo_html(published: Published) -> None:
    pages = [path for path in published.written if path.suffix == ".html"]
    for path in pages:
        typer.echo(f"[OK] Wrote {path}")
    typer.echo(f"Generated {len(pages)} HTML report(s)")
    echo_failures(published)
    if published.failures:
        raise typer.Exit(1)
