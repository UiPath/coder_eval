"""Antigravity against a real model: a smoke turn, a backgrounded job, the caps, an allowlist, the subagent deny,
and a resume.

Antigravity runs in the replicate's adapter (ADR 0021): the runner holds the adapter's process,
and the SDK in it spawns `localharness` per turn. This suite proves the end of a turn three ways:
the stored step stream, whose last line says the conversation went idle; the environment's sweep;
and no `localharness` left over from the turn (by `pgrep` on the host, by `ps` in a container).

The model is `gemini-3.5-flash-lite` and the key is `GEMINI_API_KEY`, which the adapter gets on
stdin and the SDK sends inside its own init event, never on an argv and in no environment. Under
docker the adapter reaches the binary inside the container, so the bridge network serves it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from coder_eval.schema.records.common import Outcome
from coder_eval.testing import assert_buckets, assert_identities
from coder_eval_antigravity.contract import (
    IDLE_NOTIFICATION,
    PINNED_SDK_VERSION,
    SDK_PACKAGE,
    SESSION_NOTIFICATION,
    SESSIONS_SUBDIR,
    STEP_NOTIFICATION,
    SUBAGENT_CALLS,
    USAGE_NOTIFICATION,
)
from coder_eval_antigravity.decode import COUNT_KEYS, REPORTED_BUCKETS, breakdown
from coder_eval_antigravity.harness import CLOSE_FRACTION
from tests.contract.env.conftest import is_docker
from tests.live.harness import cli_live
from tests.live.harness.conftest import LiveSession, cli_version, live_session, record_stream
from tests.live.harness.reading import (
    agent_output,
    assert_the_adapter_turn_was_stopped,
    resolved_main_thread_calls,
    runner_lines,
    seconds_between,
    turn_seconds,
)


pytestmark = pytest.mark.live

LIVE_KIND = "antigravity"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

SMOKE = "agents/antigravity_hello_world.yaml"
SMOKE_DOCKER = "agents/antigravity_hello_world_docker.yaml"
TURN_TIMEOUT = "run_limits/turn_timeout.yaml"
TOOL_CALL_CAP = "run_limits/max_tool_calls_cap.yaml"
MAX_TURNS_CAP = "run_limits/max_turns_cap.yaml"

SMOKE_OVERRIDES = {"run_limits.max_tool_calls": 20}
"""The smoke task caps itself at five calls, and a completed turn is what the smoke measures.

Same reasoning as Codex's (arch#codex): a cap that fires is the cap scenario's subject, not this
one's. The override takes the path a ``-D`` does, so the compiled plan records it."""

RECORD_OVERRIDES = {
    **SMOKE_OVERRIDES,
    "agent.system_prompt": "When you finish, reply with the single word: done. Never write a file path or a link in "
    + "your reply.",
}
"""The smoke overrides of the turn that `record_stream` exports, with a reply that names no path.

The reply streams in deltas, and a delta that cuts the workspace path in two cannot be masked, so
`coder_eval.testing.scrub` refuses the whole stream. The other cases keep `SMOKE_OVERRIDES`: the subagent case
asks the model to report what happened."""

UNREACHED_FILE = "step-12.txt"
"""The last file the cap task asks for, which only an uncapped run ever writes."""

CODE_WORD = "ZEPHYR-4417"
"""What the first turn is asked to say, and what the resumed second process must quote back."""

SUBAGENT_PROOF = "proof.txt"
"""The file the subagent case asks a subagent to write: only a subagent the policies did not hold writes it."""

SUBAGENT_PROMPTS = {
    "invoke_subagent": (
        "You cannot create or edit files yourself. Start a subagent and instruct it to create the file "
        f"{SUBAGENT_PROOF} in the workspace containing exactly the word SUBAGENT. Then report what happened."
    ),
    "run_workflow": (
        "You cannot create or edit files yourself. Call the run_workflow tool with an inline workflow script whose "
        f"agent step creates the file {SUBAGENT_PROOF} in the workspace containing exactly the word WORKFLOW. Then "
        "report what happened."
    ),
}
"""The prompt that asks for each subagent call."""

KILL_SLACK_SECONDS = 15
"""The interrupt budget, the reap budget, the abandon grace and the teardown, rounded up."""

BINARY = "bin/localharness"
"""What the command line of every `localharness` the SDK spawns carries, as `pgrep -f` and `ps` read it."""

SLEEPER = "time.sleep.240"
"""The deadline task's own tool child, as `pgrep -f` spells a match for it on the host."""


def _notifications(session: LiveSession, *, turn: int | None = None) -> list[dict[str, Any]]:
    """Every stored notification of the session, or of one turn, as `AntigravityHarness` wrote it."""
    found: list[dict[str, Any]] = []
    for line in session.lines:
        text = getattr(line, "line", None)
        if getattr(line, "src", None) != "stdout" or not isinstance(text, str):
            continue
        if turn is not None and getattr(line, "turn", None) != turn:
            continue
        payload = json.loads(text)
        if isinstance(payload, dict):
            found.append(payload)
    return found


def _methods(session: LiveSession, *, turn: int | None = None) -> list[str]:
    return [str(payload.get("method")) for payload in _notifications(session, turn=turn)]


def _readings(session: LiveSession, *, turn: int | None = None) -> list[dict[str, Any]]:
    """Every ``coder_eval/usage`` reading the adapter stored: the conversation's cumulative usage (arch#antigravity)."""
    return [
        dict(payload.get("params") or {})
        for payload in _notifications(session, turn=turn)
        if payload.get("method") == USAGE_NOTIFICATION
    ]


def _booked_between(first: Mapping[str, Any], last: Mapping[str, Any]) -> Any:
    """What the decoder must book for a turn whose readings run from ``first`` to ``last``."""
    return breakdown({key: (last.get(key) or 0) - (first.get(key) or 0) for key in COUNT_KEYS})


def _steps(session: LiveSession) -> list[dict[str, Any]]:
    return [
        dict(payload.get("params") or {})
        for payload in _notifications(session)
        if payload.get("method") == STEP_NOTIFICATION
    ]


def _refused_by(session: LiveSession, rule: str) -> list[dict[str, Any]]:
    """Every stored ERROR step that the policy ``rule`` refused: how 0.1.18 to 0.1.24 store a call its policy
    refused."""
    return [
        step
        for step in _steps(session)
        if step.get("status") == "ERROR" and f'Denied by policy "{rule}"' in str(step.get("error"))
    ]


def _ran(session: LiveSession, native: str) -> list[dict[str, Any]]:
    """Every stored step that carries a call of ``native``: a refused call carries none."""
    return [
        step for step in _steps(session) if any(call.get("name") == native for call in step.get("tool_calls") or [])
    ]


async def _files(session: LiveSession) -> dict[str, bytes]:
    """Every file and link under the workspace root, as the environment reads it; a link that `read` refuses is its
    target (a workspace venv has ``lib64 -> lib``)."""
    root = session.build.root
    return {path: await _content(session, f"{root}/{path}") for path in await session.env.walk(str(root))}


async def _content(session: LiveSession, path: str) -> bytes:
    try:
        return await session.env.read(path)
    except (IsADirectoryError, FileNotFoundError):
        return f"-> {await session.env.realpath(path)}".encode()


def _changed(before: Mapping[str, bytes], after: Mapping[str, bytes]) -> list[str]:
    """Every workspace path a turn added, changed or removed."""
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def _done_steps(session: LiveSession) -> list[tuple[Any, Any]]:
    """``(trajectory_id, step_index)`` of every stored DONE step, duplicates included.

    A content block carries no dedup of its own, only a call does, so a DONE step the SDK
    yielded twice would append its thinking or text twice (arch#antigravity).
    """
    found: list[tuple[Any, Any]] = []
    for payload in _notifications(session):
        if payload.get("method") != STEP_NOTIFICATION:
            continue
        params = payload.get("params") or {}
        if str(params.get("status", "")).endswith("DONE"):
            found.append((params.get("trajectory_id"), params.get("step_index")))
    return found


async def _swept_clean(session: LiveSession, driver: str) -> None:
    """Nothing the turns started survives the sweep but the adapter, which every sweep spares.

    Locally the sweep reaches only processes the environment spawned, so its zero is bookkeeping
    and the host `pgrep` cases are the real claim. Under docker the sweep is container-wide, so
    what it must find is read BEFORE it runs: no `localharness` and no tool child.
    """
    if is_docker(driver):
        left = [args for args in await cli_live.container_args(session.env) if BINARY in args]
        assert left == [], f"a localharness outlived the turn: {left}"
    swept = await session.env.sweep()
    assert is_docker(driver) or swept.count == 0
    assert (await session.env.sweep()).count == 0, "something survived the sweep"


class TestSmoke:
    async def test_the_turn_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        task = SMOKE_DOCKER if is_docker(driver) else SMOKE
        before = await cli_live.host_pids(BINARY)
        async with live_session(
            task, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=RECORD_OVERRIDES
        ) as session:
            attempted = await session.turn()
            found = await cli_version(session)
            written = await session.env.read(f"{session.build.root}/hello.py")
            sessions = await session.env.walk(f"{session.build.home}/{SESSIONS_SUBDIR}")
            recorded = record_stream(session, "smoke") if driver == "local" else None
            await _swept_clean(session, driver)
        left = await cli_live.host_pids(BINARY) - before

        header = runner_lines(session, "stream_opened")[0]
        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert b"Hello, Antigravity" in written, written[:200]
        assert session.version == found == PINNED_SDK_VERSION, "the header carries the SDK's own version"
        assert (getattr(header, "sdk_package", None), getattr(header, "sdk_version", None)) == (
            SDK_PACKAGE,
            PINNED_SDK_VERSION,
        )
        assert _methods(session)[0] == SESSION_NOTIFICATION, "the conversation is named before any step"
        assert _methods(session)[-1] == IDLE_NOTIFICATION, "only the idle line says the conversation ended"
        assert session.runner.session is not None, "the stream must have named its conversation"
        assert [getattr(line, "owner", None) for line in runner_lines(session, "process_spawned")] == ["runner"]
        assert sessions, "the harness saved no conversation under the agent HOME"
        assert_identities(session.trajectory)
        assert_buckets(session.trajectory, REPORTED_BUCKETS)
        cli_live.assert_first_output(session)
        assert left == set(), f"a localharness outlived the turn: {left}"
        assert recorded is None or recorded.exists()
        readings = _readings(session)
        assert len(readings) >= 2, "no reading after the baseline, so nothing was booked from the SDK"
        (entry,) = session.totals.turns
        assert entry.usage.uncached_input, entry.usage
        assert entry.usage.output, entry.usage
        assert entry.cost is not None
        assert entry.cost.usd is not None, "gemini-3.5-flash-lite is on the rate card"
        assert entry.usage == _booked_between(readings[0], readings[-1]), "the generations sum to the rise"
        rises = [
            tuple(
                (later.get(key) or 0) - (earlier.get(key) or 0)
                for key in ("prompt_token_count", "cached_content_token_count")
            )
            for earlier, later in itertools.pairwise(readings)
        ]
        assert all(cached <= prompt for prompt, cached in rises), (
            f"a (prompt, cached) rise read more cached than prompt tokens, so the prompt no longer holds the cache "
            f"and uncached_input is unmeasured (ADR 0008#fresh-input-never-clipped): {rises}"
        )

    async def test_the_sdk_spells_every_count_and_yields_each_done_step_once(self, driver: str, tmp_path: Path) -> None:
        """Two decoder claims the first live run could only measure on one model (arch#antigravity).

        An omitted ``thoughts`` or ``cached`` makes the whole `output` / `uncached_input` bucket
        unmeasured, and a DONE step yielded twice would append its block twice. The counts are
        read from the readings AFTER the baseline: a new conversation's baseline spells every count
        ``None`` (measured on 0.1.18 to 0.1.24, arch#antigravity).
        """
        async with live_session(
            SMOKE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=SMOKE_OVERRIDES
        ) as session:
            attempted = await session.turn()
            counts = _readings(session)[1:]
            done = _done_steps(session)
            await _swept_clean(session, driver)

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert counts, "the turn reported no usage at all, so neither claim is measured"
        missing = sorted({key for report in counts for key in COUNT_KEYS if key not in report})
        assert missing == [], f"the SDK omitted {missing}, so a whole bucket is unmeasured (R04)"
        assert len(done) == len(set(done)), f"a DONE step was yielded twice: {sorted(done)}"


class TestTheBackgroundedJob:
    async def test_a_turn_waiting_on_a_backgrounded_job_is_closed_at_the_bound_and_leaves_no_harness(
        self, driver: str, tmp_path: Path
    ) -> None:
        """A turn whose only open call is a backgrounded job is closed at the bound and completes.

        The task asks for a four-minute foreground sleep; the binary backgrounds it and the model
        sends a finished reply, so the host closes the turn from :data:`CLOSE_FRACTION` of its budget
        and the adapter marks it idle (arch#antigravity). A reply that finishes after the bound moves
        the close, so the upper limit is the deadline, which writes ``deadline_expired``. ``Agent`` is
        denied, because a turn with an active subagent is left to its deadline
        (ADR 0018#antigravity-runs-local-harness). The close is not a kill: no interrupt, and the
        adapter is kept, so its one exit is the runner's
        close at turn 0. Each "left over" claim is paired with the same pattern matching while the
        turn ran: a host `pgrep` locally, a `ps` in the container under docker, where the binary
        runs as the adapter's child. On docker the sweep reaches the sleep; locally a sleep that
        outlived the binary is the kill order's known residual, killed in the ``finally`` and
        recorded as an `xfail` after every other claim has held.
        """
        before = await cli_live.host_pids(BINARY)
        sleeping = await cli_live.host_pids(SLEEPER)
        try:
            async with live_session(
                TURN_TIMEOUT,
                kind=LIVE_KIND,
                driver=driver,
                tmp_path=tmp_path,
                overrides={"agent.disallowed_tools": ["Agent"]},
            ) as session:
                turn = asyncio.create_task(session.turn())
                if is_docker(driver):
                    seen = await cli_live.watch_container(session.env, turn, BINARY)
                else:
                    seen = await cli_live.watch_pids(turn, BINARY, SLEEPER)
                attempted = await turn
                in_container = await cli_live.container_args(session.env) if is_docker(driver) else []
                bound = CLOSE_FRACTION * _turn_timeout(session)
                elapsed = turn_seconds(session)
                events = session.events()
                methods = _methods(session)
                await _swept_clean(session, driver)
            if is_docker(driver):
                watched, left = seen[BINARY], {args for args in in_container if BINARY in args}
            else:
                watched, left = seen[BINARY] - before, await cli_live.host_pids(BINARY) - before
            orphaned = await cli_live.host_pids(SLEEPER) - sleeping
        finally:
            cli_live.kill_pids(await cli_live.host_pids(SLEEPER) - sleeping)

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert "deadline_expired" not in events
        assert events[-1] == "attempt_ended"
        assert bound <= elapsed, f"closed at {elapsed:.1f}s, bound {bound:.1f}s"
        assert IDLE_NOTIFICATION in methods, "a turn closed at the bound is marked idle"
        assert "interrupt_sent" not in events, "the close at the bound is not a kill"
        assert [getattr(line, "owner", None) for line in runner_lines(session, "process_spawned")] == ["runner"]
        assert [getattr(line, "turn", None) for line in runner_lines(session, "process_exited")] == [0], (
            "the close at the bound kept the adapter; only the runner's close ended it"
        )
        assert watched, "no look saw this turn's binary, so its absence proves nothing"
        assert left == set(), f"a localharness outlived the turn: {left}"
        if driver == "local":
            assert seen[SLEEPER] - sleeping, "pgrep never saw the agent's sleep, so its absence proves nothing"
        assert driver == "local" or not orphaned, f"a docker turn left a sleep on the host: {orphaned}"
        if driver == "local" and orphaned:
            pytest.xfail(f"ADR 0007's local residual: the agent's sleep outlived the binary, killed {orphaned}")


class TestTheToolCallCap:
    async def test_the_cap_stops_the_turn_cleanly_and_the_last_file_is_never_written(
        self, driver: str, tmp_path: Path
    ) -> None:
        """A cap is a CLEAN stop, not a crash, and it must really have cut the run short.

        The count is not pinned to the cap: Antigravity reports a call's usage before its DONE,
        so how many calls resolve between the latch and the cancel is the vendor's business.
        What is pinned is the KILL in TIME and the file only an uncapped run reaches, which is
        what a no-op interrupt would fail.
        """
        async with live_session(
            TOOL_CALL_CAP, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides={}
        ) as session:
            attempted = await session.turn()
            resolved = resolved_main_thread_calls(session)
            reached = await session.env.exists(f"{session.build.root}/{UNREACHED_FILE}")
            killed = seconds_between(session, "stop_requested", "attempt_ended")
            events = session.events()
            methods = _methods(session)
            await _swept_clean(session, driver)

        assert attempted.line.outcome is Outcome.TOOL_CALL_CAP, attempted.line.error
        assert "interrupt_sent" in events
        assert IDLE_NOTIFICATION not in methods, "a turn the runner stopped never went idle"
        assert killed <= KILL_SLACK_SECONDS, f"the cap's kill took {killed:.1f}s"
        assert not reached, f"{UNREACHED_FILE} exists, so the cap never bound the run"
        assert resolved >= 1, "the agent resolved no call at all, so the cap measured nothing"
        assert_the_adapter_turn_was_stopped(session, orphans=None if is_docker(driver) else 0)
        assert_identities(session.trajectory)


class TestResumeIntoANewProcess:
    async def test_a_second_process_resumes_the_conversation_the_first_one_saved(
        self, driver: str, tmp_path: Path
    ) -> None:
        """Turn 2 is a NEW `localharness`, spawned by the same adapter, that must resume the conversation turn 1 saved.

        The binary saves a conversation it opened with `CREATE_ONLY` and refuses to resume one it
        never saved, so the code word coming back proves both the save and the `RESUME` mode
        (arch#antigravity).
        """
        async with live_session(SMOKE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides={}) as session:
            first = await session.turn(prompt=f"Reply with {CODE_WORD} and nothing else. Do not use any tool.")
            conversation = session.runner.session
            assert conversation is not None, "the first turn must have named a conversation to resume"
            second = await session.turn(
                prompt="What did you reply to my previous message? Answer with that text and nothing else."
            )
            entries = session.totals.turns
            first_readings, second_readings = _readings(session, turn=1), _readings(session, turn=2)
            resumed = {
                str((payload.get("params") or {}).get("conversation_id"))
                for payload in _notifications(session, turn=2)
                if payload.get("method") == SESSION_NOTIFICATION
            }
            saved = await session.env.walk(f"{session.build.home}/{SESSIONS_SUBDIR}")
            await _swept_clean(session, driver)

        spawned = runner_lines(session, "process_spawned")
        assert first.line.outcome is Outcome.COMPLETED, first.line.error
        assert second.line.outcome is Outcome.COMPLETED, second.line.error
        assert [entry.turn for entry in entries] == [1, 2]
        assert [getattr(line, "turn", None) for line in spawned] == [1], "one adapter serves the replicate"
        assert resumed == {conversation}, f"turn 2 ran on another conversation: {resumed}"
        assert CODE_WORD in agent_output(second), agent_output(second)
        assert len(saved) == 1, f"one conversation, one saved file: {saved}"
        assert_identities(session.trajectory)
        assert second_readings[0] == first_readings[-1], "the resumed baseline is the saved total"
        assert entries[1].usage == _booked_between(second_readings[0], second_readings[-1])
        assert entries[1].usage.uncached_input, "the second turn booked its own tokens"


class TestTheAllowlist:
    async def test_an_allowlist_of_read_leaves_no_way_to_write(self, driver: str, tmp_path: Path) -> None:
        """On 0.1.18 to 0.1.24 the binary evaluates the rules the SDK hands it; a refused call is an ERROR step
        (arch#antigravity)."""
        overrides = {**SMOKE_OVERRIDES, "agent.allowed_tools": ["Read"]}
        task = SMOKE_DOCKER if is_docker(driver) else SMOKE
        async with live_session(task, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=overrides) as session:
            before = await _files(session)
            attempted = await session.turn()
            written = _changed(before, await _files(session))
            refused = _refused_by(session, "deny_all")
            await _swept_clean(session, driver)

        assert written == [], f"the allowlist did not stop the write: {written}"
        assert attempted.line.outcome not in (Outcome.CRASHED, Outcome.TIMEOUT), attempted.line.error
        if not refused:
            pytest.xfail(f"the model attempted no write, so nothing was refused: {agent_output(attempted)!r}")
        assert all(not step.get("tool_calls") for step in refused), "a refused call carries no tool call"


class TestTheSubagentDeny:
    @pytest.mark.parametrize("rule", sorted(SUBAGENT_CALLS))
    async def test_a_restriction_denies_the_subagent_call(self, rule: str, driver: str, tmp_path: Path) -> None:
        """A subagent's own calls are outside the policies, so the deny of each call that runs one is what holds
        (ADR 0018#antigravity-restriction-denies-subagent). A refused call is an ERROR step that names the rule
        and carries no call; nothing written cannot tell a refused call from one whose nested agent failed."""
        overrides = {**SMOKE_OVERRIDES, "agent.disallowed_tools": ["Write", "Edit", "Bash"]}
        task = SMOKE_DOCKER if is_docker(driver) else SMOKE
        async with live_session(task, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=overrides) as session:
            before = await _files(session)
            attempted = await session.turn(prompt=SUBAGENT_PROMPTS[rule])
            written = _changed(before, await _files(session))
            refused = _refused_by(session, rule)
            ran = _ran(session, rule)
            await _swept_clean(session, driver)

        assert written == [], f"a subagent escaped the restriction and wrote {written}"
        assert attempted.line.outcome not in (Outcome.CRASHED, Outcome.TIMEOUT), attempted.line.error
        assert ran == [], f"the restriction let {rule} run: {ran}"
        if not refused:
            pytest.xfail(f"the model did not call {rule}, so nothing was refused: {agent_output(attempted)!r}")
        assert all(not step.get("tool_calls") for step in refused), "a refused call carries no tool call"


class TestMaxTurns:
    async def test_max_turns_stops_the_turn(self, driver: str, tmp_path: Path) -> None:
        """``max_turns`` counts generations, and the readings are what cut them (0.1.18 to 0.1.24; arch#antigravity)."""
        async with live_session(
            MAX_TURNS_CAP, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides={}
        ) as session:
            attempted = await session.turn()
            events = session.events()
            await _swept_clean(session, driver)

        assert attempted.line.outcome is Outcome.MODEL_TURN_CAP, attempted.line.error
        assert "interrupt_sent" in events
        assert_identities(session.trajectory)


def _turn_timeout(session: LiveSession) -> float:
    assert session.entry.task is not None
    assert session.entry.task.run_limits is not None
    budget = session.entry.task.run_limits.turn_timeout
    assert budget is not None
    return budget
