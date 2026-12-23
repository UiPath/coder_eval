"""The names and the key sets of the events ``coder-eval run`` sends equal the committed schema.

The dashboard's queries are a cross-system contract, so a renamed or dropped dimension must fail
here rather than empty a chart. Values are not compared beyond their being scalars.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from typer.testing import CliRunner

import coder_eval.cli.telemetry as telemetry
from coder_eval.cli import app


SCHEMA = Path(__file__).parent / "fixtures" / "telemetry_event_schema.json"


@pytest.fixture
def exporter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryLogRecordExporter]:
    memory = InMemoryLogRecordExporter()
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_CONNECTION_STRING", "InstrumentationKey=test")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(telemetry, "_exporter_factory", lambda _connection: memory)
    try:
        yield memory
    finally:
        telemetry.shutdown_telemetry()


def test_the_run_events_carry_exactly_the_committed_keys(
    smoke_task: str, tmp_path: Path, exporter: InMemoryLogRecordExporter
) -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    result = CliRunner().invoke(app, ["run", smoke_task, "--run-dir", str(tmp_path / "run")])
    assert result.exit_code == 0, result.output
    telemetry.flush_telemetry()
    events = [dict(record.log_record.attributes or {}) for record in exporter.get_finished_logs()]
    assert [event["microsoft.custom_event.name"] for event in events] == [entry["name"] for entry in schema["events"]]
    for event, entry in zip(events, schema["events"], strict=True):
        required, optional = set(entry["keys"]), set(entry["optional"])
        assert required <= set(event) <= required | optional, entry["name"]
        assert all(isinstance(value, str | int | float | bool) for value in event.values())
