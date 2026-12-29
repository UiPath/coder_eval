"""What the console of a run shows: the CLI log handlers, their look, the progress bar and a plan's
warnings; the command's `Session`, which the root callback built; and the one compile and the one
error exit the run-shaped commands share.
"""

from __future__ import annotations

import collections
import io
import logging
import re
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final, NoReturn, Self, TextIO, cast

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

from coder_eval.env.registry import WORKSPACE_GROUP
from coder_eval.grading.registry import CRITERIA_GROUP
from coder_eval.harness.registry import HARNESS_GROUP
from coder_eval.kernel.entry_points import package_names
from coder_eval.pipeline.compile import PlanRefusedError, compile_tasks
from coder_eval.pipeline.redact import RedactingFormatter, Redactor
from coder_eval.pipeline.run_store import current_replicate
from coder_eval.pipeline.session import Session
from coder_eval.reports.experiment_view import STATUS_ICONS
from coder_eval.resolve.checks import task_warnings
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.render import ignored_warnings, reach_warnings, restriction_warnings, task_labelled
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.records.plan import Plan


CLI_HANDLER_NAME = "coder-eval-cli"
"""Names the handlers this module attaches, so a second invocation in one process replaces them."""

CONSOLE_FORMAT = "%(asctime)s [%(levelname)-7s] %(name)s: %(replicate)s%(message)s"
LEVEL_COLORS: Final[dict[str, str]] = {
    "DEBUG": "\033[36m",
    "INFO": "\033[32m",
    "WARNING": "\033[33m",
    "ERROR": "\033[31m",
    "CRITICAL": "\033[35m",
}
RESET = "\033[0m"
UNREADABLE_ROW_ICON = "~"
"""The bar's icon for a replicate whose row could not be read; no `STATUS_ICONS` value uses it."""
_OWN_PREFIX = "coder_eval."


def own_loggers() -> tuple[str, ...]:
    """``coder_eval`` and the top-level package of every installed plugin: what ``-v`` shows."""
    plugins = package_names((HARNESS_GROUP, CRITERIA_GROUP, WORKSPACE_GROUP)) - {"coder_eval"}
    return ("coder_eval", *sorted(plugins))


def configure_logging(session: Session, *, verbose: int, log_file: Path | None, floor: int = logging.NOTSET) -> None:
    """Log to stderr and ``--log-file``, redacted with the session's credential values.

    ``verbose`` is the ``-v`` count. The root logger is at ``Settings.log_level``, or DEBUG at 2,
    and never below ``floor``.
    At 1 the `own_loggers` are at DEBUG; otherwise they are reset to ``NOTSET``. A line logged
    inside a replicate starts with ``[<label>] ``. Only the stderr handler colors its level, and
    only when `wants_color`. Replaces what an earlier invocation in the same process attached, so
    handlers never stack.
    """
    root = logging.getLogger()
    for handler in [handler for handler in root.handlers if handler.get_name() == CLI_HANDLER_NAME]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.DEBUG if verbose >= 2 else session.settings.log_level)
    if root.level < floor:
        root.setLevel(floor)
    for name in own_loggers():
        logging.getLogger(name).setLevel(logging.DEBUG if verbose == 1 else logging.NOTSET)
    redactor = session.redactor
    stderr = logging.StreamHandler(_CurrentStderr())
    stderr.setFormatter(ConsoleFormatter(redactor, color=wants_color(sys.stderr, session.host_environ)))
    handlers: list[logging.Handler] = [stderr]
    if log_file is not None:
        file = logging.FileHandler(log_file, encoding="utf-8")
        file.setFormatter(ConsoleFormatter(redactor, color=False))
        handlers.append(file)
    for handler in handlers:
        handler.set_name(CLI_HANDLER_NAME)
        handler.addFilter(_ReplicateTag())
        root.addHandler(handler)


def session_of(ctx: typer.Context) -> Session:
    """The `Session` the root callback stored on the root context (a sub-app's command reads it too).

    Raises:
        RuntimeError: the app ran without its root callback.
    """
    session = ctx.find_root().obj
    if not isinstance(session, Session):
        raise RuntimeError("the coder-eval root callback did not build a session")
    return session


def redact_output(redactor: Redactor) -> None:
    """Redact everything the process writes to stdout and stderr from now on.

    The one chokepoint for the terminal: an echo, an error text, a usage error, a rendered report,
    the progress bar, a traceback and the log handler all write through ``sys.stdout`` or
    ``sys.stderr``. A missing stream (``None``, a closed descriptor) stays missing. A second call
    replaces the first one's redactor rather than wrapping twice. Nothing restores the streams: a
    test runner that swapped them restores its own.
    """
    sys.stdout = _redacting(sys.stdout, redactor)
    sys.stderr = _redacting(sys.stderr, redactor)


def _redacting(stream: TextIO | None, redactor: Redactor) -> TextIO | None:
    if stream is None:
        return None
    inner = stream.inner if isinstance(stream, _RedactingStream) else stream
    return cast("TextIO", _RedactingStream(inner, redactor))


def echo_plan_warnings(plan: Plan) -> None:
    """On stderr: first, for each distinct ``load_error`` of a refused entry (``task`` None), in plan
    order, ``warning: refused at plan; its row(s) are errors:`` and each of its lines indented by two
    spaces; then each distinct task warning as ``warning: <text>``, then each distinct reference
    and template reach warning and each distinct inherited tool restriction the same way, then each
    input the plan ignored as ``warning: <line> (<n> replicate(s))``, counted over the replicates it
    applies to."""
    for load_error in dict.fromkeys(entry.load_error for entry in plan.tasks if entry.load_error is not None):
        typer.echo("warning: refused at plan; its row(s) are errors:", err=True)
        for line in load_error.splitlines():
            typer.echo(f"  {line}", err=True)
    for warning in dict.fromkeys(w for entry in plan.tasks if entry.task for w in task_warnings(entry.task)):
        typer.echo(f"warning: {warning}", err=True)
    for line in task_labelled(plan.tasks, reach_warnings):
        typer.echo(f"warning: {line}", err=True)
    for line in dict.fromkeys(w for entry in plan.tasks for w in restriction_warnings(entry)):
        typer.echo(f"warning: {line}", err=True)
    ignored = collections.Counter(line for entry in plan.tasks for line in ignored_warnings(entry))
    for line, replicates in ignored.items():
        typer.echo(f"warning: {line} ({replicates} replicate(s))", err=True)


def first_message(error: ValidationError) -> str:
    """The first refusal of a model validator, as an option error prints it."""
    return str(error.errors()[0]["msg"]).removeprefix("Value error, ")


def fail(message: str) -> NoReturn:
    """Print ``Error: <message>`` on stderr and exit 1."""
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)


@contextmanager
def exits_on(*errors: type[Exception], code: int = 1) -> Generator[None]:
    """Turn each of ``errors`` into its message on stderr and exit ``code``."""
    try:
        yield
    except errors as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code) from exc


def compiled_or_exit(
    task_files: Sequence[Path],
    *,
    session: Session,
    experiment: Path | None = None,
    options: PlanOptions | None = None,
    resumed: Plan | None = None,
    run_id: str | None = None,
) -> Plan:
    """The plan, its warnings printed; exit 1 with the refusal printed.

    ``options`` defaults to the lenient plan options of the session's credential-free environment.
    ``resumed`` is the stored plan whose run id, compile time and ``max_parallel`` the plan takes.
    ``run_id`` names the run instead of the compile time; ``resumed`` wins over it.
    """
    if options is None:
        options = PlanOptions(environ=session.plan_environ, cwd=Path.cwd())
    with exits_on(PlanRefusedError):
        plan = compile_tasks(
            task_files,
            experiment=experiment,
            options=options,
            settings=session.settings,
            harness_settings=session.harness_settings,
            resumed=resumed,
            run_id=run_id,
        )
    echo_plan_warnings(plan)
    return plan


def wants_color(stream: TextIO | None, environ: Mapping[str, str]) -> bool:
    """Color for a terminal, unless ``NO_COLOR`` holds a value (an empty one does not count). A
    process with no stderr (``None``) gets none."""
    return stream is not None and stream.isatty() and not environ.get("NO_COLOR")


class ConsoleFormatter(RedactingFormatter):
    """``HH:MM:SS [LEVEL  ] <logger>: [<label>] <message>``, redacted, the level colored after.

    The logger name loses its ``coder_eval.`` prefix on a copy of the record, so another handler
    of the same record still sees the full name. A record no `_ReplicateTag` saw has no tag.
    """

    def __init__(self, redactor: Redactor, *, color: bool) -> None:
        super().__init__(redactor, CONSOLE_FORMAT, "%H:%M:%S")
        self._color = color

    def format(self, record: logging.LogRecord) -> str:
        shown = logging.makeLogRecord(record.__dict__)
        shown.name = record.name.removeprefix(_OWN_PREFIX)
        shown.replicate = getattr(record, "replicate", "")
        text = super().format(shown)
        color = LEVEL_COLORS.get(record.levelname)
        if not self._color or color is None:
            return text
        level = f"[{record.levelname:<7}]"
        return text.replace(level, f"[{color}{record.levelname:<7}{RESET}]", 1)


def stderr_is_terminal() -> bool:
    """Whether this process has a stderr and it is a terminal."""
    return sys.stderr is not None and sys.stderr.isatty()


class RunProgress:
    """The replicates finished so far, on stderr, with the last one's status icon and label; a no-op
    when ``enabled`` is false. While it runs, a line written to stderr prints above the bar."""

    def __init__(self, total: int, *, enabled: bool, console: Console | None = None) -> None:
        self._progress = Progress(
            TextColumn("Replicates"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            TextColumn("{task.description}"),
            console=console or Console(stderr=True),
            redirect_stderr=True,
            redirect_stdout=False,
            transient=False,
            disable=not enabled,
        )
        self._task = self._progress.add_task("", total=total)

    def __enter__(self) -> Self:
        self._progress.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._progress.stop()

    def finished(self, key: ReplicateKey, row: RowSummary | None) -> None:
        """Advance by one; `UNREADABLE_ROW_ICON` stands for a row that could not be read."""
        icon = STATUS_ICONS[row.status] if row is not None else UNREADABLE_ROW_ICON
        self._progress.update(self._task, advance=1, description=f"{icon} {key.label}")


_ANSI = re.compile(r"(\x1b\[[0-9;?]*[A-Za-z])")
"""A terminal control sequence; the capture keeps it in `re.split`'s parts."""


class _RedactingStream(io.TextIOBase):
    """A text stream that redacts each write, then hands it to ``stream``.

    A terminal escape (a color, a style) is not text: each run of text between two escapes is
    redacted on its own, so a value right after a color code still sits at a word edge.
    """

    def __init__(self, stream: TextIO, redactor: Redactor) -> None:
        super().__init__()
        self.inner = stream
        self._redactor = redactor

    @property
    def encoding(self) -> str:  # pyright: ignore[reportIncompatibleVariableOverride] — io.TextIOBase declares encoding as an attribute; the wrapper forwards it as a property
        return self.inner.encoding

    def write(self, s: str) -> int:
        self.inner.write(
            "".join(part if _ANSI.fullmatch(part) else self._redactor.redact(part) for part in _ANSI.split(s))
        )
        return len(s)

    def flush(self) -> None:
        self.inner.flush()

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return self.inner.isatty()

    def fileno(self) -> int:
        return self.inner.fileno()


class _CurrentStderr(io.TextIOBase):
    """Writes to whatever ``sys.stderr`` is at the time of the write, so a Rich redirect and a test
    runner's swapped stream both get the handler's lines. With no stderr, a line goes nowhere."""

    def write(self, s: str) -> int:
        stream = sys.stderr
        return len(s) if stream is None else stream.write(s)

    def flush(self) -> None:
        if sys.stderr is not None:
            sys.stderr.flush()

    def isatty(self) -> bool:
        return stderr_is_terminal()


class _ReplicateTag(logging.Filter):
    """Puts ``[<label>] `` on a record logged inside a replicate, and ``""`` on any other."""

    def filter(self, record: logging.LogRecord) -> bool:
        key = current_replicate.get()
        record.replicate = f"[{key.label}] " if key is not None else ""
        return True
