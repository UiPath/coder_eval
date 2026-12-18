"""`model_simulator`: the production simulated user, built on the plan's simulator route."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from coder_eval.harness.simulator import ModelUserSimulator, ScriptedUser
from coder_eval.pipeline import execute as execute_module
from coder_eval.pipeline.execute import model_simulator
from coder_eval.pipeline.session import Session
from coder_eval.schema.inputs.routing import ApiRoute
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.settings import Settings
from tests.fakes import FakeJudgeTransport
from tests.unit.pipeline.conftest import SIMULATION, compile_fake, fake_task


pytestmark = pytest.mark.usefixtures("fake_kind")


def _entry(tmp_path: Path, **fields: Any) -> TaskPlan:
    return compile_fake([fake_task(tmp_path / "tasks", **fields)]).tasks[0]


@pytest.fixture
def resuming(fake_kind: Callable[[str], None]) -> None:
    """A dialog task compiles only on a harness that resumes its own session."""
    fake_kind("ResumingHarness")


def _session(tmp_path: Path) -> Session:
    return Session.from_environ({}, settings=Settings(anthropic_api_key=None), host_home=tmp_path / "home")


class _Recorder:
    """A `transport_for` that answers a stub and keeps every argument it was given."""

    def __init__(self) -> None:
        self.stub = FakeJudgeTransport()
        self.calls: list[tuple[ApiRoute | None, Settings]] = []

    def __call__(self, route: ApiRoute | None, settings: Settings) -> FakeJudgeTransport:
        self.calls.append((route, settings))
        return self.stub


@pytest.mark.usefixtures("resuming")
def test_it_builds_the_simulator_on_the_simulator_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _entry(tmp_path, simulation=SIMULATION, initial_prompt="open the ticket")
    session = _session(tmp_path)
    recorder = _Recorder()
    monkeypatch.setattr(execute_module, "transport_for", recorder)

    simulator = model_simulator(entry, session)

    [(route, settings)] = recorder.calls
    assert route is entry.routes.simulator
    assert settings is session.settings
    assert isinstance(simulator, ModelUserSimulator)
    assert "open the ticket" in simulator.system_prompt


@pytest.mark.usefixtures("resuming")
def test_no_simulator_route_is_refused(tmp_path: Path) -> None:
    entry = _entry(tmp_path, simulation=SIMULATION)
    routeless = entry.model_copy(update={"routes": entry.routes.model_copy(update={"simulator": None})})
    with pytest.raises(ValueError, match="no simulator route"):
        model_simulator(routeless, _session(tmp_path))


@pytest.mark.usefixtures("resuming")
async def test_a_scripted_task_gets_its_script_and_builds_no_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(tmp_path, simulation={"enabled": True, "turns": ["first", "second"]}, initial_prompt=None)
    recorder = _Recorder()
    monkeypatch.setattr(execute_module, "transport_for", recorder)

    simulator = model_simulator(entry, _session(tmp_path))

    assert isinstance(simulator, ScriptedUser)
    assert (await simulator.next_user_message([])).text == "first"
    assert entry.routes.simulator is None
    assert recorder.calls == []


def test_a_task_without_a_simulation_block_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execute_module, "transport_for", _Recorder())
    with pytest.raises(ValueError, match="no simulation block"):
        model_simulator(_entry(tmp_path), _session(tmp_path))
