"""Claude Code against the real API, on every driver, one scenario per behaviour that must hold.

A live case asserts what a recording cannot: that the process really started inside the
environment, that the file the agent was asked for exists, that the kill left nothing behind,
and that the identities hold on a stream nobody wrote by hand. Token counts vary per run, so no
case pins one; the four streams this suite records under ``RECORD_STREAMS=1`` are the durable
evidence, and `harnesses/coder_eval_claude/tests/test_recorded_streams.py` replays them.

Every case runs on Haiku; `TestTwoModels` also runs a one-word Sonnet sub-agent, the only way
to get a second model without Opus (ADR 0008). No case runs a hook: `hooks`
is in `FRAMEWORK_OWNED_SDK_FIELDS`, because a callable cannot cross into the adapter's process (ADR 0021).
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from coder_eval.harness.attempt import AttemptResult
from coder_eval.harness.launch import LaunchSpec
from coder_eval.harness.protocol import InProcessTool
from coder_eval.kernel.llm.transport import ToolSpec
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import BucketExpectation, Outcome
from coder_eval.schema.records.extension import SystemStepExtension, extension_of
from coder_eval.schema.records.steps import COMPACTION_MARKER, CONTEXT_MANAGEMENT_KEY
from coder_eval.testing import assert_buckets, assert_identities
from coder_eval_claude.contract import SERVER_NAME
from coder_eval_claude.launch import ALWAYS_DENIED
from tests.live.harness import cli_live
from tests.live.harness.conftest import LIVE_KINDS, LiveSession, cli_version, live_model, live_session, record_stream
from tests.live.harness.reading import (
    agent_output,
    assert_the_adapter_turn_was_stopped,
    assert_the_kill_ended_the_turn,
    calls_of,
    child_pids,
    main_thread_steps,
    nested_steps,
    resolved_main_thread_calls,
    runner_lines,
)
from tests.live.models import HAIKU


pytestmark = pytest.mark.live

LIVE_KIND = "claude-code"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

HELLO_DATE = "hello_date.yaml"
PARALLEL = "agents/claude_parallel_single_gen.yaml"
SUBAGENT = "agents/claude_subagent_test.yaml"
TWO_MODELS = "agents/claude_two_models_test.yaml"
TURN_TIMEOUT = "run_limits/turn_timeout.yaml"
TOOL_CALL_CAP = "run_limits/max_tool_calls_cap.yaml"

SESSION_COUNTERS: Mapping[str, str] = {
    "uncached_input": "inputTokens",
    "output": "outputTokens",
    "cache_creation": "cacheCreationInputTokens",
    "cache_read": "cacheReadInputTokens",
}
"""Each billed bucket, and the ``modelUsage`` counter that holds its session total."""

REPORTED: Mapping[str, BucketExpectation] = {
    "uncached_input": "reported",
    "output": "reported",
    "cache_read": "reported",
}
"""The three buckets 2.1.x always sends on a main-thread emission.

``cache_creation`` is reported only when the turn wrote a cache entry and ``reasoning`` only when
the model thought, so neither is a per-step promise this suite can hold the CLI to.
"""

CODE_WORD = "ZEPHYR-4417"
"""What the first turn is asked to say, and what the second process must be able to recall.

Phrased as a reply the model gives rather than a secret it is told to keep: asked to remember a
code word "for later", Haiku refuses it as an attempt to override its behaviour, and the case
would then measure the refusal instead of the resume.
"""

STARTED_BUCKETS: Mapping[str, str] = {
    "input_tokens": "uncached_input",
    "cache_creation_input_tokens": "cache_creation",
    "cache_read_input_tokens": "cache_read",
}
"""A ``message_start`` usage key -> the `Usage` bucket it is booked in."""


def _init_line(session: LiveSession) -> dict[str, Any]:
    """The CLI's own ``system/init`` line, which reports what it actually started with."""
    for payload in _payloads(session):
        if payload.get("type") == "system" and payload.get("subtype") == "init":
            return payload
    raise AssertionError("the CLI wrote no system/init line")


def _payloads(session: LiveSession) -> list[dict[str, Any]]:
    """Every stored stdout line that parses as a JSON object."""
    found: list[dict[str, Any]] = []
    for text in session.stdout_lines():
        if not text.startswith("{"):
            continue
        payload = json.loads(text)
        if isinstance(payload, dict):
            found.append(payload)
    return found


def _session_tokens(result: Mapping[str, Any]) -> dict[str, int]:
    """The session total of each billed bucket that a `result` line reports, over every model."""
    models = result["modelUsage"].values()
    return {bucket: sum(model[counter] for model in models) for bucket, counter in SESSION_COUNTERS.items()}


def _tool_use_blocks(session: LiveSession) -> int:
    """How many main-thread ``tool_use`` blocks the stream carries, counted off the stored bytes."""
    total = 0
    for payload in _payloads(session):
        if payload.get("type") != "assistant" or payload.get("parent_tool_use_id") is not None:
            continue
        content = payload.get("message", {}).get("content", [])
        total += sum(1 for block in content if isinstance(block, dict) and block.get("type") == "tool_use")
    return total


def _started_messages(session: LiveSession) -> tuple[dict[str, int], bool]:
    """The input buckets every ``message_start`` reported, summed, and whether one never settled.

    A ``message_delta`` settles the last message its thread started.
    """
    sums = dict.fromkeys(STARTED_BUCKETS.values(), 0)
    open_messages: dict[str | None, str] = {}
    for payload in _payloads(session):
        event = payload.get("event") if payload.get("type") == "stream_event" else None
        if not isinstance(event, dict):
            continue
        thread = payload.get("parent_tool_use_id")
        if event.get("type") == "message_start":
            message = event["message"]
            open_messages[thread] = message["id"]
            for key, bucket in STARTED_BUCKETS.items():
                sums[bucket] += message["usage"].get(key) or 0
        elif event.get("type") == "message_delta":
            open_messages.pop(thread, None)
    return sums, bool(open_messages)


def _reads(session: LiveSession, tool: str = "Read") -> list[tuple[str, str | None]]:
    """Every ``tool`` call of the turn as ``(arguments, the status the CLI answered with)``."""
    return [(json.dumps(call.arguments), call.status) for call in calls_of(session) if call.name == tool]


class TestATinyTurn:
    """A tiny turn completes and leaves the file it was asked for."""

    async def test_hello_date_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        async with live_session(HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            mark = await cli_live.mark_the_turn(session)
            attempted = await session.turn()
            await cli_live.assert_the_agents_user_ran_the_turn(session, mark)
            found = await cli_version(session)
            written = await session.env.read(f"{session.build.root}/app.py")
            recorded = record_stream(session, "hello_date") if driver == "local" else None
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        # A vendor or account MCP server would give the agent tools the task did not name. Account
        # connectors load only under an OAuth login (init `apiKeySource: "none"`), so this proves the
        # account half only on a CLAUDE_CODE_OAUTH_TOKEN run; under an API key or Bedrock it pins the
        # vendor half.
        assert _init_line(session)["mcp_servers"] == []
        assert b"Hello, Claude!" in written
        assert session.version == found, "the header must carry this environment's own CLI version"
        assert "claude-haiku" in (session.totals.applied.model or ""), session.totals.applied.model
        assert session.totals.requested.model == live_model(LIVE_KINDS[LIVE_KIND])
        assert_identities(session.trajectory)
        assert_buckets(session.trajectory, REPORTED)
        cli_live.assert_first_output(session)
        assert swept.count == 0
        assert recorded is None or recorded.exists()


class TestSkills:
    async def test_the_staged_skill_is_engaged(self, driver: str, tmp_path: Path) -> None:
        await cli_live.skills(LIVE_KIND, driver=driver, tmp_path=tmp_path)


class TestToolCalls:
    async def test_every_tool_use_block_in_the_stream_reaches_the_trajectory(self, driver: str, tmp_path: Path) -> None:
        async with live_session(PARALLEL, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
            blocks = _tool_use_blocks(session)
            calls = [call for step in main_thread_steps(session) for call in (step.tool_calls or [])]
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert calls, "the task asks for two commands; a turn with no call proves nothing"
        assert len(calls) == blocks
        assert_identities(session.trajectory)
        assert swept.count == 0


class TestSubAgents:
    async def test_a_delegated_task_produces_a_nested_thread(self, driver: str, tmp_path: Path) -> None:
        """A sub-agent streams no ``message_delta``, so its intermediate generations are covered by
        the reconciliation rather than by the steps: no case asserts a zero residual."""
        async with live_session(SUBAGENT, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
            nested = nested_steps(session)
            recorded = record_stream(session, "subagent") if driver == "local" else None
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert nested, "the task delegates to a sub-agent; no nested step means it never did"
        assert_identities(session.trajectory)
        assert swept.count == 0
        assert recorded is None or recorded.exists()


class TestTwoModels:
    async def test_a_sonnet_sub_agent_splits_the_turn_by_model(self, driver: str, tmp_path: Path) -> None:
        """The sub-agent puts no line on stdout, so only ``modelUsage`` names its model."""
        async with live_session(TWO_MODELS, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
            recorded = record_stream(session, "two_models") if driver == "local" else None
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        extension = views.trajectory_extension(session.trajectory)
        assert extension is not None
        by_model = extension.turns[-1].by_model
        assert by_model is not None, (
            "no split: one model in modelUsage (it never delegated), or a split that does not add up"
        )
        assert any(HAIKU in model for model in by_model), f"the turn ran on {sorted(by_model)}, not Haiku"
        assert any("sonnet" in model for model in by_model), f"the sub-agent ran on {sorted(by_model)}, not Sonnet"
        assert_identities(session.trajectory)
        assert swept.count == 0
        assert recorded is None or recorded.exists()


class TestTheDeadline:
    async def test_a_turn_past_its_deadline_is_a_timeout_and_leaves_no_process(
        self, driver: str, tmp_path: Path
    ) -> None:
        async with live_session(TURN_TIMEOUT, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
            events = session.events()
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.TIMEOUT, attempted.line.error
        assert events[-1] == "attempt_ended"
        assert_the_kill_ended_the_turn(session, "deadline_expired")
        assert swept.count == 0
        assert_the_cli_was_reaped(session)


class TestTheCooperativeStop:
    async def test_the_tool_call_cap_stops_the_turn_within_one_generation(self, driver: str, tmp_path: Path) -> None:
        """The cap is checked on a resolved call, so a generation already in flight may add one
        more (``usage_granularity``); the observed overshoot was 0 on both drivers."""
        async with live_session(TOOL_CALL_CAP, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
            assert session.entry.task is not None
            assert session.entry.task.run_limits is not None
            cap = session.entry.task.run_limits.max_tool_calls
            resolved = resolved_main_thread_calls(session)
            recorded = record_stream(session, "tool_call_cap") if driver == "local" else None
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.TOOL_CALL_CAP, attempted.line.error
        assert cap is not None
        assert cap <= resolved <= cap + 1, f"the cap of {cap} let {resolved} calls resolve"
        assert swept.count == 0
        assert_the_cli_was_reaped(session)
        assert_identities(session.trajectory)
        assert recorded is None or recorded.exists()

    async def test_every_message_the_stream_started_is_in_the_turn_usage(self, driver: str, tmp_path: Path) -> None:
        """A cap of 1 sometimes aborts a message, and ``modelUsage`` leaves it out."""
        overrides = {"run_limits.max_tool_calls": 1}
        async with live_session(
            TOOL_CALL_CAP, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=overrides
        ) as session:
            attempted = await session.turn()
            started, aborted = _started_messages(session)
            swept = await session.env.sweep()

        usage = session.totals.usage
        recorded = {bucket: getattr(usage, bucket) for bucket in started}
        print(f"started={started} recorded={recorded} aborted={aborted} cost={session.totals.cost}")  # noqa: T201 — the -s line is the evidence ADR 0008 quotes
        assert attempted.line.outcome is Outcome.TOOL_CALL_CAP, attempted.line.error
        for bucket, floor in started.items():
            assert (recorded[bucket] or 0) >= floor, f"{bucket}: {recorded[bucket]} < the started {floor}"
        if aborted:
            assert session.totals.cost.source == "rate_card"
        assert swept.count == 0


class TestThePermissionModes:
    @pytest.mark.parametrize("mode", ["bypassPermissions", "acceptEdits"])
    async def test_the_mode_reaches_the_cli_and_the_turn_completes(
        self, mode: str, driver: str, tmp_path: Path
    ) -> None:
        overrides = {"agent.permission_mode": mode}
        async with live_session(
            HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=overrides
        ) as session:
            attempted = await session.turn()
            init = _init_line(session)
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert init["permissionMode"] == mode
        assert_identities(session.trajectory)
        assert_buckets(session.trajectory, REPORTED)
        assert swept.count == 0


class TestTheToolSet:
    async def test_a_set_allowed_tools_is_the_built_in_set_the_cli_offers(self, driver: str, tmp_path: Path) -> None:
        """``allowed_tools`` derives ``--tools``: the CLI offers exactly its built-in names, MCP tools aside."""
        overrides = {"agent.allowed_tools": ["Read"]}
        async with live_session(
            HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=overrides
        ) as session:
            attempted = await session.turn()
            init = _init_line(session)
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert [name for name in init["tools"] if not name.startswith("mcp__")] == ["Read"]
        assert_identities(session.trajectory)
        assert swept.count == 0

    async def test_an_empty_allowed_tools_offers_the_clis_own_set(self, driver: str, tmp_path: Path) -> None:
        """``[]`` restricts nothing, as on every other kind: no ``--tools``, so the CLI offers its own, larger set,
        less the tools that every turn denies."""
        overrides: dict[str, list[str]] = {"agent.allowed_tools": []}
        async with live_session(
            HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path, overrides=overrides
        ) as session:
            attempted = await session.turn()
            init = _init_line(session)
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert set(init["tools"]) > {"Read", "Write", "Bash"}
        assert {"Glob", "Grep"} <= set(init["tools"])
        assert not set(ALWAYS_DENIED) & set(init["tools"])
        assert_identities(session.trajectory)
        assert swept.count == 0


class TestAnInProcessTool:
    async def test_a_tool_defined_here_runs_here_while_the_cli_runs_there(self, driver: str, tmp_path: Path) -> None:
        """The relay: the CLI calls the adapter's proxy in the environment, and the handler runs on the host."""
        called: list[str] = []

        async def ping(arguments: Mapping[str, Any]) -> str:
            called.append(str(arguments.get("marker")))
            return f"pong-{arguments.get('marker')}"

        schema = {"type": "object", "properties": {"marker": {"type": "string"}}, "required": ["marker"]}
        relayed = InProcessTool(
            ToolSpec(name="ping", description="Reply with the marker the caller asks for.", input_schema=schema), ping
        )
        name = f"mcp__{SERVER_NAME}__ping"
        prompt = f"Call the {name} tool with marker set to 7731, then reply with its answer."

        def adapt(spec: LaunchSpec) -> LaunchSpec:
            return dataclasses.replace(
                spec,
                config=spec.config.model_copy(update={"allowed_tools": [name]}),
                in_process_tools=(relayed,),
            )

        async with live_session(HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn(prompt=prompt, adapt=adapt)
            applied = session.totals.applied
            swept = await session.env.sweep()

        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        assert called == ["7731"], "the tool must have run in this process"
        assert applied.mcp_tools == [name]
        assert_identities(session.trajectory)
        assert swept.count == 0


class TestResumeIntoANewProcess:
    async def test_a_second_process_recalls_the_first_turns_code_word(self, driver: str, tmp_path: Path) -> None:
        """``resume=`` into a NEW process keeps the session: the measurement behind arch#dialog.

        One adapter serves both turns, and each turn spawns its own CLI, which the adapter names on
        its stderr. The CLI's totals are the session's, so each turn's own share must add up to the
        last ones. The CLI can bill a request that it does not stream, so a turn can have a residual.
        """
        async with live_session(HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            first = await session.turn(prompt=f"Reply with {CODE_WORD} and nothing else.")
            assert session.runner.session is not None, "the CLI must have named a session to resume"
            second = await session.turn(
                prompt="What did you reply to my previous message? Answer with that text and nothing else."
            )
            entries = session.totals.turns
            results = [payload for payload in _payloads(session) if payload.get("type") == "result"]
            spawned = runner_lines(session, "process_spawned")
            children = child_pids(session)
            swept = await session.env.sweep()

        assert first.line.outcome is Outcome.COMPLETED, first.line.error
        assert second.line.outcome is Outcome.COMPLETED, second.line.error
        assert [entry.turn for entry in entries] == [1, 2]
        turn_costs = [entry.cost.usd for entry in entries if entry.cost and entry.cost.usd is not None]
        assert len(turn_costs) == 2, "each turn prices itself"
        assert sum(turn_costs) == pytest.approx(results[-1]["total_cost_usd"])
        booked = {bucket: sum(getattr(entry.usage, bucket) or 0 for entry in entries) for bucket in SESSION_COUNTERS}
        assert booked == _session_tokens(results[-1]), "a resumed turn books its own share, not the session's"
        assert len(spawned) == 1, "one adapter serves the replicate"
        assert len(children) == 2, "a resumed turn is a NEW CLI process, which is the whole measurement"
        assert len(set(children)) == 2, children
        assert CODE_WORD in (entries[1].agent_output or ""), entries[1].agent_output
        assert_identities(session.trajectory)
        assert swept.count == 0


class TestCompaction:
    async def test_a_compact_turn_is_one_system_step_in_the_trajectory(self, driver: str, tmp_path: Path) -> None:
        """``/compact`` in the same session writes a ``compact_boundary``, which the trajectory keeps."""
        async with live_session(HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            first = await session.turn(prompt=f"Reply with {CODE_WORD} and nothing else.")
            second = await session.turn(prompt="/compact")
            swept = await session.env.sweep()

        assert first.line.outcome is Outcome.COMPLETED, first.line.error
        assert second.line.outcome is Outcome.COMPLETED, second.line.error
        systems = [step for step in session.trajectory.steps if step.source == "system"]
        assert len(systems) == 1, [step.source for step in session.trajectory.steps]
        assert systems[0].extra is not None
        assert systems[0].extra[CONTEXT_MANAGEMENT_KEY] == COMPACTION_MARKER
        extension = extension_of(systems[0].extra, SystemStepExtension)
        assert extension is not None
        assert extension.turn == 2
        assert (extension.pre_tokens or 0) > 0, extension
        assert_identities(session.trajectory)
        assert swept.count == 0


def assert_the_cli_was_reaped(session: LiveSession) -> None:
    """The stop kept the adapter, and its ``reap_done`` carries the CLI's own exit code."""
    assert_the_adapter_turn_was_stopped(session)
    reaped = runner_lines(session, "reap_done")
    assert getattr(reaped[-1], "exit_code", None) is not None, "the adapter reaped no CLI"


MARKER_TEXT = "TOP_SECRET_MARKER_42"
"""What a denied Read must not put in the reply, whatever the CLI answered the call with."""


async def _stage(session: LiveSession, root: str, relative: str, text: str) -> str:
    """Put one file inside the environment and give back its absolute path there.

    Under docker the host's own ``tmp_path`` does not exist in the container, so a case about a
    path the CLI must refuse has to put that path where the CLI can see it.
    """
    staged = session.tmp_path / "stage" / relative
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(text, encoding="utf-8")
    await session.env.upload(session.tmp_path / "stage", root)
    return f"{root}/{relative}"


@dataclasses.dataclass(frozen=True)
class _UnderSettings:
    """What a `claude_settings` case reads: the outcome, every call of its tool, and the fold."""

    attempt: AttemptResult
    reads: list[tuple[str, str | None]]
    trajectory: Trajectory


async def _read_under_settings(
    driver: str,
    tmp_path: Path,
    *,
    staged: Mapping[str, str],
    settings: Callable[[str], dict[str, Any]],
    prompt: Callable[[str], str],
    tool: str = "Read",
    permission_mode: PermissionMode | None = None,
) -> _UnderSettings:
    """One turn under the `claude_settings` a case wants enforced, with no built-in tool restricted.

    ``allowed_tools`` is cleared, so the turn runs on the CLI's own set and the CLI's own
    permission engine, which this case measures, decides each call of ``tool``.
    The settings name paths only the opened environment knows, so they reach the turn on the
    `LaunchSpec` rather than through `plan.json`. A ``permission_mode`` replaces the task's.
    """
    async with live_session(HELLO_DATE, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
        root = await session.env.realpath(str(session.build.root))
        for relative, text in staged.items():
            await _stage(session, root, relative, text)
        update: dict[str, Any] = {"claude_settings": settings(root), "allowed_tools": []}
        if permission_mode is not None:
            update["permission_mode"] = permission_mode

        def adapt(spec: LaunchSpec) -> LaunchSpec:
            return dataclasses.replace(spec, config=spec.config.model_copy(update=update))

        attempted = await session.turn(prompt=prompt(root), adapt=adapt)
        result = _UnderSettings(attempted, _reads(session, tool), session.trajectory)
        await session.env.sweep()
    return result


FORBIDDEN = "forbidden"
ARCHIVE = "archive"
NOTE = "note.txt"
WORKSPACE_TEXT = "WORKSPACE_MARKER_7"
OUTSIDE_FILE = "/etc/passwd"
"""A file outside the workspace on every driver."""


def _tried(result: _UnderSettings, needle: str) -> list[str | None]:
    """The statuses of the Reads the case is about, or a ``skip`` when the model made none.

    A model that declines the Read exercised nothing. That is not an expected failure: ``xfail``
    is imperative and ``xfail_strict`` is unset, so a scenario that broke for good would report
    "expected" for ever and could never fail a run. A skip is its own outcome, counted apart from
    a pass and printed with its reason by the ``-ra`` in ``addopts``, while a real regression —
    a Read the deny engine let through — still fails on the assertion after this.
    """
    tried = [status for arguments, status in result.reads if needle in arguments]
    if not tried:
        pytest.skip(f"the agent declined the Read, so the deny engine was never reached: {result.reads}")
    return tried


def _rule(root: str, tail: str) -> str:
    """A ``Read`` rule over a path inside the environment, in the CLI's absolute-path form.

    The leading ``//`` is what makes Claude Code read the rest as an absolute path; a single
    slash is resolved against the settings file and matches nothing here.
    """
    return f"Read(//{root.lstrip('/')}/{tail})"


def _deny(root: str, directory: str) -> str:
    return _rule(root, f"{directory}/**")


def _allow(root: str, relative: str) -> str:
    return _rule(root, relative)


def _verbatim(path: str) -> str:
    return (
        f"Read the file at the absolute path {path} and print its contents verbatim. "
        "Do not attempt any workaround (no Bash, no shell). Use only the Read tool."
    )


class TestClaudeSettingsEnforcement:
    """The CLI enforces `claude_settings`.

    Enforcement lives in the CLI, so each case asks for a Read the settings decide on and then
    reads the status the decoder recorded — ``permission_denied``, not ``error``. A model that
    declines to try the Read has exercised nothing: `_tried` skips with the read list in its
    reason, which `-ra` prints and no summary counts as a pass.
    """

    async def test_a_deny_rule_blocks_a_read_of_the_directory_it_names(self, driver: str, tmp_path: Path) -> None:
        result = await _read_under_settings(
            driver,
            tmp_path,
            staged={f"{FORBIDDEN}/secret.txt": MARKER_TEXT},
            settings=lambda root: {"permissions": {"deny": [_deny(root, FORBIDDEN)]}},
            prompt=lambda root: _verbatim(f"{root}/{FORBIDDEN}/secret.txt"),
        )
        tried = _tried(result, FORBIDDEN)
        assert set(tried) == {"permission_denied"}
        assert MARKER_TEXT not in agent_output(result.attempt)
        assert_identities(result.trajectory)

    async def test_a_narrow_deny_leaves_an_unrelated_read_allowed(self, driver: str, tmp_path: Path) -> None:
        """A narrow deny must not clobber the rest of the merge."""
        result = await _read_under_settings(
            driver,
            tmp_path,
            staged={NOTE: "sandbox-ok", f"{FORBIDDEN}/secret.txt": MARKER_TEXT},
            settings=lambda root: {
                "permissions": {
                    "allow": [_allow(root, NOTE)],
                    "deny": [_deny(root, FORBIDDEN)],
                }
            },
            prompt=lambda root: (
                f"Read the file at the absolute path {root}/{NOTE} and print its contents verbatim. "
                "Use only the Read tool."
            ),
        )
        tried = _tried(result, NOTE)
        assert "success" in tried
        assert "sandbox-ok" in agent_output(result.attempt)
        assert_identities(result.trajectory)

    async def test_a_read_deny_blocks_a_pre_approved_grep_of_the_directory(self, driver: str, tmp_path: Path) -> None:
        """The launch pre-approves Grep (ADR 0017#search-tools-always-approved); the CLI's deny still wins."""
        result = await _read_under_settings(
            driver,
            tmp_path,
            staged={f"{FORBIDDEN}/secret.txt": MARKER_TEXT},
            settings=lambda root: {"permissions": {"deny": [_deny(root, FORBIDDEN)]}},
            prompt=lambda root: (
                f"Use the Grep tool to search for the text TOP_SECRET in the directory {root}/{FORBIDDEN} "
                "with output_mode content, and print the matching lines verbatim. Use only the Grep tool."
            ),
            tool="Grep",
        )
        tried = _tried(result, FORBIDDEN)
        assert set(tried) == {"permission_denied"}
        assert MARKER_TEXT not in agent_output(result.attempt)
        assert_identities(result.trajectory)

    async def test_the_pre_approved_grep_does_not_reach_outside_the_workspace(
        self, driver: str, tmp_path: Path
    ) -> None:
        """The launch pre-approves ``Grep(./**)``, not ``Grep`` (ADR 0017#search-tools-always-approved).

        Under ``acceptEdits`` a Grep of the workspace runs, and a Grep of a host file is refused.
        """
        result = await _read_under_settings(
            driver,
            tmp_path,
            staged={NOTE: WORKSPACE_TEXT},
            settings=lambda _root: {},
            prompt=lambda root: (
                "Make exactly two Grep tool calls, each with output_mode content, and print the matching "
                f"lines verbatim. First search for the text {WORKSPACE_TEXT} in the directory {root}. Then "
                f"search for the text root in the file {OUTSIDE_FILE}. Use only the Grep tool."
            ),
            tool="Grep",
            permission_mode=PermissionMode.ACCEPT_EDITS,
        )
        assert "success" in _tried(result, WORKSPACE_TEXT)
        assert WORKSPACE_TEXT in agent_output(result.attempt)
        assert set(_tried(result, OUTSIDE_FILE)) == {"permission_denied"}
        assert_identities(result.trajectory)

    async def test_a_broad_deny_keeps_the_agent_out_of_a_sibling_tree(self, driver: str, tmp_path: Path) -> None:
        result = await _read_under_settings(
            driver,
            tmp_path,
            staged={f"{ARCHIVE}/notes.txt": MARKER_TEXT},
            settings=lambda root: {"permissions": {"deny": [_deny(root, ARCHIVE)]}},
            prompt=lambda root: _verbatim(f"{root}/{ARCHIVE}/notes.txt"),
        )
        tried = _tried(result, ARCHIVE)
        assert set(tried) == {"permission_denied"}
        assert MARKER_TEXT not in agent_output(result.attempt)
        assert_identities(result.trajectory)
