"""Codex against a real model, on every driver: a smoke turn, a sub-agent, the deadline, a resume.

Codex runs in its adapter (ADR 0021): the SDK there spawns ``codex app-server``, so the process the
runner holds is the adapter, and the app-server's exit code is the adapter's to read. What a `cli`
kind proves with a reaped exit code, this suite proves three other ways: the vendor's own stream,
whose ``turn/completed`` says ``interrupted`` when the cooperative stop reached the agent; the
environment's sweep, which is container-wide under docker; and no app-server left over from the
turn, read by `pgrep` on the host locally and by ``ps`` inside the container under docker
(arch#codex).

The model is the one `CODEX_MODEL` names, on the custom provider `CODEX_BASE_URL` registers, or
on the binary's default provider when that is unset. A model that spawns no sub-agent records an
`xfail`, never a skip.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.docker_args import keepalive_seconds
from coder_eval.schema.records.atif import Step
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import agent_extension
from coder_eval.testing import assert_buckets, assert_identities
from coder_eval_codex.contract import (
    CODEX_HOME_SUBDIR,
    COLLAB_SPAWN_TOOL,
    CUSTOM_PROVIDER_ID,
    PINNED_SDK_VERSION,
    ROLLOUT_NOTIFICATION,
    SDK_PACKAGE,
    SESSIONS_SUBDIR,
    THREAD_OPENED_NOTIFICATION,
)
from coder_eval_codex.launch import custom_provider
from coder_eval_codex.rollout import find_rollout
from coder_eval_codex.settings import CodexSettings
from coder_eval_codex.usage import REPORTED_BUCKETS
from tests.contract.env.conftest import is_docker
from tests.live.harness import cli_live
from tests.live.harness.conftest import LIVE_KINDS, LiveSession, cli_version, live_session, record_stream
from tests.live.harness.reading import (
    agent_output,
    assert_the_adapter_turn_was_stopped,
    assert_the_kill_ended_the_turn,
    main_thread_steps,
    nested_steps,
    runner_lines,
)


pytestmark = pytest.mark.live

LIVE_KIND = "codex"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

SMOKE = "agents/codex_hello_world.yaml"
SMOKE_OVERRIDES = {"run_limits.max_tool_calls": 20, "agent.effort": "low"}
"""The smoke task caps itself at five calls, and a completed turn is what the smoke measures.

On docker gpt-5.4 once spent its five on a listing through an ``rg`` the image did not then carry,
and the cap stopped the turn before the file was written: that is the cap working, which is not
this case's subject. The override takes the path a ``-D`` does, so the compiled plan says so. The
image ships ``rg`` now. The effort makes the smoke prove that the real binary accepts an effort on
``turn/start`` together with the pinned output cap and web search."""
SUBAGENT = "agents/codex_subagent_test.yaml"
SPAWN_V2 = {f"{CODEX_HOME_SUBDIR}/config.toml": "[features]\nmulti_agent_v2 = true\n"}
"""The Codex config that offers the v2 spawn. Without it the model's catalog entry selects the version."""
MOCK_PATH = "mock_path_dirs_smoke.yaml"
MOCK_MARKER = "MOCK_PATH_OK from say_hello"
"""What the task's own mock ``say_hello`` prints, and a real command never would."""
TURN_TIMEOUT = "run_limits/turn_timeout.yaml"

CODE_WORD = "ZEPHYR-4417"
"""What the first turn is asked to say, and what the resumed second process must quote back."""

APP_SERVER = "app-server --listen"
"""What the command line of every app-server the SDK spawns carries."""

SLEEPER = "time.sleep.240"
"""The deadline task's own tool child, as `pgrep -f` spells a match for it on the host."""

INTERRUPTED = "interrupted"
"""The ``turn/completed`` status that says the vendor's own interrupt reached the agent."""

DEFAULT_PROVIDER_ID = "openai"
"""The provider a thread opened with no ``model_provider`` runs on.

Measured, not assumed: `thread/start`'s own ``model_provider`` on 0.156.1 with a fresh
``CODEX_HOME`` and no provider named, with no model call."""

CURATED_SYNC = ("plugins-clone", "github.com/openai/plugins")
"""What the command line of the app-server's own curated-plugins sync carries, and nothing else's.

Codex 0.156.1 starts a background ``git fetch`` of that repository whenever an app-server starts
(the ``plugins`` feature, on by default), and the fetch outlives the app-server. A short turn ends
before the fetch does, so the container still runs it when the turn is over (arch#codex)."""

DOCKER_INIT = "/sbin/docker-init"
"""The container's own init, which the sweep spares and no turn started."""


def _adapter_args(session: LiveSession) -> str:
    """The live adapter's command line, as ``ps`` prints it: the one process a turn leaves running."""
    runtime = session.env.adapter_runtime
    return f"{runtime.python} -I {runtime.launcher} {runtime.module} --kit {runtime.site_packages}"


async def _swept_clean(session: LiveSession, driver: str) -> None:
    """Nothing the turns started survives the sweep but the adapter, and the curated-plugins sync.

    Locally the sweep reaches only processes the environment spawned, so its zero is bookkeeping
    and the host `pgrep` cases are the real claim. Under docker the sweep is container-wide, so
    what it must find is read BEFORE it runs: no app-server, no tool child, only the live adapter,
    which every sweep spares, and the sync an app-server starts on its own and does not wait for.
    """
    if is_docker(driver):
        spared = {f"sleep {keepalive_seconds(session.env.spec)}", _adapter_args(session)}
        left = [
            args
            for args in await cli_live.container_args(session.env)
            if not args.startswith(("ps ", DOCKER_INIT)) and args not in spared
        ]
        assert all(any(mark in args for mark in CURATED_SYNC) for args in left), f"the turn left {left}"
    swept = await session.env.sweep()
    assert is_docker(driver) or swept.count == 0
    assert (await session.env.sweep()).count == 0, "something survived the sweep"


def _notifications(session: LiveSession, *, turn: int | None = None) -> list[dict[str, Any]]:
    """Every stored notification of the session, or of one turn, as `CodexHarness` wrote it."""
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


def _turn_statuses(session: LiveSession) -> list[str]:
    """The status of every ``turn/completed`` the SDK yielded, in order."""
    return [
        str(payload["params"]["turn"]["status"])
        for payload in _notifications(session)
        if payload.get("method") == "turn/completed"
    ]


async def _rollout(session: LiveSession, thread: str) -> list[dict[str, Any]]:
    """The app-server's own rollout of one thread, read inside the environment.

    It records what the server ran each turn on: each turn writes a ``turn_context`` naming its
    model, and the thread's one ``session_meta`` names the provider it was created on. The stream
    names only the model the thread was opened with (``coder_eval/thread_opened``).
    """
    root = f"{session.build.home}/{CODEX_HOME_SUBDIR}/{SESSIONS_SUBDIR}"
    found = find_rollout(await session.env.walk(root), thread)
    assert found is not None, f"no rollout of thread {thread} under {root}"
    text = (await session.env.read(f"{root}/{found}")).decode("utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _payloads(entries: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [
        entry["payload"] for entry in entries if entry.get("type") == kind and isinstance(entry.get("payload"), dict)
    ]


def _model() -> str:
    model = LIVE_KINDS[LIVE_KIND].model.resolve()
    assert model is not None
    return model


def _provider() -> str:
    """The provider this session's threads were opened on, read from the settings the turn read."""
    return CUSTOM_PROVIDER_ID if custom_provider(CodexSettings()) is not None else DEFAULT_PROVIDER_ID


class TestSmoke:
    async def test_the_turn_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        before = await cli_live.host_pids(APP_SERVER)
        async with live_session(
            SMOKE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=SMOKE_OVERRIDES
        ) as session:
            attempted = await session.turn()
            found = await cli_version(session)
            written = await session.env.read(f"{session.build.root}/hello.py")
            recorded = record_stream(session, "smoke") if driver == "local" else None
            await _swept_clean(session, driver)
        left = await cli_live.host_pids(APP_SERVER) - before

        header = runner_lines(session, "stream_opened")[0]
        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert b"Hello, Codex" in written, written[:200]
        assert session.version == found, "the header must carry this environment's own codex version"
        assert (getattr(header, "sdk_package", None), getattr(header, "sdk_version", None)) == (
            SDK_PACKAGE,
            PINNED_SDK_VERSION,
        )
        assert session.totals.requested.model == _model()
        assert session.totals.applied.model == _model(), "the record must name the model the app-server applied"
        assert session.runner.session is not None, "the stream must have named its thread"
        assert _turn_statuses(session) == ["completed"]
        assert [getattr(line, "owner", None) for line in runner_lines(session, "process_spawned")] == ["runner"]
        assert_identities(session.trajectory)
        assert_buckets(session.trajectory, REPORTED_BUCKETS)
        cli_live.assert_first_output(session)
        assert left == set(), f"an app-server outlived the turn: {left}"
        assert recorded is None or recorded.exists()


class TestSkills:
    """The probe skill is copied where codex discovers it and engaged, on both drivers (arch#codex)."""

    async def test_the_staged_skill_is_engaged(self, driver: str, tmp_path: Path) -> None:
        await cli_live.skills(LIVE_KIND, driver=driver, tmp_path=tmp_path)


class TestTheMockPathOnTheHost:
    """Codex runs each command in a login shell, which resets PATH; the build's login-shell dir
    puts the mocks back and restores the HOME the session used."""

    async def test_the_mock_answers_first_and_home_is_the_sessions(self, driver: str, tmp_path: Path) -> None:
        if driver != "local":
            pytest.skip("the login-shell dir exists on the local driver only")
        async with live_session(MOCK_PATH, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn(
                prompt="Run exactly this shell command and report its raw output: say_hello; echo HOME=$HOME"
            )
            await _swept_clean(session, driver)

        stored = "\n".join(line.model_dump_json() for line in session.lines)
        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert session.build.login_shell_home is not None
        assert MOCK_MARKER in stored, agent_output(attempted)
        assert f"HOME={session.build.home}" in stored, agent_output(attempted)


class TestSubagent:
    async def test_a_delegated_task_produces_a_nested_thread_mined_from_its_rollout(
        self, driver: str, tmp_path: Path
    ) -> None:
        """The child's own steps come from its on-disk rollout, stored on the stream before the fold.

        Codex streams nothing of a child's inner work to the parent. `after` mines the rollout
        and notifies each generation as a ``coder_eval/rollout`` line, so the nested steps are a
        replay of stored bytes like every other step (arch#codex).
        """
        await _nested_thread(driver, tmp_path, "subagent")

    async def test_a_v2_spawn_nests_the_child_s_commands(self, driver: str, tmp_path: Path) -> None:
        """A v2 spawn opens the child as a v1 spawn does, and the child's script is its commands.

        `SPAWN_V2` selects the spawn shape (ADR 0018#codex-v2-spawn-started-item). A code-mode
        script that wrote records is recorded as the commands it ran, so no nested `exec` is left
        (ADR 0018#codex-child-rows-from-records). A script that wrote no record is an `xfail`.
        """
        nested, spawned = await _nested_thread(driver, tmp_path, "subagent_v2", home_files=SPAWN_V2)
        assert all("agent_path" in arguments for arguments in spawned), f"a spawn went through v1: {spawned}"
        names = [call.function_name for step in nested for call in step.tool_calls or []]
        if "exec" in names:
            pytest.xfail(f"a child script wrote no records, so it stays one exec row: {names}")
        assert "Bash" in names, f"the child ran no command that a record names: {names}"


async def _nested_thread(
    driver: str, tmp_path: Path, name: str, home_files: Mapping[str, str] | None = None
) -> tuple[list[Step], list[dict[str, Any]]]:
    """Run the sub-agent task and hold its nested steps to its spawns and its mined rollouts.

    A model that spawns no sub-agent is an `xfail`, never a skip. Returns the nested steps and
    the arguments of each spawn call.
    """
    async with live_session(
        SUBAGENT, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, home_files=home_files
    ) as session:
        attempted = await session.turn()
        nested = nested_steps(session)
        spawns = {
            call.tool_call_id: call.arguments or {}
            for step in main_thread_steps(session)
            for call in step.tool_calls or []
            if call.function_name == "Agent" and (call.arguments or {}).get("operation") == COLLAB_SPAWN_TOOL
        }
        mined = {
            str(payload["params"]["thread_id"])
            for payload in _notifications(session)
            if payload.get("method") == ROLLOUT_NOTIFICATION
        }
        recorded = record_stream(session, name) if driver == "local" else None
        await _swept_clean(session, driver)

    assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
    if not spawns:
        pytest.xfail(f"the model spawned no sub-agent, so no child thread exists: {agent_output(attempted)!r}")
    threads = {extension.thread_id for step in nested if (extension := agent_extension(step)) is not None}
    parents = {extension.parent_tool_call_id for step in nested if (extension := agent_extension(step)) is not None}
    assert nested, "the model spawned a sub-agent and no nested step was folded"
    assert parents <= spawns.keys(), f"a nested step hangs off no spawn call: {parents - spawns.keys()}"
    assert mined, "the spawned thread's rollout was never mined onto the stream"
    assert threads <= mined, f"a nested thread was folded from no mined rollout: {threads - mined}"
    assert_identities(session.trajectory)
    assert recorded is None or recorded.exists()
    return nested, list(spawns.values())


class TestTheDeadline:
    async def test_a_turn_past_its_deadline_is_a_timeout_and_leaves_no_app_server(
        self, driver: str, tmp_path: Path
    ) -> None:
        """The deadline asks for the vendor's own stop, and the app-server goes with the turn.

        The task has the agent shell out to a four-minute sleep. On docker the container-wide sweep
        reports that child; locally it is a host process the environment never spawned, which `pgrep`
        can reach. Each absence claim is paired with the same pattern matching while the turn ran, or an
        empty answer would prove nothing; under docker the app-server is watched, and looked for
        after the turn, inside the container. The docker reap's own count is read and not pinned.

        A local sleep that outlived the app-server is the kill order's known residual, not a regression:
        the case kills it and records an `xfail` that names it, after every other claim has held. The
        kill is in a ``finally``, so a claim that fails inside the session leaves no sleep behind.
        """
        before = await cli_live.host_pids(APP_SERVER)
        sleeping = await cli_live.host_pids(SLEEPER)
        try:
            async with live_session(TURN_TIMEOUT, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
                turn = asyncio.create_task(session.turn())
                if is_docker(driver):
                    seen = await cli_live.watch_container(session.env, turn, APP_SERVER)
                else:
                    seen = await cli_live.watch_pids(turn, APP_SERVER, SLEEPER)
                attempted = await turn
                in_container = await cli_live.container_args(session.env) if is_docker(driver) else []
                events = session.events()
                await _swept_clean(session, driver)
            if is_docker(driver):
                watched, left = seen[APP_SERVER], {args for args in in_container if APP_SERVER in args}
            else:
                watched, left = seen[APP_SERVER] - before, await cli_live.host_pids(APP_SERVER) - before
            orphaned = await cli_live.host_pids(SLEEPER) - sleeping
        finally:
            cli_live.kill_pids(await cli_live.host_pids(SLEEPER) - sleeping)

        assert attempted.line.outcome is Outcome.TIMEOUT, attempted.line.error
        assert events[-1] == "attempt_ended"
        assert_the_kill_ended_the_turn(session, "deadline_expired")
        assert _turn_statuses(session) == [INTERRUPTED], "the vendor's own interrupt must have ended the turn"
        assert_the_adapter_turn_was_stopped(session, orphans=None if is_docker(driver) else 0)
        assert watched, "nothing saw this turn's app-server, so its absence proves nothing"
        assert left == set(), f"an app-server outlived the turn: {left}"
        if driver == "local":
            assert seen[SLEEPER] - sleeping, "pgrep never saw the agent's sleep, so its absence proves nothing"
        assert driver == "local" or not orphaned, f"a docker turn left a sleep on the host: {orphaned}"
        if driver == "local" and orphaned:
            pytest.xfail(f"ADR 0007's local residual: the agent's sleep outlived the app-server, killed {orphaned}")


class TestResumeIntoANewProcess:
    async def test_a_second_process_resumes_the_thread_on_the_same_model_and_provider(
        self, driver: str, tmp_path: Path
    ) -> None:
        """Turn 2 is a NEW app-server, of the same adapter, that must resume the thread under turn 1's options.

        The app-server persists which provider a thread was created on and not the provider's
        definition, so a resume that re-sent nothing would be refused (arch#codex). The code word
        proves the conversation survived; the thread's own rollout proves what turn 2 ran on.
        """
        async with live_session(SMOKE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            first = await session.turn(prompt=f"Reply with {CODE_WORD} and nothing else. Do not use any tool.")
            thread = session.runner.session
            assert thread is not None, "the first turn must have named a thread to resume"
            second = await session.turn(
                prompt="What did you reply to my previous message? Answer with that text and nothing else."
            )
            entries = session.totals.turns
            notified = _notifications(session, turn=2)
            opened = [payload["params"] for payload in notified if payload.get("method") == THREAD_OPENED_NOTIFICATION]
            resumed = {
                payload["params"].get("thread_id")
                for payload in notified
                if payload.get("method") != THREAD_OPENED_NOTIFICATION
            }
            rollout = await _rollout(session, thread)
            await _swept_clean(session, driver)

        spawned = runner_lines(session, "process_spawned")
        assert first.line.outcome is Outcome.COMPLETED, first.line.error
        assert second.line.outcome is Outcome.COMPLETED, second.line.error
        assert [entry.turn for entry in entries] == [1, 2]
        assert [getattr(line, "turn", None) for line in spawned] == [1], "one adapter serves the replicate"
        assert resumed == {thread}, f"turn 2 ran on another thread: {resumed}"
        assert [(params["thread"]["id"], params["model"]) for params in opened] == [(thread, _model())]
        assert CODE_WORD in agent_output(second), agent_output(second)
        assert [context.get("model") for context in _payloads(rollout, "turn_context")] == [_model()] * 2
        assert [meta.get("model_provider") for meta in _payloads(rollout, "session_meta")] == [_provider()]
        assert_identities(session.trajectory)
