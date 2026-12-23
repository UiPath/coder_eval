"""``--stream``: the flag's accepted values, the renderer it hands the run, and the lines it prints.

The renderer is a reducer `Sink` that is handed to `run(sinks=)` (arch#cli).
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

import coder_eval.cli.run_command as run_command_module
from coder_eval.cli import app
from coder_eval.cli.stream import MAX_RESULT_CHARS, StreamRenderer
from coder_eval.kernel.reducer import ClosedAttempt, StepAppended
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_store import RunStore, current_replicate
from coder_eval.schema.records.common import Outcome, ReplicateKey, Usage
from tests import factories


runner = CliRunner()
API_KEY = "sk-ant-" + "p" * 30
CUSTOM_TOKEN = "planted-" + "q" * 16


def _captured(monkeypatch: pytest.MonkeyPatch, stores: list[RunStore] | None = None) -> list[Any]:
    """Every sink tuple `run()` was handed, and each store into `stores`; the run itself does its work."""
    handed: list[Any] = []
    real = run_command_module.run

    async def recording(*args: Any, **kwargs: Any) -> Any:
        handed.append(kwargs["sinks"])
        if stores is not None:
            stores.append(args[0].store)
        return await real(*args, **kwargs)

    monkeypatch.setattr(run_command_module, "run", recording)
    return handed


def test_stream_flag_creates_renderer(smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stores: list[RunStore] = []
    handed = _captured(monkeypatch, stores)
    runner.invoke(app, ["run", smoke_task, "--run-dir", str(tmp_path / "run"), "--stream", "full"])
    assert len(handed) == 1
    assert [type(sink) for sink in handed[0]] == [StreamRenderer]
    assert handed[0][0]._redactor is stores[0]._redactor


def test_stream_flag_sets_the_renderers_verbosity(
    smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed = _captured(monkeypatch)
    runner.invoke(app, ["run", smoke_task, "--run-dir", str(tmp_path / "run"), "-s", "minimal"])
    renderer = handed[0][0]
    assert isinstance(renderer, StreamRenderer)
    assert renderer._verbosity == "minimal"


def test_no_stream_flag_hands_the_run_no_sink(smoke_task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Was ``test_renderer_factory_pattern``: no ``--stream``, no sink, the run is not observed."""
    handed = _captured(monkeypatch)
    runner.invoke(app, ["run", smoke_task, "--run-dir", str(tmp_path / "run")])
    assert handed == [()]


def test_stream_invalid_value_rejected(smoke_task: str) -> None:
    result = runner.invoke(app, ["run", smoke_task, "--stream", "verbose"])
    assert result.exit_code == 2


def test_stream_full_accepted(smoke_task: str, tmp_path: Path) -> None:
    assert (
        runner.invoke(app, ["run", smoke_task, "--run-dir", str(tmp_path / "run"), "--stream", "full"]).exit_code == 0
    )


def test_stream_minimal_accepted(smoke_task: str, tmp_path: Path) -> None:
    assert (
        runner.invoke(app, ["run", smoke_task, "--run-dir", str(tmp_path / "run"), "--stream", "MINIMAL"]).exit_code
        == 0
    )


def _render(verbosity: Any, *, batch: bool = False) -> str:
    buffer = io.StringIO()
    renderer = StreamRenderer(
        verbosity, batch=batch, console=Console(file=buffer, width=200, color_system=None), redactor=Redactor()
    )
    renderer.on_projection(StepAppended(step=factories.tool_step(1, 1, tool="Bash", result="file.txt")))
    entry = factories.turn_entry(
        usage=Usage(uncached_input=10, output=5), error="it went wrong", outcome=Outcome.CRASHED
    )
    steps = (factories.tool_step(1, 1), factories.tool_step(2, 1, call_id="toolu_02"))
    renderer.on_projection(ClosedAttempt(entry=entry, steps=steps, error=None))
    return buffer.getvalue()


class TestTheRenderer:
    def test_full_prints_the_tool_call_its_result_and_the_turn(self) -> None:
        printed = _render("full")
        assert '>>> TOOL: Bash | {"command": "ls"}' in printed
        assert "<<< OK (8 chars) file.txt" in printed
        assert "--- Turn complete: crashed, 2 calls, 0.4s, in=10 out=5 ---" in printed
        assert "reason: it went wrong" in printed

    def test_minimal_prints_the_turn_line_only(self) -> None:
        printed = _render("minimal")
        assert ">>> TOOL" not in printed
        assert "calling Bash" not in printed
        assert "--- Turn complete: crashed" in printed

    def test_a_batch_prefixes_every_line_with_its_replicate(self) -> None:
        token = current_replicate.set(ReplicateKey(variant_id="default", task_id="hello", replicate=1))
        try:
            printed = _render("full", batch=True)
        finally:
            current_replicate.reset(token)
        assert all(
            line.startswith("[default/hello/01] ") for line in printed.splitlines() if line.startswith(("[", ">", "-"))
        )
        assert "[default/hello/01] --- Turn complete" in printed

    def test_markup_in_what_the_agent_wrote_is_printed_literally(self) -> None:
        buffer = io.StringIO()
        renderer = StreamRenderer(
            "full", batch=False, console=Console(file=buffer, width=200, color_system=None), redactor=Redactor()
        )
        step = factories.agent_step(1, 1, message="[red]not a tag[/red] :smile: and \\")
        renderer.on_projection(StepAppended(step=step))
        assert "[red]not a tag[/red] :smile: and \\" in buffer.getvalue()

    def test_a_single_run_prints_no_prefix(self) -> None:
        assert "[default/" not in _render("full")


class TestTheRendererRedacts:
    @staticmethod
    def _renderer(redactor: Redactor) -> tuple[StreamRenderer, io.StringIO]:
        buffer = io.StringIO()
        console = Console(file=buffer, width=400, color_system=None)
        return StreamRenderer("full", batch=False, console=console, redactor=redactor), buffer

    def test_a_key_shape_in_a_tool_result_is_redacted_with_no_run_value(self) -> None:
        renderer, buffer = self._renderer(Redactor())
        renderer.on_projection(StepAppended(step=factories.tool_step(1, 1, result=f"key={API_KEY}")))
        assert REDACTED in buffer.getvalue()
        assert API_KEY not in buffer.getvalue()

    def test_a_run_value_is_redacted_in_text_arguments_and_the_turn_reason(self) -> None:
        renderer, buffer = self._renderer(Redactor.from_environ({"CUSTOM_TOKEN": CUSTOM_TOKEN}))
        renderer.on_projection(StepAppended(step=factories.agent_step(1, 1, message=f"I found {CUSTOM_TOKEN}")))
        step = factories.tool_step(2, 1, arguments={"command": f"echo {CUSTOM_TOKEN}"}, result="done")
        renderer.on_projection(StepAppended(step=step))
        entry = factories.turn_entry(error=f"auth failed for {CUSTOM_TOKEN}", outcome=Outcome.CRASHED)
        renderer.on_projection(ClosedAttempt(entry=entry, steps=(), error=None))
        printed = buffer.getvalue()
        assert CUSTOM_TOKEN not in printed
        assert f"I found {REDACTED}" in printed
        assert f'"echo {REDACTED}"' in printed
        assert f"reason: auth failed for {REDACTED}" in printed

    def test_a_secret_longer_than_the_clip_is_redacted_before_it_is_clipped(self) -> None:
        long_key = "sk-ant-" + "r" * (MAX_RESULT_CHARS + 50)
        renderer, buffer = self._renderer(Redactor())
        renderer.on_projection(StepAppended(step=factories.tool_step(1, 1, result=f"{long_key} tail")))
        printed = buffer.getvalue()
        assert f"{REDACTED} tail" in printed
        assert "sk-ant-" not in printed
