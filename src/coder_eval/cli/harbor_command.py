"""``coder-eval harbor``: what a Harbor trial's runtime contract expects, today the reward file."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from coder_eval.cli.console import session_of
from coder_eval.cli.telemetry import track_command
from coder_eval.pipeline.run_layout import RunStoreError
from coder_eval.reports.harbor.reward import RewardRefusedError, write_reward


harbor_app = typer.Typer(
    name="harbor", help="Harbor framework adherence commands (the verifier's reward file).", add_completion=False
)


REWARD_EVENT = "harbor-reward"
"""The usage event name, spelled as 0.12.7 spelled it."""


@harbor_app.command("reward")
@track_command(REWARD_EVENT)
def reward(
    ctx: typer.Context,
    run_dir: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=False,
            help="A graded run directory of one replicate, typically the --run-dir of the preceding evaluate.",
        ),
    ],
    out: Annotated[
        Path, typer.Option("--out", help="Where to write the reward file, e.g. /logs/verifier/reward.json.")
    ],
) -> None:
    """Write Harbor's reward.json from a graded run's last grade.

    Writes nothing and exits 1 when the run carries no measured verdict (ungraded, crashed,
    timed out, an unmeasured score), has no readable plan, or --out cannot be written: Harbor
    treats a missing reward file as an infrastructure failure, distinct from a measured zero.

    Typical use, from a Harbor task's tests/test.sh:

        coder-eval evaluate /tests/task.yaml "$(pwd)" --in-place --run-dir /logs/verifier
        coder-eval harbor reward /logs/verifier --out /logs/verifier/reward.json
    """
    try:
        rewards = write_reward(session_of(ctx).store(run_dir), out)
    except (RewardRefusedError, RunStoreError, ValidationError, OSError, UnicodeDecodeError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"wrote {out}: {rewards}")
