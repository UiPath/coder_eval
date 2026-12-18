"""The one ENFORCED contract row and the stop reach the child, proved on the fake ``node``'s own audit.

A probe launches `DelegateHarness` through `coder_eval.testing.conformance` against a generated
``node`` and reads the request the child recorded on its stdin, and the host script the launch
uploaded. `KIT` hands the probes and the turns to the scenarios every harness suite shares, whose
first is the totality gate: one probe for `plugin_skills` and one for the cooperative stop.

Every case names its own ``DELEGATE_SDK_PATH``, so a developer's own install cannot change the
argv or the probe.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from delegate_conformance_body import (
    DELEGATE_AUTH_BODY,
    DELEGATE_BODY,
    DELEGATE_CONFIG_ERROR_BODY,
    DELEGATE_ORPHAN_BODY,
    DELEGATE_TOOL_THEN_WAIT_BODY,
    SESSION,
)

from coder_eval.spi import ErrorCategory, Outcome, RunLimits
from coder_eval.testing.conformance import (
    CONFIG_FILES_VAR,
    PROMPT,
    STAGED_ROOT,
    STOP_ROW,
    Audit,
    BelowRange,
    Conformance,
    ConformanceKit,
    ReplayCase,
    RunnerBudgets,
    assert_the_turn_stopped,
    conformance_environment,
    conformance_scenarios,
    conformance_spec,
    require_audit,
    run_conformance,
    write_fake_cli,
)
from coder_eval_adapter.base import CREDENTIALS
from coder_eval_uipath.delegate.config import DelegateAgentConfig
from coder_eval_uipath.delegate.contract import CONTRACT, EXECUTABLE, HOST_SUBPATH, MINIMUM_SDK_VERSION
from coder_eval_uipath.delegate.harness import DelegateHarness
from coder_eval_uipath.delegate.launch import HOST_SOURCE


BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)
"""A conformance kill is measured in the test's own time, not in the production five seconds."""

CAP = RunLimits(max_tool_calls=1)


def _home(tmp_path: Path) -> str:
    return str(tmp_path / "home")


def _sdk(tmp_path: Path) -> Path:
    """An SDK entry file this case owns; the fake ``node`` never reads it."""
    entry = tmp_path / "sdk" / "dist" / "index.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text("export class DelegateAgent {}\n")
    return entry


async def _run(
    tmp_path: Path,
    *,
    body: str = DELEGATE_BODY,
    version: str = MINIMUM_SDK_VERSION,
    staged: str | None = None,
    limits: RunLimits | None = None,
    **fields: Any,
) -> Conformance:
    """One turn of the Delegate harness against a fake ``node`` first on its PATH."""
    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=body, version=version, version_flags=("-e",))
    environ = {CONFIG_FILES_VAR: f"{_home(tmp_path)}/{HOST_SUBPATH}", "DELEGATE_SDK_PATH": str(_sdk(tmp_path))}
    async with conformance_environment(tmp_path, task_id="plugin/delegate", environ=environ) as environment:
        spec = conformance_spec(
            DelegateAgentConfig(type="delegate", **fields),
            workspace_cwd=str(environment.workspace_root),
            home=_home(tmp_path),
            skill_roots=(f"{staged}/skills",) if staged is not None else (),
        )
        return await run_conformance(
            DelegateHarness(), spec, env=environment, fake_dir=fake_dir, budgets=BUDGETS, limits=limits
        )


def _request(audit: Audit) -> dict[str, Any]:
    """The request the child really read on its stdin, after the credentials line."""
    _, request = audit.stdin.splitlines()
    return json.loads(request)


async def _probe_plugin_skills(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, staged=STAGED_ROOT))
    assert _request(audit)["options"]["bundledSkillsPath"] == f"{STAGED_ROOT}/skills"


async def _probe_stop(tmp_path: Path) -> None:
    """The runner stops the turn at the cap, and the child is still running to take the SIGINT."""
    result = await _run(tmp_path, body=DELEGATE_TOOL_THEN_WAIT_BODY, limits=CAP)
    assert_the_turn_stopped(result)
    assert ("SIGINT" in require_audit(result).signals) is (os.name != "nt"), "a Windows stop is a tree kill"


async def _probe_unstaged(tmp_path: Path) -> None:
    assert "bundledSkillsPath" not in _request(require_audit(await _run(tmp_path)))["options"]


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_run,
    harness=DelegateHarness,
    probes={"plugin_skills": _probe_plugin_skills, STOP_ROW: _probe_stop},
    unstaged=_probe_unstaged,
    session=lambda _: SESSION,
    recorded_version=MINIMUM_SDK_VERSION,
    below_range=BelowRange(answer="1.201.0", minimum=MINIMUM_SDK_VERSION),
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED),
        "capped": ReplayCase(outcome=Outcome.TOOL_CALL_CAP, body=DELEGATE_TOOL_THEN_WAIT_BODY, limits=CAP),
        "config": ReplayCase(outcome=Outcome.CRASHED, body=DELEGATE_CONFIG_ERROR_BODY),
    },
)
SCENARIOS = conformance_scenarios(KIT)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


class TestTheProcess:
    async def test_the_child_is_node_over_the_uploaded_host_and_the_sdk(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        host = f"{_home(tmp_path)}/{HOST_SUBPATH}"
        assert audit.argv == (host, str((tmp_path / "sdk" / "dist" / "index.mjs").resolve()))
        assert audit.config_files == {host: HOST_SOURCE.decode().replace("\r\n", "\n")}, "the audit reads it as text"

    async def test_the_first_line_is_the_credentials_message(self, tmp_path: Path) -> None:
        first = json.loads(require_audit(await _run(tmp_path)).stdin.splitlines()[0])
        assert first == {"type": CREDENTIALS, "values": {}}

    async def test_the_request_carries_the_prompt_and_asks_for_a_new_session(self, tmp_path: Path) -> None:
        request = _request(require_audit(await _run(tmp_path, model="gpt_5_6_luna")))
        assert (request["prompt"], request["sessionId"], request["options"]["model"]) == (
            PROMPT,
            None,
            "gpt_5_6_luna",
        )


class TestTheTurnTheChildScripted:
    async def test_a_complete_turn_is_one_generation(self, tmp_path: Path) -> None:
        result = await _run(tmp_path)
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert [step.source for step in result.trajectory.steps].count("agent") == 1

    async def test_no_sdk_is_a_config_error_that_is_not_retried(self, tmp_path: Path) -> None:
        result = await _run(tmp_path, body=DELEGATE_CONFIG_ERROR_BODY)
        assert (result.attempt.line.outcome, result.attempt.error_kind) == (
            Outcome.CRASHED,
            ErrorCategory.AGENT_CONFIG_ERROR,
        )
        assert [getattr(line, "event", None) for line in result.lines].count("process_spawned") == 1

    async def test_a_host_status_401_is_an_auth_error(self, tmp_path: Path) -> None:
        result = await _run(tmp_path, body=DELEGATE_AUTH_BODY)
        assert (result.attempt.line.outcome, result.attempt.error_kind) == (
            Outcome.CRASHED,
            ErrorCategory.AGENT_AUTH_ERROR,
        )
        assert [getattr(line, "event", None) for line in result.lines].count("process_spawned") == 1

    async def test_an_orphan_interrupted_result_leaves_the_crash_retryable(self, tmp_path: Path) -> None:
        """The runner retries a crash only when the attempt started no call."""
        ended = (await _run(tmp_path, body=DELEGATE_ORPHAN_BODY)).attempt.line
        assert (ended.outcome, ended.tool_calls) == (Outcome.CRASHED, 0)


@pytest.mark.parametrize(
    ("version", "admitted"), [("1.202.0", True), ("1.202.1", True), ("1.203.0", False), ("1.207.0", False)]
)
def test_the_contract_admits_the_sdk_below_1_203_only(version: str, admitted: bool) -> None:
    """From 1.203.0 ``sendMessage`` takes an options object, and the host passes a session id string."""
    assert CONTRACT.version_range.contains(version) is admitted
