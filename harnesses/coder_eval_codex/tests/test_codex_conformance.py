"""Every ENFORCED contract row reaches the real app-server, proved on the fake child's own audit.

A probe launches `CodexHarness` through `coder_eval.testing.conformance` against a generated
``codex`` that speaks the SDK's own JSON-RPC, and then reads the requests that child recorded —
for the system prompt, the ``thread/start`` params — and the files the launch put in the
environment. Asserting the built options instead would prove only that the plugin believes its
own bookkeeping. `KIT` hands the probes and the turns to the scenarios every harness suite
shares, whose first is the totality gate: two rows and the stop.

The `Environment` comes from the kit and never from a driver this file builds: a plugin's suite
imports `coder_eval.spi`, `coder_eval.testing` and `coder_eval.testing.conformance` only (arch#opencode-and-pi),
and the adapter's protocol names from `coder_eval_adapter.base`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from codex_conformance_body import (
    CHILD_MINED_LINE,
    CHILD_MODEL,
    CHILD_THREAD,
    CODEX_BODY,
    CODEX_RETRIED_ERROR_BODY,
    CODEX_SUBAGENT_BODY,
    CODEX_SUBAGENT_THEN_WAIT_BODY,
    CODEX_TOOL_BODY,
    CODEX_TOOL_THEN_IGNORE_INTERRUPT_BODY,
    CODEX_TOOL_THEN_WAIT_BODY,
    FAKE_VERSION,
    SKILLS_SEEN_NAME,
    THREAD_ID,
)

from coder_eval.spi import Outcome, RunLimits
from coder_eval.testing.conformance import (
    ADAPTER_STOP_EVENTS,
    STOP_ROW,
    STOP_SIGNAL,
    Audit,
    BelowRange,
    Conformance,
    ConformanceKit,
    ReplayCase,
    RunnerBudgets,
    assert_replays_to_the_stored_trajectory,
    assert_the_turn_stopped,
    conformance_environment,
    conformance_scenarios,
    conformance_spec,
    require_audit,
    run_conformance,
    write_fake_cli,
)
from coder_eval_adapter.base import DIAGNOSTIC_PREFIX
from coder_eval_codex.config import CodexAgentConfig
from coder_eval_codex.contract import (
    CONTRACT,
    EXECUTABLE,
    MINIMUM_CLI_VERSION,
    PINNED_SDK_VERSION,
    ROLLOUT_NOTIFICATION,
    SDK_PACKAGE,
)
from coder_eval_codex.harness import CodexHarness
from coder_eval_codex.launch import PINNED_LIMITS
from coder_eval_codex.settings import CodexSettings


MARKER = "CONFORMANCE-MARKER-9c1d"
"""A value that could only have come from the config, so finding it proves the path."""

SKILL_NAME = "greeting"

BUDGETS = RunnerBudgets(interrupt_seconds=2.0, reap_seconds=2.0)
"""A conformance kill is measured in the test's own time, not in the production five seconds.

Wider than the CLI kinds': the stop has to reach the vendor client, which answers over a socket
pair and then has to see its own ``turn/completed`` come back."""

CAP = RunLimits(max_tool_calls=1)

GOLDEN = Path(__file__).with_name("owned_stream_golden.jsonl")
"""The stored lines of one `CODEX_TOOL_BODY` turn, recorded from the SDK-in-host drive the adapter replaced."""

STAMP_KEYS = frozenset({"started_at_ms", "completed_at_ms"})
"""The fields whose value is the fake's clock, masked in the golden."""


def _settings(**fields: Any) -> CodexSettings:
    """Every Codex name explicit, so a developer's exported ``CODEX_BASE_URL`` reaches no case."""
    explicit: dict[str, Any] = {
        "codex_api_key": None,
        "codex_base_url": None,
        "codex_api_version": None,
        "codex_model": None,
    }
    return CodexSettings(**(explicit | fields))


def _stage_skill(root: Path) -> str:
    """One staged plugin tree under the conformance root, as `PluginStep` would have left it."""
    skill = root / "plugins" / "skills" / SKILL_NAME
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(MARKER, encoding="utf-8")
    return str(root / "plugins")


@contextlib.asynccontextmanager
async def _turn(
    tmp_path: Path,
    *,
    body: str = CODEX_BODY,
    version: str = FAKE_VERSION,
    staged: str | None = None,
    limits: RunLimits | None = None,
    session: str | None = None,
    harness_settings: CodexSettings | None = None,
    **fields: Any,
) -> AsyncIterator[Conformance]:
    """One turn of the Codex harness against a fake ``codex``, its workspace still there.

    The launch's `cli_bin_dir` is the fake's directory for the turn, so the local launch names the
    fake by path where it names the `openai-codex-cli-bin` file (``codex.exe`` on Windows, which
    `write_fake_cli` writes), and no PATH lookup can find the SDK's own binary first.
    """
    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=body, version=version)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr("coder_eval_codex.launch.cli_bin_dir", lambda: str(fake_dir))
        async with conformance_environment(tmp_path, task_id="plugin/codex", harness=CodexHarness) as environment:
            spec = conformance_spec(
                CodexAgentConfig(type="codex", **fields),
                workspace_cwd=str(environment.workspace_root),
                home=str(tmp_path / "home"),
                harness_settings=harness_settings if harness_settings is not None else _settings(),
                session=session,
                skill_roots=(f"{staged}/skills",) if staged is not None else (),
            )
            yield await run_conformance(
                CodexHarness(), spec, env=environment, fake_dir=fake_dir, budgets=BUDGETS, limits=limits
            )


async def _run(tmp_path: Path, **options: Any) -> Conformance:
    """`_turn`, once its environment is stopped."""
    async with _turn(tmp_path, **options) as result:
        return result


def _events(result: Conformance, event: str) -> list[Any]:
    """Every runner line of one event, in order."""
    return [line for line in result.lines if getattr(line, "event", None) == event]


def _requests(audit: Audit) -> list[dict[str, Any]]:
    """Every JSON-RPC request the child really received, in order."""
    return [json.loads(line) for line in audit.stdin.splitlines() if line.strip()]


def _request(audit: Audit, method: str) -> dict[str, Any]:
    found = [message for message in _requests(audit) if message.get("method") == method]
    assert found, f"the child received no {method} request; it saw {[m.get('method') for m in _requests(audit)]}"
    return found[0]


async def _probe_system_prompt(tmp_path: Path) -> None:
    """The prompt is ``developer_instructions`` on ``thread/start``, never part of the user turn."""
    audit = require_audit(await _run(tmp_path, system_prompt=MARKER))
    start = _request(audit, "thread/start")
    assert start["params"]["developerInstructions"] == MARKER
    assert MARKER not in json.dumps(_request(audit, "turn/start"))
    assert MARKER not in audit.argv


async def _probe_plugin_skills(tmp_path: Path) -> None:
    """Each staged skill is a real folder at ``<cwd>/.agents/skills/<name>`` while Codex discovers it,
    and the turn's end removes it, so a grade command does not walk it."""
    staged = await asyncio.to_thread(_stage_skill, tmp_path)
    async with _turn(tmp_path, staged=staged) as result:
        workspace = Path(_request(require_audit(result), "thread/start")["params"]["cwd"])
        seen = await asyncio.to_thread((tmp_path / "fake-bin" / SKILLS_SEEN_NAME).read_text, encoding="utf-8")
        left = await asyncio.to_thread((workspace / ".agents").exists)
    assert json.loads(seen) == {SKILL_NAME: {"text": MARKER, "link": False}}
    assert not left


async def _probe_stop(tmp_path: Path) -> None:
    """What the CHILD received, not only what the runner's own event list says it asked for.

    `interrupt_sent` is written before the ``stop`` line is sent, so it records the runner's
    request and cannot say whether a `turn/interrupt` reached the app-server. The fake's audit
    can, and the body it runs falls silent on the notification that trips the cap — so an adapter
    that looked for the stop only between notifications fails here. The stop keeps the adapter.
    """
    result = await _run(tmp_path, body=CODEX_TOOL_THEN_WAIT_BODY, limits=CAP)
    assert_the_turn_stopped(result)
    assert [message.get("method") for message in _requests(require_audit(result))] == [
        "initialize",
        "initialized",
        "thread/start",
        "turn/start",
        "turn/interrupt",
    ]
    assert [line.event for line in result.lines if hasattr(line, "event")] == list(ADAPTER_STOP_EVENTS)
    assert [getattr(line, "signal", None) for line in _events(result, "reap_done")] == [STOP_SIGNAL]


async def _probe_unstaged(tmp_path: Path) -> None:
    """The other half of the `plugin_skills` row: a run that staged nothing copies nothing."""
    result = await _run(tmp_path)
    workspace = Path(_request(require_audit(result), "thread/start")["params"]["cwd"])
    assert not await asyncio.to_thread((workspace / ".agents").exists)


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_run,
    harness=CodexHarness,
    probes={"system_prompt": _probe_system_prompt, "plugin_skills": _probe_plugin_skills, STOP_ROW: _probe_stop},
    unstaged=_probe_unstaged,
    session=lambda _: THREAD_ID,
    recorded_version=FAKE_VERSION,
    below_range=BelowRange(answer="codex-cli 0.143.9", minimum=MINIMUM_CLI_VERSION),
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED, options={"system_prompt": MARKER}),
        "capped": ReplayCase(outcome=Outcome.TOOL_CALL_CAP, body=CODEX_TOOL_THEN_WAIT_BODY, limits=CAP),
    },
)
"""No permission-mode rows: Codex honours no `permission_mode`, `allowed_tools` or
`disallowed_tools` — every mode runs full access with no reviewer — and the contract says so."""
SCENARIOS = conformance_scenarios(KIT)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


class TestTheTurnTheChildScripted:
    async def test_the_workspace_is_what_the_thread_was_opened_on(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        named = await asyncio.to_thread(Path(_request(audit, "thread/start")["params"]["cwd"]).resolve)
        assert named == await asyncio.to_thread(Path(audit.cwd).resolve)

    async def test_the_process_the_runner_records_is_the_adapter(self, tmp_path: Path) -> None:
        """The SDK in the adapter spawns and reaps the app-server; the runner names the adapter."""
        result = await _run(tmp_path)
        spawned = [line for line in result.lines if getattr(line, "event", None) == "process_spawned"]
        assert [line.owner for line in spawned] == ["runner"]  # type: ignore[attr-defined]
        assert isinstance(spawned[0].pid, int)  # type: ignore[attr-defined]


async def test_the_stream_names_the_sdk_a_replay_must_install(tmp_path: Path) -> None:
    opened = (await _run(tmp_path)).lines[0]
    assert getattr(opened, "event", None) == "stream_opened"
    assert (opened.sdk_package, opened.sdk_version) == (SDK_PACKAGE, PINNED_SDK_VERSION)  # type: ignore[attr-defined]


CUSTOM_ENDPOINT: Mapping[str, str] = {
    "codex_base_url": "https://gateway.example/v1",
    "codex_api_version": "2026-01-01",
}
"""An endpoint, so the custom provider's registration is among what a resume must send again."""


class TestTheAppliedModel:
    """The record names the model the app-server applied, whatever pinned it."""

    async def test_an_unpinned_turn_records_the_servers_model(self, tmp_path: Path) -> None:
        assert (await _run(tmp_path)).applied.model == "gpt-fake"

    async def test_a_resumed_turn_records_it_too(self, tmp_path: Path) -> None:
        assert (await _run(tmp_path, session=THREAD_ID)).applied.model == "gpt-fake"


class TestTheResume:
    """A later turn of the replicate re-opens its thread under every option the first turn sent.

    0.12.7 keeps one thread alive for the whole replicate and never resumes, so what the
    app-server persists across a resume is unmeasured. Sending the options again is the answer
    that depends on nothing it remembers; this pins that a resume carries the same ones a start
    does, on the child's own audit.
    """

    async def test_a_resume_sends_every_option_a_start_would(self, tmp_path: Path) -> None:
        started = require_audit(
            await _run(
                tmp_path / "start", harness_settings=_settings(**CUSTOM_ENDPOINT), system_prompt=MARKER, model="gpt-pin"
            )
        )
        resumed = require_audit(
            await _run(
                tmp_path / "resume",
                session=THREAD_ID,
                harness_settings=_settings(**CUSTOM_ENDPOINT),
                system_prompt=MARKER,
                model="gpt-pin",
            )
        )
        opened = dict(_request(started, "thread/start")["params"])
        again = dict(_request(resumed, "thread/resume")["params"])
        resumed_thread = again.pop("threadId")
        assert resumed_thread == THREAD_ID
        for params, audit in ((again, resumed), (opened, started)):
            named = await asyncio.to_thread(Path(params.pop("cwd")).resolve)
            assert named == await asyncio.to_thread(Path(audit.cwd).resolve), "each turn names its own workspace"
        assert again == opened
        assert "thread/start" not in [message.get("method") for message in _requests(resumed)]

    async def test_the_options_a_resume_carries_are_the_ones_that_route_and_pin_the_turn(self, tmp_path: Path) -> None:
        audit = require_audit(
            await _run(
                tmp_path,
                session=THREAD_ID,
                harness_settings=_settings(**CUSTOM_ENDPOINT),
                system_prompt=MARKER,
                model="gpt-pin",
            )
        )
        params = _request(audit, "thread/resume")["params"]
        assert (params["developerInstructions"], params["model"], params["modelProvider"]) == (
            MARKER,
            "gpt-pin",
            "custom",
        )
        assert params["config"]["model_providers"]["custom"]["base_url"] == CUSTOM_ENDPOINT["codex_base_url"]
        assert params["approvalPolicy"] == "never"


class TestTheEffortAndThePins:
    """What the spawned app-server received: the effort on ``turn/start`` and the pins on its argv."""

    async def test_a_set_effort_reaches_the_turn_start(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path, effort="high"))
        assert _request(audit, "turn/start")["params"]["effort"] == "high"

    async def test_no_effort_sends_none_and_the_pins_reach_the_argv(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        assert "effort" not in _request(audit, "turn/start")["params"]
        at = audit.argv.index("tool_output_token_limit=10000") - 1
        assert audit.argv[at : at + len(PINNED_LIMITS)] == PINNED_LIMITS


class TestTheCooperativeStop:
    """The other half of the `cooperative_stop` probe, which reads the stop on the child's audit."""

    async def test_a_turn_nobody_stopped_sends_no_interrupt(self, tmp_path: Path) -> None:
        """The inverse of the stop probe: an interrupt task that fired without a stop would pass it."""
        result = await _run(tmp_path)
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert [message.get("method") for message in _requests(require_audit(result))] == [
            "initialize",
            "initialized",
            "thread/start",
            "turn/start",
        ]


async def test_a_retried_error_is_kept_on_the_turn_and_replays_to_it(tmp_path: Path) -> None:
    """The stored line spells the code by field name; the reducer stamps ``at`` on both sides."""
    result = await _run(tmp_path, body=CODEX_RETRIED_ERROR_BODY)
    entry = result.trajectory.model_dump(mode="json")["extra"]["coder_eval"]["turns"][0]
    assert (result.attempt.line.outcome, entry.get("error")) == (Outcome.COMPLETED, None)
    [retry] = entry["provider_retries"]
    assert (retry["code"], retry["http_status"], retry["kind"], retry["message"]) == (
        "response_stream_disconnected",
        504,
        "agent_crash",
        "stream disconnected",
    )
    assert retry["at"] is not None
    assert_replays_to_the_stored_trajectory(result, CodexHarness())


def _masked(value: Any, roots: tuple[Path, ...]) -> Any:
    """``value`` with each clock field, and each path in one of ``roots`` (real paths), replaced by a placeholder."""
    if isinstance(value, dict):
        return {key: "<ms>" if key in STAMP_KEYS else _masked(item, roots) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked(item, roots) for item in value]
    if isinstance(value, str) and Path(value).is_absolute():
        real = Path(os.path.realpath(value))
        for index, root in enumerate(roots):
            if real.is_relative_to(root):
                rest = real.relative_to(root).as_posix()
                return f"<root{index}>" if rest == "." else f"<root{index}>/{rest}"
    return value


def stored_lines(result: Conformance, *roots: Path) -> list[dict[str, Any]]:
    """Every stored harness line but the adapter's own diagnostics, masked: what the golden holds.

    ``roots`` are the case's directories (its workspace first), whose paths differ per run.
    """
    real = tuple(Path(os.path.realpath(root)) for root in roots)
    found: list[dict[str, Any]] = []
    for line in result.lines:
        text = getattr(line, "line", None)
        if not isinstance(text, str) or text.startswith(DIAGNOSTIC_PREFIX):
            continue
        src = getattr(line, "src", None)
        payload = json.loads(text) if src == "stdout" else text
        found.append({"turn": line.turn, "attempt": line.attempt, "src": src, "line": _masked(payload, real)})
    return found


def _of(lines: list[dict[str, Any]], src: str) -> list[dict[str, Any]]:
    return [line for line in lines if line["src"] == src]


async def test_the_stored_lines_are_the_ones_the_sdk_in_the_host_stored(tmp_path: Path) -> None:
    """The adapter stores the notifications the replaced drive stored, compared once parsed and masked.

    A stdout line is compared as its JSON object, a stderr line as its text, so key order and
    spacing are not compared.

    Each source is compared in order on its own: the replaced drive stored the child's stderr at
    the end of the turn, and the adapter tees it as it comes.
    """
    result = await _run(tmp_path, body=CODEX_TOOL_BODY)
    lines = stored_lines(result, Path(require_audit(result).cwd), tmp_path)
    golden = [json.loads(text) for text in GOLDEN.read_text(encoding="utf-8").splitlines()]
    assert _of(lines, "stdout") == _of(golden, "stdout")
    assert _of(lines, "stderr") == _of(golden, "stderr")
    assert {line["src"] for line in lines} == {line["src"] for line in golden}


class TestTheRolloutMining:
    """`after` mines each spawned child's rollout on the host, through the environment, before `finish`."""

    async def test_a_spawned_childs_rollout_is_stored_after_the_turn(self, tmp_path: Path) -> None:
        result = await _run(tmp_path, body=CODEX_SUBAGENT_BODY)
        assert result.attempt.line.outcome is Outcome.COMPLETED, result.attempt.line.error
        mined = [line for line in result.lines if ROLLOUT_NOTIFICATION in str(getattr(line, "line", ""))]
        stored = [(line.turn, line.attempt, line.src, line.line) for line in mined]  # type: ignore[attr-defined]
        assert stored == [(1, 1, "stdout", CHILD_MINED_LINE)]
        params = json.loads(CHILD_MINED_LINE)["params"]
        assert (params["thread_id"], params["model"]) == (CHILD_THREAD, CHILD_MODEL)
        assert_replays_to_the_stored_trajectory(result, CodexHarness())

    async def test_a_turn_the_runner_stopped_is_mined_too(self, tmp_path: Path) -> None:
        """A stop does not unbill the child: after the kept stop, `after` looks once and stores it.

        The child's own shell call, read off the mined line, is the turn's second call.
        """
        result = await _run(tmp_path, body=CODEX_SUBAGENT_THEN_WAIT_BODY, limits=CAP)
        assert_the_turn_stopped(result, tool_calls=2)
        assert [getattr(line, "signal", None) for line in _events(result, "reap_done")] == [STOP_SIGNAL]
        assert CHILD_MINED_LINE in [getattr(line, "line", None) for line in result.lines]


async def test_a_vendor_that_ignores_the_interrupt_is_still_stopped(tmp_path: Path) -> None:
    """The cap asks, the vendor acknowledges and carries on; the adapter's cancel closes the client."""
    result = await _run(tmp_path, body=CODEX_TOOL_THEN_IGNORE_INTERRUPT_BODY, limits=CAP)
    assert_the_turn_stopped(result)
    received = [message.get("method") for message in _requests(require_audit(result))]
    assert received[-1] == "turn/interrupt", "the vendor was asked, and it is the vendor that did not stop"
