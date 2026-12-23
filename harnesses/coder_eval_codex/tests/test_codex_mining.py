"""`CodexHarness.after`: each spawned child's rollout, mined on the host through the environment.

The decoder may hold no I/O (R10), so `after` is the half that reaches a file, and it stores every
byte it read before anything decodes it (arch#rule-raw-stream-truth). These cases drive it on the kit's own
environment through `adapter_turn` and read back what it stored: a rollout that is absent, a thread
nothing spawned, a turn the runner stopped, and a child whose mining fails. The app-server has exited
when `after` runs, so each rollout is final and gets one look.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from codex_conformance_body import CHILD_MINED_LINE, CHILD_MODEL, CHILD_ROLLOUT, CHILD_THREAD

from coder_eval.spi import Environment, LaunchSpec
from coder_eval.testing import harness_line
from coder_eval.testing.conformance import HostSteps, adapter_turn, conformance_environment
from coder_eval_codex.contract import ROLLOUT_NOTIFICATION
from coder_eval_codex.harness import CodexHarness, _find_rollout, mine_rollouts
from coder_eval_codex.launch import sessions_root


ROLLOUT_NAME = f"rollout-2026-03-03T09-00-00-{CHILD_THREAD}.jsonl"
PENDING = ((CHILD_THREAD, CHILD_MODEL),)


def _sessions(spec: LaunchSpec, *, rollout: str | None = CHILD_ROLLOUT) -> Path:
    """The sessions directory of ``spec``'s ``CODEX_HOME``, with the child's rollout unless ``None``."""
    folder = Path(sessions_root(spec)) / "2026" / "03"
    folder.mkdir(parents=True)
    if rollout is not None:
        (folder / ROLLOUT_NAME).write_text(rollout, encoding="utf-8")
    return folder


def _count_walks(env: Environment, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every root `env.walk` is asked for."""
    walks: list[str] = []
    real = env.walk

    async def walk(root: str) -> list[str]:
        walks.append(root)
        return await real(root)

    monkeypatch.setattr(env, "walk", walk)
    return walks


def _stored(steps: HostSteps) -> list[str]:
    return [text for src, text in steps.lines if src == "stdout"]


@pytest.fixture
def built(spec: Callable[..., LaunchSpec], tmp_path: Path) -> LaunchSpec:
    return spec(home=str(tmp_path / "home"))


class TestTheLook:
    async def test_a_missing_sessions_directory_bails_at_once(
        self, tmp_path: Path, built: LaunchSpec, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            walks = _count_walks(env, monkeypatch)
            assert await _find_rollout(env, sessions_root(built), CHILD_THREAD) is None
        assert walks == []

    async def test_a_pending_rollout_absent_at_after_costs_one_look_and_logs(
        self, tmp_path: Path, built: LaunchSpec, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The app-server exited before `after` runs, so no later look could find more."""
        _sessions(built, rollout=None)
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            walks = _count_walks(env, monkeypatch)
            turn, steps = adapter_turn(env, built)
            with caplog.at_level(logging.DEBUG, logger="coder_eval_codex.harness"):
                await mine_rollouts(turn, PENDING)
        assert len(walks) == 1
        assert steps.lines == []
        assert [CHILD_THREAD in record.getMessage() for record in caplog.records] == [True]


class TestTheMining:
    async def test_each_generation_is_stored_as_the_replaced_drive_stored_it(
        self, tmp_path: Path, built: LaunchSpec, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The walk goes through the environment, under the ``CODEX_HOME`` the launch overlaid."""
        _sessions(built)
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            walks = _count_walks(env, monkeypatch)
            turn, steps = adapter_turn(env, built)
            await mine_rollouts(turn, PENDING)
        assert walks == [sessions_root(built)]
        assert _stored(steps) == [CHILD_MINED_LINE]

    async def test_a_thread_with_no_rollout_of_its_own_stores_nothing(self, tmp_path: Path, built: LaunchSpec) -> None:
        folder = _sessions(built, rollout=None)
        (folder / "rollout-2026-03-03T09-00-00-another.jsonl").write_text("{}\n", encoding="utf-8")
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            turn, steps = adapter_turn(env, built)
            await mine_rollouts(turn, PENDING)
        assert steps.lines == []

    async def test_a_turn_that_spawned_no_child_walks_nothing(self, tmp_path: Path, built: LaunchSpec) -> None:
        """Nothing pending means no root to build: a spec with no HOME would refuse one."""
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            turn, steps = adapter_turn(env, replace(built, home=None))
            await mine_rollouts(turn, ())
        assert steps.lines == []

    async def test_a_turn_the_runner_stopped_still_mines_the_rollout(self, tmp_path: Path, built: LaunchSpec) -> None:
        """A stop does not unbill the child: its generations are booked on every stop (arch#codex)."""
        _sessions(built)
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            turn, steps = adapter_turn(env, built, stopped=lambda: True)
            await mine_rollouts(turn, PENDING)
        assert _stored(steps) == [CHILD_MINED_LINE]

    async def test_a_child_whose_mining_fails_is_logged_and_the_next_is_still_mined(
        self, tmp_path: Path, built: LaunchSpec, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _sessions(built)
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            real = env.read

            async def read(path: str) -> bytes:
                if "broken" in path:
                    raise OSError("unreadable")
                return await real(path)

            monkeypatch.setattr(env, "read", read)
            (Path(sessions_root(built)) / "2026" / "03" / "rollout-2026-03-03T09-00-00-broken.jsonl").write_text(
                CHILD_ROLLOUT, encoding="utf-8"
            )
            turn, steps = adapter_turn(env, built)
            with caplog.at_level(logging.ERROR, logger="coder_eval_codex.harness"):
                await mine_rollouts(turn, (("broken", None), *PENDING))
        assert _stored(steps) == [CHILD_MINED_LINE]
        assert ["broken" in record.getMessage() for record in caplog.records] == [True]


class TestAfter:
    async def test_after_mines_each_child_the_decoder_saw_spawned(self, tmp_path: Path, built: LaunchSpec) -> None:
        """`after` reads the decoder's own pending children, which the turn's stored lines registered."""
        spawn = {
            "type": "collabAgentToolCall",
            "id": "spawn_1",
            "tool": "spawnAgent",
            "status": "completed",
            "model": CHILD_MODEL,
            "receiver_thread_ids": [CHILD_THREAD],
            "sender_thread_id": "parent",
        }
        harness = CodexHarness()
        for method in ("item/started", "item/completed"):
            line = json.dumps({"method": method, "params": {"thread_id": "parent", "turn_id": "t", "item": spawn}})
            list(harness.decode(harness_line(line)))
        _sessions(built)
        async with conformance_environment(tmp_path, task_id="plugin/codex") as env:
            turn, steps = adapter_turn(env, built)
            await harness.after(turn)
        assert _stored(steps) == [CHILD_MINED_LINE]
        assert ROLLOUT_NOTIFICATION in CHILD_MINED_LINE
