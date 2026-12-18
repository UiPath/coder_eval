"""``--stream``: the reducer's projections rendered to stderr, in 0.12.7's line shapes.

A `Sink` the run hands every runner. ``full`` shows each tool call, its result and the agent's
text; ``minimal`` shows the turn lines only. With more than one plan entry each line names its
replicate. Every text the agent or the harness wrote goes through the run's `Redactor` before
it is clipped. The reducer already guards every sink call (ruff BLE001), so a rendering fault is logged
there and never ends a turn.
"""

from __future__ import annotations

import json
from typing import Literal

from rich.console import Console
from rich.markup import escape

from coder_eval.kernel.reducer import ClosedAttempt, Projection, StepAppended
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import current_replicate
from coder_eval.reports.templating import preview
from coder_eval.schema.records.atif import Step
from coder_eval.schema.records.common import seconds
from coder_eval.schema.records.extension import ObservationExtension, extension_of
from coder_eval.schema.records.views import message_text


MAX_PARAMS_CHARS = 200
MAX_RESULT_CHARS = 200

type Verbosity = Literal["full", "minimal"]


class StreamRenderer:
    """A `Sink` printing what the agent does as it does it, through the run's `redactor`."""

    def __init__(
        self, verbosity: Verbosity, *, batch: bool, redactor: Redactor, console: Console | None = None
    ) -> None:
        self._verbosity = verbosity
        self._batch = batch
        self._console = console or Console(stderr=True)
        self._redactor = redactor

    def on_projection(self, projection: Projection) -> None:
        match projection:
            case StepAppended(step=step):
                if self._verbosity == "full":
                    for line in _step_lines(step, self._redactor):
                        self._print(line)
            case ClosedAttempt() as closed:
                self._print(_turn_line(closed, self._redactor))

    def _print(self, line: str) -> None:
        key = current_replicate.get()
        prefix = f"[{key.label}] " if self._batch and key is not None else ""
        self._console.print(f"{escape(prefix)}{line}", highlight=False, emoji=False)


def _step_lines(step: Step, redactor: Redactor) -> list[str]:
    """A tool call and its result as 0.12.7 printed them, and the agent's own text dim."""
    lines: list[str] = []
    if step.source == "agent" and (text := redactor.redact(message_text(step.message))):
        lines.append(f"[dim]{escape(text)}[/dim]")
    for call in step.tool_calls or ():
        params = preview(redactor.redact(json.dumps(call.arguments, sort_keys=True)), MAX_PARAMS_CHARS)
        lines.append(f"[cyan]>>> TOOL: {escape(call.function_name)}[/cyan] | {escape(params)}")
    for result in step.observation.results if step.observation is not None else ():
        content = redactor.redact(message_text(result.content))
        extension = extension_of(result.extra, ObservationExtension)
        status = extension.status if extension is not None else None
        ok = status in (None, "success")
        tag = "[green]<<< OK[/green]" if ok else f"[red]<<< {escape(str(status).upper())}:[/red]"
        lines.append(f"{tag} ({len(content)} chars) {escape(preview(content, MAX_RESULT_CHARS))}")
    return lines


def _turn_line(closed: ClosedAttempt, redactor: Redactor) -> str:
    """``--- Turn complete: ... ---`` with the outcome, the calls, the tokens and a failure's reason."""
    entry = closed.entry
    calls = sum(len(step.tool_calls or ()) for step in closed.steps)
    usage = entry.usage
    took = seconds(entry.duration_ms)
    elapsed = f"{took:.1f}s, " if took is not None else ""
    tokens = f"in={usage.uncached_input or 0} out={usage.output or 0}"
    line = f"[bold]--- Turn complete: {entry.outcome.value.lower()}, {calls} calls, {elapsed}{tokens} ---[/bold]"
    if entry.hit_tool_call_cap:
        line += " [yellow](tool-call cap reached)[/yellow]"
    if entry.error:
        line += f"\n[red]    reason: {escape(redactor.redact(entry.error))}[/red]"
    return line
