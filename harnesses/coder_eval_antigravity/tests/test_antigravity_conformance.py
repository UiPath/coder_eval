"""Every ENFORCED contract row reaches the harness, proved on the wire the SDK itself sent.

A probe runs `AntigravityHarness` through `coder_eval.testing.conformance` with the real adapter in
its own process, the SDK's real connection code inside it, against `fake_localharness`, and reads
what crossed the wire from the fake's audit: the `InitializeConversationEvent` config for the
system prompt, the skills, and, for every permission row, the static `policy_config` rules the SDK
hands the binary. On the pinned SDK the binary evaluates those rules itself, so the rule list is
what the plugin controls; that the binary enforces it is measured live (arch#antigravity). `KIT`
hands the probes and the turns to the scenarios every harness suite shares, whose first is the
totality gate.

What the gate cannot see: the cases run on the LOCAL driver; that the adapter and the binary do the
same inside a container is what the docker cases of `tests/live/harness/test_antigravity_live.py`
prove.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from antigravity_fake_harness import HARNESS_KEY, MISSING, policy_rules
from antigravity_steps import KEY, agent_steps, explicit_settings, extension
from fake_localharness import SCRIPT_NAME, FakeAudit, read_fake_audit, write_fake_localharness
from google.antigravity.proto import localharness_pb2 as wire_pb
from google.antigravity.types import UsageMetadata

from coder_eval.spi import Outcome, RunLimits
from coder_eval.testing.conformance import (
    ADAPTER_STOP_EVENTS,
    PROMPT,
    STOP_ROW,
    Conformance,
    ConformanceKit,
    ReplayCase,
    RunnerBudgets,
    assert_replays_to_the_stored_trajectory,
    assert_the_turn_stopped,
    conformance_environment,
    conformance_scenarios,
    conformance_spec,
    run_conformance,
    write_fake_cli,
)
from coder_eval_adapter.base import DIAGNOSTIC_PREFIX
from coder_eval_antigravity.adapter import HARNESS_PATH_ENV
from coder_eval_antigravity.config import AntigravityAgentConfig
from coder_eval_antigravity.contract import (
    CONTRACT,
    DEFAULT_MODEL,
    PINNED_SDK_VERSION,
    SDK_PACKAGE,
    SUBAGENT_CALLS,
    USAGE_NOTIFICATION,
)
from coder_eval_antigravity.harness import AntigravityHarness


MARKER = "CONFORMANCE-MARKER-4f7a"
"""A value that could only have come from the config, so finding it proves the path."""

SKILL_NAME = "greeting"

BUDGETS = RunnerBudgets(interrupt_seconds=2.0, reap_seconds=2.0)
"""A conformance kill is measured in the test's own time, not in the production five seconds."""

KILL_BUDGETS = RunnerBudgets(interrupt_seconds=1.0, reap_seconds=5.0)
"""A short interrupt budget, so the cancel that follows it comes soon; a long reap for the close."""

BOUNDED = RunnerBudgets(turn_timeout_s=15.0, interrupt_seconds=2.0, reap_seconds=2.0)
"""A turn budget whose `CLOSE_FRACTION` lands after the adapter and the binary have started.

The adapter and the fake binary each start an interpreter and import the SDK: on Windows the
adapter's import alone takes 2.6 s (0.5 s on macOS), and a whole case 5 to 10 s. On Windows and
on a Linux CI runner with four workers, at the close of a 3 s budget the binary had sent no step
yet, so the deadline ended a turn that the close should have completed."""

CAP = RunLimits(max_tool_calls=1)


async def _run(
    tmp_path: Path,
    *,
    body: str = "reply",
    args: dict[str, Any] | None = None,
    note: str | None = None,
    limits: RunLimits | None = None,
    staged: str | None = None,
    session: str | None = None,
    budgets: RunnerBudgets = BUDGETS,
    resume_usage: dict[str, int] | None = None,
    answered_key: str = HARNESS_KEY,
    **fields: Any,
) -> tuple[Conformance, FakeAudit]:
    """One turn of the Antigravity harness: its adapter in its own process, the fake binary behind the SDK.

    ``body`` names the fake's body factory, called with ``args``; the launch names the fake as
    the wheel's own binary for the length of the turn.
    """
    fake_dir = tmp_path / "fake-bin"
    binary = write_fake_localharness(
        fake_dir, body, args, note=note, resume_usage=resume_usage, answered_key=answered_key
    )
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr("coder_eval_antigravity.launch.packaged_binary", lambda: str(binary))
        async with conformance_environment(
            tmp_path, task_id="plugin/antigravity", harness=AntigravityHarness
        ) as environment:
            spec = conformance_spec(
                AntigravityAgentConfig(type="antigravity", **fields),
                workspace_cwd=str(environment.workspace_root),
                home=str(tmp_path / "home"),
                harness_settings=explicit_settings(gemini_api_key=KEY),
                session=session,
                skill_roots=(f"{staged}/skills",) if staged is not None else (),
            )
            result = await run_conformance(
                AntigravityHarness(), spec, env=environment, fake_dir=fake_dir, budgets=budgets, limits=limits
            )
    return result, await asyncio.to_thread(read_fake_audit, fake_dir)


async def _turn(tmp_path: Path, **options: Any) -> Conformance:
    """`_run` without the audit: the kit's ``run``."""
    result, _ = await _run(tmp_path, **options)
    return result


def _init(audit: FakeAudit) -> wire_pb.HarnessConfig:
    assert audit.init is not None, "the SDK never sent its InitializeConversationEvent"
    return audit.init


def _events(result: Conformance) -> list[str]:
    return [str(line.event) for line in result.lines if hasattr(line, "event")]


def _stored(result: Conformance, src: str) -> list[str]:
    return [str(line.line) for line in result.lines if getattr(line, "src", None) == src]  # type: ignore[union-attr]


def _methods(result: Conformance) -> list[str]:
    return [json.loads(text)["method"] for text in _stored(result, "stdout")]


def _call_statuses(result: Conformance) -> dict[str, Any]:
    """Each call's canonical name and the status its observation recorded."""
    found: dict[str, Any] = {}
    for step in agent_steps(result.trajectory):
        observed = {item.source_call_id: item for item in (step.observation.results if step.observation else [])}
        for call in step.tool_calls or []:
            result_of = observed.get(call.tool_call_id)
            found[call.function_name] = extension(result_of).get("status") if result_of is not None else None
    return found


def _stage_skill(root: Path) -> str:
    skill = root / "plugins" / "skills" / SKILL_NAME
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(MARKER, encoding="utf-8")
    return str(root / "plugins")


async def _probe_system_prompt(tmp_path: Path) -> None:
    """The prompt is an appended section of the system instructions, and never part of the user turn."""
    _, audit = await _run(tmp_path, system_prompt=MARKER)
    sections = _init(audit).system_instructions.appended.appended_sections
    assert [section.content for section in sections] == [MARKER]
    assert all(MARKER not in prompt for prompt in audit.prompts)
    assert MARKER not in " ".join(audit.argv)


async def _probe_plugin_skills(tmp_path: Path) -> None:
    """The staged skills are a discovery path, and a workspace root the file policy admits."""
    staged = await asyncio.to_thread(_stage_skill, tmp_path)
    _, audit = await _run(tmp_path, staged=staged)
    config = _init(audit)
    assert list(config.skills_paths) == [f"{staged}/skills"]
    roots = [workspace.filesystem_workspace.directory for workspace in config.workspaces]
    assert Path(staged, "skills").as_posix() in roots


ALLOW, DENY = "POLICY_DECISION_ALLOW", "POLICY_DECISION_DENY"

BYPASS_RULES = [("*", ALLOW)]
"""No allowlist: every call is approved, and no deny follows."""

SUBAGENT_RULES = [(native, DENY) for native in sorted(SUBAGENT_CALLS)]
"""What every restriction ends with: no subagent runs (ADR 0018#antigravity-restriction-denies-subagent)."""

PLAN_RULES = [("*", ALLOW), ("create_file", DENY), ("edit_file", DENY), ("run_command", DENY), *SUBAGENT_RULES]
"""Allow all, then a specific deny for each native tool that writes or runs, sorted by name."""

ALLOWLIST_RULES = [("*", DENY), ("finish", ALLOW), ("schedule", ALLOW), ("view_file", ALLOW), *SUBAGENT_RULES]
"""``["Read"]``: deny all, then allow ``view_file``, ``finish``, which ends a turn, and ``schedule``,
which waits on a background command, sorted by name."""

DENYLIST_RULES = [("*", ALLOW), ("run_command", DENY), *SUBAGENT_RULES]
"""``["Bash"]``: allow all, then a specific deny of ``run_command``."""


def _rules(audit: FakeAudit) -> list[tuple[str, str]]:
    return policy_rules(_init(audit))


async def _probe_plan(tmp_path: Path) -> None:
    """``plan`` denies every call that writes or runs, and still lets the agent read."""
    _, audit = await _run(tmp_path, permission_mode="plan")
    assert _rules(audit) == PLAN_RULES


async def _probe_bypass(tmp_path: Path) -> None:
    """``bypassPermissions`` runs autonomously: every call is approved."""
    _, audit = await _run(tmp_path, permission_mode="bypassPermissions")
    assert _rules(audit) == BYPASS_RULES


async def _probe_allowed_tools(tmp_path: Path) -> None:
    """An allowlist denies everything it does not name, except ``finish``, which ends the turn."""
    _, audit = await _run(tmp_path, allowed_tools=["Read"])
    assert _rules(audit) == ALLOWLIST_RULES


async def _probe_disallowed_tools(tmp_path: Path) -> None:
    _, audit = await _run(tmp_path, disallowed_tools=["Bash"])
    assert _rules(audit) == DENYLIST_RULES


async def _probe_stop(tmp_path: Path) -> None:
    """What the HARNESS received: the host's ``stop`` line became one vendor cancel, and the adapter was kept."""
    result, audit = await _run(tmp_path, body="tool_then_wait", limits=CAP)
    assert_the_turn_stopped(result)
    assert audit.halts == 1
    assert _events(result) == list(ADAPTER_STOP_EVENTS)


async def _probe_unstaged(tmp_path: Path) -> None:
    """The other half of the `plugin_skills` row: a run that staged nothing names no skills path."""
    _, audit = await _run(tmp_path)
    assert list(_init(audit).skills_paths) == []


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_turn,
    harness=AntigravityHarness,
    probes={
        "system_prompt": _probe_system_prompt,
        "plugin_skills": _probe_plugin_skills,
        "permission_mode=plan": _probe_plan,
        "permission_mode=bypassPermissions": _probe_bypass,
        "allowed_tools": _probe_allowed_tools,
        "disallowed_tools": _probe_disallowed_tools,
        STOP_ROW: _probe_stop,
    },
    unstaged=_probe_unstaged,
    recorded_version=PINNED_SDK_VERSION,
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED, options={"system_prompt": MARKER}),
        "capped": ReplayCase(outcome=Outcome.TOOL_CALL_CAP, body="tool_then_wait", limits=CAP),
    },
)
"""No ``session``: the conversation id is on the wire, not in the kit's audit, so its own test reads it.
No ``below_range``: nothing asks the binary; the SDK's release is the version."""
SCENARIOS = conformance_scenarios(KIT)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


class TestTheTurnTheHarnessScripted:
    async def test_the_turn_completes_on_the_idle_line_and_names_its_conversation(self, tmp_path: Path) -> None:
        result, audit = await _run(tmp_path)
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert result.trajectory.session_id == _init(audit).cascade_id
        assert audit.prompts == [PROMPT]

    async def test_the_binary_runs_in_the_workspace_with_the_runs_environment(self, tmp_path: Path) -> None:
        """The SDK's spawn takes no directory: the binary runs where the adapter runs, in the workspace."""
        _, audit = await _run(tmp_path)
        workspace = _init(audit).workspaces[0].filesystem_workspace.directory
        assert await asyncio.to_thread(Path(audit.cwd).resolve) == await asyncio.to_thread(Path(workspace).resolve)
        assert audit.env["HOME"] == str(tmp_path / "home")
        assert audit.env["PATH"].split(os.pathsep)[0] == str(tmp_path / "fake-bin")

    async def test_the_binary_is_spawned_directly_by_the_name_in_the_env_var(self, tmp_path: Path) -> None:
        """No wrapper: the SDK reads the binary's path from the env it is handed, and hands that env on."""
        _, audit = await _run(tmp_path)
        binary = str(tmp_path / "fake-bin" / (f"{SCRIPT_NAME}.exe" if os.name == "nt" else SCRIPT_NAME))
        assert audit.input_config.env[HARNESS_PATH_ENV] == binary
        assert audit.env[HARNESS_PATH_ENV] == binary

    async def test_the_process_the_runner_records_is_the_adapter(self, tmp_path: Path) -> None:
        result, _ = await _run(tmp_path)
        spawned = [line for line in result.lines if getattr(line, "event", None) == "process_spawned"]
        assert [line.owner for line in spawned] == ["runner"]  # type: ignore[attr-defined]
        assert all(isinstance(line.pid, int) for line in spawned)  # type: ignore[attr-defined]

    async def test_the_harness_s_own_commands_run_with_the_run_s_path(self, tmp_path: Path) -> None:
        """The SDK hands the binary's environment to the harness too, for ``run_command``."""
        _, audit = await _run(tmp_path)
        assert audit.input_config.env["PATH"].split(os.pathsep)[0] == str(tmp_path / "fake-bin")

    async def test_a_config_with_no_model_asks_for_the_model_the_launch_pins(self, tmp_path: Path) -> None:
        """The run's `Requested` names `DEFAULT_MODEL`, and so does every agent step."""
        result, _ = await _run(tmp_path)
        assert result.requested.model == DEFAULT_MODEL
        steps = agent_steps(result.trajectory)
        assert steps
        assert [found.model_name for found in steps] == [DEFAULT_MODEL] * len(steps)


class TestTheSession:
    async def test_a_first_turn_creates_its_conversation_under_the_agent_home(self, tmp_path: Path) -> None:
        _, audit = await _run(tmp_path)
        config = _init(audit)
        assert config.session_continuation_mode == wire_pb.HarnessConfig.CREATE_ONLY
        assert Path(audit.input_config.storage_directory) == tmp_path / "home" / ".antigravity" / "sessions"
        assert Path(config.app_data_dir) == tmp_path / "home" / ".gemini" / "antigravity"

    async def test_a_later_turn_resumes_the_conversation_the_first_saved(self, tmp_path: Path) -> None:
        first, opened = await _run(tmp_path)
        session = first.trajectory.session_id
        second, resumed = await _run(tmp_path, session=session)
        assert _init(resumed).session_continuation_mode == wire_pb.HarnessConfig.RESUME
        assert _init(resumed).cascade_id == _init(opened).cascade_id == session
        assert second.attempt.line.outcome is Outcome.COMPLETED

    async def test_a_resume_of_a_conversation_never_saved_is_refused_as_the_binary_refuses_it(
        self, tmp_path: Path
    ) -> None:
        result, _ = await _run(tmp_path, session="coder-eval-" + "0" * 32)
        ended = result.attempt.line
        assert ended.outcome is Outcome.CRASHED
        assert MISSING in (ended.error or "")

    async def test_a_new_conversation_already_saved_is_refused_as_the_binary_refuses_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        minted = uuid.UUID(int=0)
        monkeypatch.setattr("coder_eval_antigravity.launch.uuid", SimpleNamespace(uuid4=lambda: minted))
        saved = tmp_path / "home" / ".antigravity" / "sessions" / f"coder-eval-{minted.hex}.db"
        saved.parent.mkdir(parents=True)
        saved.touch()
        result, audit = await _run(tmp_path)
        assert _init(audit).session_continuation_mode == wire_pb.HarnessConfig.CREATE_ONLY
        ended = result.attempt.line
        assert ended.outcome is Outcome.CRASHED
        assert "already exists" in (ended.error or "")


class TestTheCredential:
    async def test_the_key_reaches_the_harness_on_the_wire_and_never_a_stored_line(self, tmp_path: Path) -> None:
        result, audit = await _run(tmp_path)
        endpoints = {model.gemini_api_endpoint.api_key for model in _init(audit).models}
        assert endpoints == {KEY}
        assert all(KEY not in line.model_dump_json() for line in result.lines)
        assert KEY not in " ".join(audit.argv)

    async def test_the_plugin_puts_the_key_in_no_environment_it_spawns(self, tmp_path: Path) -> None:
        """Neither the binary's environment nor its commands' holds it (arch#antigravity)."""
        _, audit = await _run(tmp_path)
        assert KEY not in dict(audit.input_config.env).values()
        assert KEY not in audit.env.values()

    async def test_the_websocket_is_opened_with_the_key_the_binary_named(self, tmp_path: Path) -> None:
        _, audit = await _run(tmp_path)
        assert audit.headers["x-goog-api-key"] == HARNESS_KEY

    async def test_a_websocket_opened_with_another_key_crashes_the_turn(self, tmp_path: Path) -> None:
        result, audit = await _run(tmp_path, answered_key="not-the-harness-key", budgets=KILL_BUDGETS)
        assert audit.headers["x-goog-api-key"] == "not-the-harness-key"
        assert audit.init is None, "the binary refused the socket before the handshake"
        assert result.attempt.line.outcome is Outcome.CRASHED


class TestTheHeader:
    async def test_the_stream_names_the_sdk_a_replay_must_install(self, tmp_path: Path) -> None:
        opened = (await _run(tmp_path))[0].lines[0]
        assert getattr(opened, "event", None) == "stream_opened"
        assert (opened.sdk_package, opened.sdk_version) == (SDK_PACKAGE, PINNED_SDK_VERSION)  # type: ignore[attr-defined]


class TestTheCooperativeStop:
    """The rest of the stop, beside the `cooperative_stop` probe: no stop sends no cancel, the turn cap,
    and a vendor that ignores the cancel."""

    async def test_a_turn_nobody_stopped_sends_no_cancel(self, tmp_path: Path) -> None:
        """The inverse: a cancel task that fired without a stop would pass the stop probe."""
        result, audit = await _run(tmp_path)
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert audit.halts == 0

    async def test_max_turns_stops_when_the_turn_past_the_cap_starts(self, tmp_path: Path) -> None:
        """The cap is the monitor's: it latches at the first step of model turn N+1."""
        result, audit = await _run(
            tmp_path, body="generations", args={"count": 3, "until_halted": True}, limits=RunLimits(max_turns=1)
        )
        assert_the_turn_stopped(result, outcome=Outcome.MODEL_TURN_CAP, tool_calls=0)
        assert audit.halts == 1

    async def test_a_vendor_that_ignores_the_cancel_is_still_stopped(self, tmp_path: Path) -> None:
        """The cap asks, the vendor carries on, and the adapter's own cancel closes the client."""
        result, audit = await _run(
            tmp_path, body="tool_then_wait", args={"honour_the_halt": False}, limits=CAP, budgets=KILL_BUDGETS
        )
        assert_the_turn_stopped(result)
        assert audit.halts == 1, "the vendor was asked, and it is the vendor that did not stop"


class TestAFailedTurn:
    async def test_communicate_crash_returns_a_crashed_outcome(self, tmp_path: Path) -> None:
        """The harness's own fatal error, raised by the SDK, crashes the turn and names the error."""
        result, _ = await _run(tmp_path, body="crash_after_reply")
        ended = result.attempt.line
        assert ended.outcome is Outcome.CRASHED
        assert "stream died" in (ended.error or "")

    async def test_a_failed_turn_keeps_its_generation_count_and_completed_reply(self, tmp_path: Path) -> None:
        result, _ = await _run(tmp_path, body="crash_after_reply")
        assert len(agent_steps(result.trajectory)) == 2
        (entry,) = extension(result.trajectory)["turns"]
        assert entry["agent_output"] == "partial answer"

    async def test_a_usage_update_that_lands_after_the_next_step_still_bills_its_own_generation(
        self, tmp_path: Path
    ) -> None:
        """The SDK hands on a step before it reads the usage update behind it."""
        result, _ = await _run(tmp_path, body="late_usage")
        steps = agent_steps(result.trajectory)
        assert [[block["kind"] for block in extension(step)["blocks"]] for step in steps] == [["thinking"], ["text"]]
        assert [step.metrics.prompt_tokens for step in steps] == [10, 20]

    async def test_a_binary_that_hangs_up_mid_turn_is_a_crash_and_never_an_idle_turn(self, tmp_path: Path) -> None:
        """A clean close of the socket ends the SDK's stream quietly, with the conversation still running."""
        result, _ = await _run(tmp_path, body="hangs_up_mid_turn", note="about to hang up", budgets=KILL_BUDGETS)
        assert _methods(result) == ["coder_eval/session", "coder_eval/usage", "step"]
        assert result.attempt.line.outcome is Outcome.CRASHED
        assert "about to hang up" in _stored(result, "stderr"), "the binary's stderr is stored as it comes"

    async def test_a_binary_that_never_answers_crashes_the_turn(self, tmp_path: Path) -> None:
        """A binary that exits before its handshake: the SDK says so, and the turn crashes."""
        fake_dir = tmp_path / "fake-bin"
        binary = write_fake_cli(
            fake_dir, "localharness", body="sys.stderr.write('no handshake\\n'); exit(3)", version="not-asked"
        )
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr("coder_eval_antigravity.launch.packaged_binary", lambda: str(binary))
            async with conformance_environment(
                tmp_path, task_id="plugin/antigravity", harness=AntigravityHarness
            ) as environment:
                spec = conformance_spec(
                    AntigravityAgentConfig(type="antigravity"),
                    workspace_cwd=str(environment.workspace_root),
                    home=str(tmp_path / "home"),
                    harness_settings=explicit_settings(gemini_api_key=KEY),
                )
                result = await run_conformance(
                    AntigravityHarness(), spec, env=environment, fake_dir=fake_dir, budgets=KILL_BUDGETS
                )
        assert result.attempt.line.outcome is Outcome.CRASHED
        assert "no handshake" in (result.attempt.line.error or "")


class TestTheLiveDecodeAndTheReplayAreOneRecord:
    """The replays beside the shared ones: each also asserts what the wire or the record shows."""

    async def test_a_turn_waiting_on_a_backgrounded_job_is_closed_at_the_bound_and_completes(
        self, tmp_path: Path
    ) -> None:
        """The SDK never reports this turn idle; without the host's close (arch#antigravity) it
        would be ``timeout``."""
        result, audit = await _run(tmp_path, body="waits_on_a_backgrounded_job", budgets=BOUNDED)
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert _call_statuses(result) == {"Bash": "unknown"}
        assert audit.halts == 0, "nothing asked the vendor to stop"
        assert "deadline_expired" not in _events(result)
        assert_replays_to_the_stored_trajectory(result, AntigravityHarness())

    async def test_a_turn_still_replying_at_the_bound_is_left_to_the_deadline(self, tmp_path: Path) -> None:
        """The close is sent only to a turn that waits on a job; this one the runner's deadline ends."""
        result, _ = await _run(tmp_path, body="still_replying", budgets=BOUNDED)
        assert result.attempt.line.outcome is Outcome.TIMEOUT
        assert "deadline_expired" in _events(result)
        assert_replays_to_the_stored_trajectory(result, AntigravityHarness())

    async def test_an_idle_conversation_with_a_call_still_active_completes_at_once(self, tmp_path: Path) -> None:
        """No poll waits for the call: the conversation said it was idle."""
        result, _ = await _run(tmp_path, body="backgrounded")
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert _call_statuses(result) == {"Bash": "unknown"}
        assert_replays_to_the_stored_trajectory(result, AntigravityHarness())

    async def test_every_stored_step_is_the_sdk_s_own_dump(self, tmp_path: Path) -> None:
        result, _ = await _run(tmp_path)
        stored = [json.loads(text) for text in _stored(result, "stdout")]
        methods = [found["method"] for found in stored]
        assert methods[:2] == ["coder_eval/session", "coder_eval/usage"], "the baseline comes before any step"
        assert [method for method in methods[2:] if method != "coder_eval/usage"] == ["step", "step", "coder_eval/idle"]
        assert methods.count("coder_eval/usage") == 2, "one rise; where it lands depends on when the SDK read it"
        steps = [found["params"] for found in stored if found["method"] == "step"]
        assert {"trajectory_id", "step_index", "status"} <= set(steps[-1])
        assert stored[1]["params"] == UsageMetadata().model_dump(mode="json"), "a new conversation counts nothing yet"

    async def test_a_resumed_turn_books_only_its_own_tokens(self, tmp_path: Path) -> None:
        """The binary answers a RESUME with the saved total; the second turn books the difference
        (arch#antigravity)."""
        first, _ = await _run(tmp_path)
        saved = {"prompt_token_count": 5000, "candidates_token_count": 400, "total_token_count": 5400}
        second, _ = await _run(tmp_path, session=first.trajectory.session_id, resume_usage=saved)
        assert second.attempt.line.outcome is Outcome.COMPLETED
        stored = [json.loads(text) for text in _stored(second, "stdout")]
        assert stored[1]["params"]["prompt_token_count"] == 5000, "the baseline is the saved total"
        (entry,) = extension(second.trajectory)["turns"]
        assert (entry["usage"]["uncached_input"], entry["usage"]["output"]) == (100, 20)


GOLDEN = Path(__file__).with_name("owned_stream_golden.jsonl")
"""A recording of the lines the harness stores for one `tool_then_reply` turn whose binary wrote one
stderr line."""

GOLDEN_NOTE = "a note on stderr"
"""The line the golden turn's binary writes on its stderr."""

MINTED = re.compile(r"coder-eval-[0-9a-f]{32}")
"""A conversation id the launch minted: it differs per run, so the golden masks it."""


def _masked(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _masked(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked(item) for item in value]
    return MINTED.sub("<conversation>", value) if isinstance(value, str) else value


def stored_lines(result: Conformance) -> list[dict[str, Any]]:
    """Every stored harness line but the adapter's own diagnostics, masked: what the golden holds."""
    found: list[dict[str, Any]] = []
    for line in result.lines:
        text = getattr(line, "line", None)
        if not isinstance(text, str) or text.startswith(DIAGNOSTIC_PREFIX):
            continue
        src = getattr(line, "src", None)
        payload = json.loads(text) if src == "stdout" else text
        found.append({"turn": line.turn, "attempt": line.attempt, "src": src, "line": _masked(payload)})
    return found


def comparable(lines: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """The stored lines by what is fixed about them: every stdout line but the usage readings, in order;
    the usage readings, in order; the stderr lines, in order.

    A reading is stored after the step during which the SDK saw the usage move, and which step
    that is depends on when the SDK's reader ran, so its place among the steps is not compared.
    The adapter tees the binary's stderr as it comes, so its place among the stdout lines is not
    fixed, and each source is compared on its own.
    """
    stdout = [line for line in lines if line["src"] == "stdout"]
    return {
        "stdout": [line for line in stdout if line["line"]["method"] != USAGE_NOTIFICATION],
        "usage": [line for line in stdout if line["line"]["method"] == USAGE_NOTIFICATION],
        "stderr": [line for line in lines if line["src"] == "stderr"],
    }


async def test_the_stored_lines_are_the_ones_the_sdk_in_the_host_stored(tmp_path: Path) -> None:
    """The adapter stores the recorded lines, compared once parsed and masked."""
    result, _ = await _run(tmp_path, body="tool_then_reply", note=GOLDEN_NOTE)
    golden = [json.loads(text) for text in GOLDEN.read_text(encoding="utf-8").splitlines()]
    assert comparable(stored_lines(result)) == comparable(golden)
