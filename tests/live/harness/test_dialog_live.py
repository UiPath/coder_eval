"""One simulated dialog against a real coding agent and a real model playing the user.

The same corpus task — `tasks/python_cli_simulated_judged/echo_simulated_judged.yaml` — runs on
Claude Code and on Pi, on every driver. `DialogDriver` owns the loop, `ModelUserSimulator` owns
the user, and `LiteLLMTransport` on the Azure deployment is the one real model call behind it.

What is asserted is the SHAPE of the dialog, never the echoed string. Each turn opens with one
user step, every step after the opener carries the simulator's own model and tokens, each turn is
a NEW process resuming the conversation, and the dialog ends on the stop token or on the turn
cap. The Pi arm compiles an adapted copy of the task's Claude `agent:` block.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.harness.base import AdapterHarness
from coder_eval.harness.driver import DialogDriver, DialogResult
from coder_eval.harness.simulator import ModelUserSimulator, description_of
from coder_eval.kernel.llm.litellm_transport import LiteLLMTransport
from coder_eval.kernel.timing import WallClock
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import UserStepExtension
from coder_eval.testing import assert_identities
from tests.live.gates import skip_unmet
from tests.live.harness.conftest import (
    AZURE,
    REPO,
    LiveKind,
    LiveSession,
    compile_one,
    credential_present,
    live_secrets,
    live_session,
    missing_model,
    record_stream,
)
from tests.live.harness.reading import agent_output, child_pids, runner_lines
from tests.live.models import LIVE_MODELS
from tests.unit.harness.fake_simulator import ScriptedGrader


pytestmark = pytest.mark.live

TASK = "python_cli_simulated_judged/echo_simulated_judged.yaml"
"""The live dialog task: the agent asks, the simulated user answers, the agent echoes."""

SIMULATOR = LiveKind(credentials=(AZURE,), model=LIVE_MODELS["pi"])
"""What the simulated USER costs, described the way a harness kind's own row is.

It is not a kind and has no row in `LIVE_KINDS` — no harness runs on it — but it needs the same
three things: a complete credential set before the dialog may run, a model, and its values in
the recorder's ``secrets`` so no recording can quote them back.
"""

STOP_REASONS = ("stop_token", "max_turns")
"""How a dialog of this task may end. A model that never says the token runs out its turns."""

AZURE_API_BASE = "AZURE_API_BASE"
"""The variable the route's ``env_params`` reads the deployment URL from, exported for the test's
duration and derived from `AZURE_RESOURCE_NAME`; the key travels the same way and is never stored
on the route (arch#judges)."""

AZURE_API_VERSION = "2025-04-01-preview"
"""The chat-completions API version that the Azure deployment accepts."""


@dataclass(frozen=True)
class DialogSuite:
    """One kind's half of this suite: what the shared task must lose or gain to compile for it."""

    kind: str
    dropped_agent_keys: tuple[str, ...] = ()
    """Keys the task's `agent:` block declares that this kind's own agent config does not."""

    overrides: Mapping[str, Any] = field(default_factory=dict)
    """What a `-D` would say: a value the task pins that this kind honours under another name."""


SUITES = {
    suite.kind: suite
    for suite in (
        DialogSuite("claude-code"),
        DialogSuite(
            "pi",
            dropped_agent_keys=("system_prompt_mode",),
            overrides={"agent.permission_mode": "bypassPermissions"},
        ),
    )
}
"""Pi has one system-prompt mode and no ``acceptEdits``, so the task's Claude-shaped block is
adapted rather than the task rewritten: `plan` refuses both values outright on that kind."""


@pytest.fixture(params=sorted(SUITES))
def kind(request: pytest.FixtureRequest) -> str:
    """Which harness this dialog drives, for the conftest's own fixtures.

    This module is the one that runs two kinds, so it parametrises what a single-kind module
    states once as ``LIVE_KIND``.
    """
    return str(request.param)


@pytest.fixture
def completion(monkeypatch: pytest.MonkeyPatch) -> LiteLLMTransport:
    """The model that plays the user, skipped with its reason where it cannot be reached."""
    if not credential_present(SIMULATOR.credentials):
        skip_unmet(f"the simulated user needs {' and '.join(AZURE)} in the environment or in .env")
    if (why := missing_model(SIMULATOR)) is not None:
        skip_unmet(why)
    model = SIMULATOR.model.resolve()
    assert model is not None
    monkeypatch.setenv(AZURE_API_BASE, f"https://{os.environ[AZURE[1]]}.openai.azure.com/")
    route = LiteLLMRoute(
        model=model,
        params={"api_version": AZURE_API_VERSION},
        env_params={"api_key": AZURE[0], "api_base": AZURE_API_BASE},
    )
    return LiteLLMTransport(route)


def task_for(suite: DialogSuite, tmp_path: Path) -> str:
    """The task file this kind compiles: the corpus one, or an adapted copy beside the test.

    An absolute path replaces `compile_one`'s own ``tasks/`` root, so the adapted copy reaches
    the same compiler the corpus file does.
    """
    source = REPO / "tasks" / TASK
    if not suite.dropped_agent_keys:
        return TASK
    definition = yaml.safe_load(source.read_text(encoding="utf-8"))
    for key in suite.dropped_agent_keys:
        definition["agent"].pop(key, None)
    adapted = tmp_path / f"{suite.kind}-{source.name}"
    adapted.write_text(yaml.safe_dump(definition, sort_keys=False), encoding="utf-8")
    return str(adapted)


def simulated_task(suite: DialogSuite, tmp_path: Path) -> TaskDefinition:
    """The resolved task, read once so the case asserts against what really compiled."""
    _plan, entry = compile_one(task_for(suite, tmp_path), suite.overrides, kind=suite.kind)
    assert entry.task is not None
    assert entry.task.simulation is not None, "this task is the one that enables simulation"
    assert entry.task.initial_prompt is not None, "the opener is pinned, so no simulator writes it"
    return entry.task


async def run_dialog(session: LiveSession, task: TaskDefinition, completion: LiteLLMTransport) -> DialogResult:
    """Drive the whole dialog, with the simulator pinned to the model `SIMULATOR` names.

    ``simulation`` is not an override root, so the live model is set on the resolved config
    rather than through a ``-D``; everything else about the dialog is the task's own.
    """
    assert task.simulation is not None
    model = SIMULATOR.model.resolve()
    assert model is not None
    config = task.simulation.model_copy(update={"model": model})
    driver = DialogDriver(
        session.runner,
        ModelUserSimulator(completion, config, description_of(task), task.initial_prompt),
        ScriptedGrader(),
        config,
        initial_prompt=task.initial_prompt,
        trial_index=0,
        n_trials=config.n_trials,
        clock=WallClock(),
    )
    return await driver.run(session.spec_for)


def user_steps(session: LiveSession) -> list[UserStepExtension]:
    """What the driver put on each user step of the trajectory, in order."""
    found: list[UserStepExtension] = []
    for step in session.trajectory.steps:
        if step.source != "user":
            continue
        assert step.extra is not None, f"a user step carries its own extension: {step}"
        found.append(UserStepExtension.model_validate(step.extra["coder_eval"]))
    return found


def assert_each_turn_opens_with_one_user_step(session: LiveSession, turns: int) -> None:
    """The dialog alternates from the first step: a user speaks, then the agent answers.

    Not one agent step per turn — a real turn has several — so the claim is that the trajectory
    begins with a user step, holds exactly one per turn, and never puts two in a row.
    """
    sources = [step.source for step in session.trajectory.steps]
    assert sources[:1] == ["user"], sources[:4]
    assert sources.count("user") == turns, sources
    assert all(before != "user" or after != "user" for before, after in pairwise(sources)), (
        f"two user steps in a row, so a turn opened with no agent answer between them: {sources}"
    )


def assert_the_simulator_wrote_every_utterance_after_the_opener(
    session: LiveSession, outcome: DialogResult
) -> list[UserStepExtension]:
    """The opener is the task's pinned prompt; every later user step is a model's own output."""
    opener, *spoken = user_steps(session)
    assert opener.simulator is None, "the task pinned this prompt, so no simulator wrote it"
    assert opener.raw_text is None, opener
    assert len(spoken) == outcome.dialog.total_turns - 1, outcome.dialog
    for one in spoken:
        assert one.simulator is not None, one
        assert one.simulator.model, one.simulator
        assert one.simulator.input_tokens, one.simulator
        assert one.simulator.output_tokens, one.simulator
        assert one.raw_text, one
        assert one.generation_ms is not None, one
        assert one.generation_ms > 0, one
    return spoken


class TestADialogWithARealUser:
    async def test_the_turns_alternate_resume_each_other_and_carry_the_simulator_that_spoke(
        self, kind: str, driver: str, tmp_path: Path, completion: LiteLLMTransport
    ) -> None:
        """The whole live dialog, for one kind on one driver.

        A recorded stream is exported under ``RECORD_STREAMS`` on the local driver only, as
        every other live suite does: the two drivers produce the same lines, and one recording
        per kind is what the plugin replays.

        A dialog whose FIRST solicited utterance already carried the stop token ends with one
        turn and no simulated user step at all — that utterance opens no turn, which is
        arch#dialog's recorded limit — so it records an `xfail` rather than passing vacuously.
        """
        suite = SUITES[kind]
        task = simulated_task(suite, tmp_path)
        assert task.simulation is not None
        async with live_session(
            task_for(suite, tmp_path), kind=kind, driver=driver, tmp_path=tmp_path, overrides=suite.overrides
        ) as session:
            outcome = await run_dialog(session, task, completion)
            recorded = record_stream(session, "dialog", secrets=live_secrets(SIMULATOR)) if driver == "local" else None
            swept = await session.env.sweep()

        turns = outcome.dialog.total_turns
        spawned = runner_lines(session, "process_spawned")
        usage = outcome.dialog.simulator_usage
        assert turns >= 1, outcome.dialog
        assert turns <= task.simulation.max_turns, outcome.dialog
        assert outcome.dialog.stop_reason in STOP_REASONS, outcome.dialog
        assert outcome.dialog.simulator_failures == 0, outcome.dialog
        assert outcome.dialog.simulator_model == SIMULATOR.model.resolve()
        assert [attempt.line.outcome for attempt in outcome.attempts] == [Outcome.COMPLETED] * turns, [
            attempt.line.error for attempt in outcome.attempts
        ]
        assert [entry.turn for entry in session.totals.turns] == list(range(1, turns + 1))
        processes = child_pids(session) if isinstance(session.harness, AdapterHarness) else spawned
        assert len(processes) == turns, "every dialog turn is a NEW process resuming the conversation"
        assert len(spawned) == (1 if isinstance(session.harness, AdapterHarness) else turns), spawned
        assert session.runner.session is not None, "a resuming kind must have named its session"
        assert agent_output(outcome.attempts[0]), "the agent answered the opening prompt with nothing"
        assert (usage.uncached_input or 0) > 0, usage
        assert (usage.output or 0) > 0, usage
        assert_each_turn_opens_with_one_user_step(session, turns)
        spoken = assert_the_simulator_wrote_every_utterance_after_the_opener(session, outcome)
        assert_identities(session.trajectory)
        assert swept.count == 0
        assert recorded is None or recorded.exists()
        if not spoken:
            pytest.xfail(f"the first solicited utterance ended the dialog, so it opened no turn: {outcome.dialog}")
