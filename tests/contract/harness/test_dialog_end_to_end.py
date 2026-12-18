"""A two-turn dialog end to end: its alternating steps and its differential replay.

It composes what the pipeline's `execute` does for a simulated task: a `TurnRunner` over the fake
CLI, a `DialogDriver` with the corpus task's own `SimulationConfig`, a scripted user and a
scripted grader. The agent kind is the fake one rather than the task's — the corpus resolver
knows no fake kind, and what this gate is about is the loop, not the harness.

The differential is the last assertion. A user utterance is host state, not a stored line, so
the replay is TOLD what opened each turn (`UserTurn`, arch#dialog) and re-derives everything else
from the bytes; the two records must then be the same, field for field, user steps included.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.harness.driver import DialogDriver
from coder_eval.harness.replay import ScriptedClock
from coder_eval.kernel.timing import EPOCH
from coder_eval.resolve.load import load_task
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import Requested, SimulatorInfo, UserStepExtension
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.testing import UserTurn, assert_identities, replay
from tests.unit.harness.conftest import install_fake, runner_for, spec_for
from tests.unit.harness.fake_harness import NoStallHarness
from tests.unit.harness.fake_simulator import SCRIPTED_MODEL, SCRIPTED_TOKENS, ScriptedGrader, ScriptedUserSimulator
from tests.unit.resolve.conftest import REPO


TASK = REPO / "tasks" / "python_cli_simulated_judged" / "echo_simulated_judged.yaml"

SECOND_UTTERANCE = "That is exactly right, thank you."
"""What the simulated user says after turn 1, and what opens turn 2."""


async def test_a_two_turn_dialog_alternates_its_steps_and_replays_to_what_it_stored(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    task = load_task(TASK, environ={}).task
    assert task.simulation is not None
    assert task.initial_prompt is not None
    stop_token = task.simulation.stop_token
    install_fake(fake_dir, "clean")
    lines: list[HarnessLine | RunnerLine] = []
    harness = NoStallHarness()
    runner = runner_for(harness, env, fake_dir, lines=lines, retries=False)
    await runner.open()
    simulator = ScriptedUserSimulator(
        [SECOND_UTTERANCE, f"All done. {stop_token}"], stop_token=stop_token, tokens=SCRIPTED_TOKENS
    )
    driver = DialogDriver(
        runner,
        simulator,
        ScriptedGrader(),
        task.simulation,
        initial_prompt=task.initial_prompt,
        trial_index=0,
        n_trials=task.simulation.n_trials,
        clock=ScriptedClock(EPOCH),
    )

    outcome = await driver.run(
        lambda prompt, session, _turn: replace(spec_for(env, fake_dir, prompt=prompt), session=session)
    )

    assert outcome.dialog.total_turns == 2
    assert outcome.dialog.stop_reason == "stop_token"
    assert outcome.dialog.simulator_model == SCRIPTED_MODEL
    assert [attempt.line.outcome for attempt in outcome.attempts] == [Outcome.COMPLETED, Outcome.COMPLETED]

    stored = runner.reducer.snapshot()
    assert [step.source for step in stored.steps] == ["user", "agent", "user", "agent"]
    assert [step.message for step in stored.steps if step.source == "user"] == [
        task.initial_prompt,
        SECOND_UTTERANCE,
    ]
    assert_identities(stored)

    rederived = replay(
        [line.model_dump_json() for line in lines],
        NoStallHarness(),
        requested=Requested(model="fake/model"),
        user_turns=[UserTurn(task.initial_prompt), UserTurn(SECOND_UTTERANCE, _spoken())],
    )
    assert rederived.model_dump() == stored.model_dump()


def _spoken() -> UserStepExtension:
    """What the driver put on turn 2's user step, rebuilt from the script rather than read back.

    Every field follows from the scripted inputs: the clock never advances, so the simulator's
    bracket is one instant and its duration a measured zero.
    """
    return UserStepExtension(
        turn=2,
        attempt=1,
        raw_text=SECOND_UTTERANCE,
        started_at=EPOCH,
        completed_at=EPOCH,
        generation_ms=0.0,
        simulator=SimulatorInfo(
            model=SCRIPTED_MODEL,
            input_tokens=SCRIPTED_TOKENS[0],
            output_tokens=SCRIPTED_TOKENS[1],
            stop_requested=False,
        ),
    )


@pytest.mark.usefixtures("instant_backoff")
async def test_a_dialog_whose_last_turn_is_a_retry_files_the_utterance_under_that_attempt(
    env: LocalEnvironment, fake_dir: Path
) -> None:
    """The reducer stamps the attempt, so a retried turn re-files the same utterance (arch#dialog).

    The child crashes on its first attempt and runs clean on the second, which is the only way
    a user step can exist twice for one turn.
    """
    install_fake(fake_dir, "crash_then_clean")
    lines: list[HarnessLine | RunnerLine] = []
    runner = runner_for(NoStallHarness(), env, fake_dir, lines=lines, jitter=lambda: 0.0)
    await runner.open()
    spoken = UserStepExtension(turn=99, attempt=99, raw_text="raw", simulator=SimulatorInfo(model=SCRIPTED_MODEL))

    await runner.run_turn(spec_for(env, fake_dir, prompt="go"), user=spoken)

    filed = [step for step in runner.reducer.snapshot().steps if step.source == "user" and step.extra is not None]
    assert len(filed) == 2
    extensions = [UserStepExtension.model_validate(step.extra["coder_eval"]) for step in filed]
    assert [(one.turn, one.attempt) for one in extensions] == [(1, 1), (1, 2)]
    assert {one.raw_text for one in extensions} == {"raw"}
