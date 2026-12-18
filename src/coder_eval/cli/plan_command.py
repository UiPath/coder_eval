"""``coder-eval plan``: resolve every task without running anything."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from coder_eval.cli.console import session_of
from coder_eval.cli.options import (
    BackendOption,
    DriverOption,
    ExperimentOption,
    ModelOption,
    RepeatsOption,
    SetOption,
    StrictOption,
    TypeOption,
)
from coder_eval.cli.run_command import plan_options
from coder_eval.cli.task_files import task_files_or_default
from coder_eval.pipeline.compile import ExperimentLoadError, PlanRefusedError, compile_tasks
from coder_eval.pipeline.redact import InlineCredentialError, refuse_inline_credentials
from coder_eval.resolve.render import render_plan


def plan(
    ctx: typer.Context,
    task_files: Annotated[
        list[Path] | None,
        typer.Argument(
            help="Path(s) to task YAML file(s) to validate. Defaults to every task under tasks/ in a source checkout."
        ),
    ] = None,
    experiment: ExperimentOption = None,
    strict: StrictOption = False,
    agent_type: TypeOption = None,
    model: ModelOption = None,
    set_overrides: SetOption = None,
    driver: DriverOption = None,
    backend: BackendOption = None,
    repeats: RepeatsOption = None,
) -> None:
    """Resolve task files without executing them.

    It reports what each replicate would run: the resolved agent config and the layer that set
    each field, the harness contract check, the routes, the pricing, the offered skills and any
    warning. It exits non-zero when a task asks for something the run cannot honour.
    """
    session = session_of(ctx)
    options = plan_options(
        model=model,
        driver=driver,
        agent_type=agent_type,
        set_overrides=set_overrides,
        backend=backend,
        repeats=repeats,
        environ=session.plan_environ,
        cwd=Path.cwd(),
        strict=strict,
    )
    try:
        result = compile_tasks(
            task_files_or_default(task_files),
            experiment=experiment,
            options=options,
            settings=session.settings,
            harness_settings=session.harness_settings,
        )
    except ExperimentLoadError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    except PlanRefusedError as e:
        typer.echo(str(e))
        raise typer.Exit(1) from e
    try:
        refuse_inline_credentials(result, session.redactor)
    except InlineCredentialError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from e
    typer.echo(render_plan(result, anthropic_key=bool(session.settings.anthropic_api_key)))
