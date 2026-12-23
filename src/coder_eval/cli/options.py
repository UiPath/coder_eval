"""The `Annotated` Typer aliases two or more commands declare, and the choices they offer.

Typer builds a parser from a signature, so a shared flag is one alias every signature lists; a
flag whose help differs per command is declared by that command.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from coder_eval.schema.inputs.enums import ApiBackend, PreservationMode


class StreamVerbosity(StrEnum):
    """``--stream``'s two levels."""

    FULL = "full"
    MINIMAL = "minimal"


class SandboxDriver(StrEnum):
    """``--driver``'s two values, the aliases of ``-D sandbox.driver``."""

    TEMPDIR = "tempdir"
    DOCKER = "docker"


class FrameworkFormat(StrEnum):
    """``--format``'s one value for ``run``, ``execute``, ``evaluate`` and ``export``."""

    HARBOR = "harbor"


def removed_option_callback(replacement: str) -> Callable[[object], object]:
    """A callback that refuses a 0.12.7 option 0.20 removed, naming its ``replacement`` (exit 2)."""

    def refuse(value: object) -> object:
        if value:
            raise typer.BadParameter(f"was removed in 0.20; {replacement}")
        return value

    return refuse


TaskFiles = Annotated[
    list[Path] | None,
    typer.Argument(help="Path(s) to task YAML file(s). Defaults to every task under tasks/ in a source checkout."),
]
PreservationOption = Annotated[
    PreservationMode | None,
    typer.Option(
        "--preservation-mode",
        help=(
            "How to persist each task's sandbox: NONE (delete), MOVE_ON_WRITE (run in a tempdir, move into "
            "run_dir/artifacts), or DIRECT_WRITE (run directly in run_dir/artifacts). Default is driver-derived "
            "— docker → DIRECT_WRITE, else MOVE_ON_WRITE. Explicit value always wins."
        ),
    ),
]
RunDirOption = Annotated[
    Path | None,
    typer.Option("--run-dir", help="Custom run directory (default: auto-generated timestamped directory in runs/)"),
]
ResumeOption = Annotated[
    bool,
    typer.Option(
        "--resume",
        help=(
            "Resume an interrupted run: skip replicates already finalized in --run-dir and run only the rest. "
            "A replicate counts as finalized once it has an execution record — including a failed one — so "
            "resume does NOT retry failures (use --retry-errors to run the error rows again). The one "
            "exception is a row left ungraded, by `coder-eval execute` or by a grade that escalated (a judge "
            "with no key, say): `run` was asked for a verdict, so those "
            "rows are GRADED against the trajectory and workspace already on disk, without re-running the "
            "agent. Requires --run-dir. A run directory compiled from a different plan is refused; grade it "
            "with `coder-eval evaluate <task.yaml> <run_dir>` instead."
        ),
    ),
]
RetryErrorsOption = Annotated[
    bool,
    typer.Option(
        "--retry-errors",
        help=(
            "With --resume: execute again every row that the run reports as an error, an infrastructure "
            "error included. The old records move to <NN>.retried-<n> beside the replicate. The plan must "
            "not change."
        ),
    ),
]
MaxParallelOption = Annotated[
    int,
    typer.Option(
        "--max-parallel", "-j", min=1, help="Maximum number of tasks to run concurrently (default: 1 = sequential)"
    ),
]
VerboseOption = Annotated[
    int,
    typer.Option(
        "--verbose",
        "-v",
        count=True,
        help="-v: DEBUG logging from coder-eval and its plugins; -vv: from every library",
    ),
]
LogFileOption = Annotated[Path | None, typer.Option("--log-file", help="Log to file in addition to console")]
TagsOption = Annotated[
    str | None,
    typer.Option(
        "--tags", "-t", help="Only run tasks matching any of these tags (comma-separated, e.g., 'smoke,golden')"
    ),
]
ExcludeTagsOption = Annotated[
    str | None,
    typer.Option(
        "--exclude-tags", help="Skip tasks matching any of these tags (comma-separated, e.g., 'example,integration')"
    ),
]
IncludeSkippedOption = Annotated[
    bool,
    typer.Option(
        "--include-skipped",
        help=(
            "Also run tasks marked `skip: true` in their YAML. Off by default so the nightly/CI keep excluding "
            "them; use for on-demand / local runs of quarantined or opt-in tasks."
        ),
    ),
]
StrictOption = Annotated[
    bool,
    typer.Option(
        "--strict",
        help=(
            "Refuse, instead of ignoring with a warning, the legacy task keys (max_iterations, llm_reviewer) and "
            "any agent field or run limit the task's harness cannot honour."
        ),
    ),
]
TypeOption = Annotated[
    str | None,
    typer.Option(
        "--type", "-T", help="Override agent type for all tasks (e.g. 'claude-code', 'codex', or a plugin kind)"
    ),
]
ModelOption = Annotated[
    str | None,
    typer.Option("--model", "-m", help="Override agent model for all tasks (e.g., claude-sonnet-4-20250514)"),
]
StreamOption = Annotated[
    StreamVerbosity | None,
    typer.Option(
        "--stream",
        "-s",
        case_sensitive=False,
        help="Stream LLM events to terminal: 'full' or 'minimal' (turn-level only). Disables progress bar.",
    ),
]
BackendOption = Annotated[
    ApiBackend | None,
    typer.Option(
        "--backend",
        "-b",
        case_sensitive=False,
        help="API backend (default: from API_BACKEND env var)",
    ),
]
ExperimentOption = Annotated[
    Path | None,
    typer.Option("--experiment", "-e", help="Experiment definition YAML (default: the packaged default experiment)"),
]
SampleOption = Annotated[
    int | None,
    typer.Option(
        "--sample",
        min=1,
        help=(
            "For dataset-backed tasks, use a random N-row sample (fixed seed: reproducible, unbiased across "
            "paths). Cheap dataset smoke-test."
        ),
    ),
]
SamplePerStratumOption = Annotated[
    int | None,
    typer.Option(
        "--sample-per-stratum",
        min=1,
        help=(
            "For dataset-backed tasks, keep up to N rows per stratum (stratify_field, default expected_skill) — a "
            "stratified sample that overrides the task's dataset.sample_per_stratum without editing the YAML. "
            "Ignored when --sample is set. A new draw for each new run; --resume keeps the run's draw, "
            "unless the task sets dataset.sample_seed."
        ),
    ),
]
RepeatsOption = Annotated[
    int | None,
    typer.Option(
        "--repeats",
        min=1,
        help="Run each (task, variant) N times. Overrides experiment/variant `repeats:`. Must be >=1.",
    ),
]
DriverOption = Annotated[
    SandboxDriver | None,
    typer.Option(
        "--driver",
        case_sensitive=False,
        help="Override sandbox driver for all tasks. 'docker' runs each task in a fresh container.",
    ),
]
SetOption = Annotated[
    list[str] | None,
    typer.Option(
        "--set",
        "-D",
        metavar="PATH=VALUE",
        help=(
            "Override any resolved task-config field under agent/run_limits/sandbox, e.g. -D "
            "run_limits.max_tool_calls=30 -D agent.permission_mode=plan -D agent.sdk_options.effort=high "
            "(Claude Code) -D sandbox.docker.network=none. Repeatable. Validated against the schema. A path set "
            "by both an alias and -D is an error; values are YAML-parsed (on/off/yes/no stay strings). (--model "
            "and --driver are shorthand aliases for -D agent.model / -D sandbox.driver.) An explicit -D "
            "agent.type beats --type."
        ),
    ),
]
FormatOption = Annotated[
    FrameworkFormat | None,
    typer.Option(
        "--format",
        help=(
            "Only 'harbor': copy the single replicate's ATIF trajectory.json to the run directory's root, where "
            "Harbor reads it."
        ),
    ),
]
WorkspaceDirOption = Annotated[
    Path | None,
    typer.Option(
        "--workspace-dir",
        help=(
            "Run the single resolved task's agent in-place at this absolute path instead of the standard "
            "run_dir/artifacts workspace. Requires exactly one resolved task; refused for sandbox.driver: docker "
            "(the docker driver already aligns automatically via sandbox.docker.working_dir). Meant for a Harbor "
            "`CoderEvalAgent` invocation, so the agent's writes land at the container's own WORKDIR."
        ),
    ),
]
LoggingDirOption = Annotated[
    Path | None,
    typer.Option(
        "--logging-dir",
        hidden=True,
        callback=removed_option_callback("use --run-dir (records) or --log-file (the log)"),
    ),
]
ArtifactsDirOption = Annotated[
    Path | None,
    typer.Option("--artifacts-dir", hidden=True, callback=removed_option_callback("use --workspace-dir")),
]
