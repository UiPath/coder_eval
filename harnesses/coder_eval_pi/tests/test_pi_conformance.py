"""Every ENFORCED contract row reaches the real CLI, proved on the fake child's own audit.

A probe launches `PiHarness` through `coder_eval.testing.conformance` against a generated ``pi``
and then reads the argv the child recorded. Asserting the built argv instead would prove only
that the adapter believes its own bookkeeping; the audit is what the process really got.
`KIT` hands the probes and the turns to the scenarios every harness suite shares, whose first is
the totality gate: one probe per enforced row, one per declared permission mode and one for the
cooperative stop, no more.

The `Environment` comes from the kit and never from a driver this file builds: a plugin's suite
imports `coder_eval.spi` and `coder_eval.testing` only (arch#opencode-and-pi).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from pi_conformance_body import PI_BODY, PI_RECOVERED_ERROR_BODY, PI_TERMINAL_ERROR_BODY, PI_TOOL_THEN_WAIT_BODY

from coder_eval.spi import Outcome, PermissionMode, RunLimits
from coder_eval.testing.conformance import (
    PROMPT,
    STAGED_ROOT,
    STOP_EVENTS,
    STOP_ROW,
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
from coder_eval_pi.config import PiAgentConfig
from coder_eval_pi.contract import CONTRACT, EXECUTABLE, MINIMUM_CLI_VERSION, SESSION_SUBDIR
from coder_eval_pi.harness import PiHarness


MARKER = "CONFORMANCE-MARKER-7f3a"
"""A value that could only have come from the config, so finding it proves the path."""

FAKE_VERSION = "0.87.1"

BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)
"""A conformance kill is measured in the test's own time, not in the production five seconds."""

CAP = RunLimits(max_tool_calls=1)
BASH: dict[str, Any] = {"allowed_tools": ["Bash"]}


async def _run(tmp_path: Path, **fields: Any) -> Conformance:
    """One turn of the Pi harness against a fake ``pi`` first on its PATH."""
    result, _ = await _run_and_workspace(tmp_path, **fields)
    return result


async def _run_and_workspace(
    tmp_path: Path,
    *,
    body: str = PI_BODY,
    version: str = FAKE_VERSION,
    staged: str | None = None,
    limits: RunLimits | None = None,
    **fields: Any,
) -> tuple[Conformance, str]:
    """The same turn, and the workspace root the environment handed the launch.

    The environment mints that root itself under `MOVE_ON_WRITE`, so a case that asserts where
    the child ran has to read it here rather than rebuild it from ``tmp_path``.
    """
    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=body, version=version)
    async with conformance_environment(tmp_path, task_id="plugin/pi") as environment:
        workspace = str(environment.workspace_root)
        spec = conformance_spec(
            PiAgentConfig(type="pi", **fields),
            workspace_cwd=workspace,
            home=str(tmp_path / "home"),
            skill_roots=(f"{staged}/skills",) if staged is not None else (),
        )
        result = await run_conformance(
            PiHarness(), spec, env=environment, fake_dir=fake_dir, budgets=BUDGETS, limits=limits
        )
    return result, workspace


def _value(audit: Audit, flag: str) -> str:
    """The token after ``flag`` in the argv the child recorded."""
    argv = list(audit.argv)
    assert flag in argv, f"{flag} is not in {argv}"
    return argv[argv.index(flag) + 1]


async def _probe_system_prompt(tmp_path: Path) -> None:
    """The prompt reaches the append flag, and the user turn reaches the child unchanged."""
    audit = require_audit(await _run(tmp_path, system_prompt=MARKER))
    assert _value(audit, "--append-system-prompt") == MARKER
    assert audit.argv[-1] == PROMPT


async def _probe_plugin_skills(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, staged=STAGED_ROOT))
    assert _value(audit, "--skill") == f"{STAGED_ROOT}/skills"


async def _probe_allowed_tools(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, allowed_tools=["Bash", "Read"]))
    assert _value(audit, "--tools") == "bash,read"


async def _probe_disallowed_tools(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, disallowed_tools=["Edit"]))
    assert _value(audit, "--exclude-tools") == "edit,multiedit,patch"


async def _probe_plan(tmp_path: Path) -> None:
    """Each tool `BaseAgentConfig.denied_tools` denies under `plan` is excluded; approval never prompts."""
    audit = require_audit(await _run(tmp_path, permission_mode=PermissionMode.PLAN))
    assert set(_value(audit, "--exclude-tools").split(",")) == {"bash", "edit", "multiedit", "patch", "write"}
    assert "--no-approve" in audit.argv


async def _probe_bypass(tmp_path: Path) -> None:
    """The unattended mode: nothing is excluded and the approval prompt is off."""
    audit = require_audit(await _run(tmp_path, permission_mode=PermissionMode.BYPASS_PERMISSIONS))
    assert "--exclude-tools" not in audit.argv
    assert "--no-approve" in audit.argv


async def _probe_unstaged(tmp_path: Path) -> None:
    """The other half of the `plugin_skills` row: a run that staged nothing offers nothing."""
    assert "--skill" not in require_audit(await _run(tmp_path)).argv


async def _probe_stop(tmp_path: Path) -> None:
    """The cap is enforced by the runner; the child only has to still be running to take the SIGINT."""
    result = await _run(tmp_path, body=PI_TOOL_THEN_WAIT_BODY, limits=CAP, **BASH)
    assert_the_turn_stopped(result)
    assert [line.event for line in result.lines if hasattr(line, "event")] == list(STOP_EVENTS)
    assert ("SIGINT" in require_audit(result).signals) is (os.name != "nt"), "a Windows stop is a tree kill"


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_run,
    harness=PiHarness,
    probes={
        "system_prompt": _probe_system_prompt,
        "plugin_skills": _probe_plugin_skills,
        "allowed_tools": _probe_allowed_tools,
        "disallowed_tools": _probe_disallowed_tools,
        "permission_mode=plan": _probe_plan,
        "permission_mode=bypassPermissions": _probe_bypass,
        STOP_ROW: _probe_stop,
    },
    unstaged=_probe_unstaged,
    session=lambda audit: _value(audit, "--session-id"),
    recorded_version=FAKE_VERSION,
    below_range=BelowRange(answer="0.84.4", minimum=MINIMUM_CLI_VERSION),
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED, options={"system_prompt": MARKER}),
        "capped": ReplayCase(outcome=Outcome.TOOL_CALL_CAP, body=PI_TOOL_THEN_WAIT_BODY, limits=CAP, options=BASH),
        "recovered": ReplayCase(outcome=Outcome.COMPLETED, body=PI_RECOVERED_ERROR_BODY),
        "terminal": ReplayCase(outcome=Outcome.CRASHED, body=PI_TERMINAL_ERROR_BODY),
    },
)
SCENARIOS = conformance_scenarios(KIT)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


class TestTheTurnTheChildScripted:
    async def test_the_session_directory_is_under_the_agent_home(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        assert _value(audit, "--session-dir") == f"{tmp_path / 'home'}/{SESSION_SUBDIR}"

    async def test_the_launch_names_no_working_directory_of_its_own(self, tmp_path: Path) -> None:
        """Pi takes the runner's `cwd`; a launch that named a second one would give one fact two writers.

        The child ran in the workspace the environment minted and nowhere else, which a "not the
        home directory" assertion would not have said. Both sides are resolved: on macOS the
        workspace reaches the child through ``/private/var``, so comparing a resolved path
        against an unresolved one could never fail.
        """
        result, workspace = await _run_and_workspace(tmp_path)
        audit = require_audit(result)
        assert "--dir" not in audit.argv
        ran_in = await asyncio.to_thread(Path(audit.cwd).resolve)
        assert ran_in == await asyncio.to_thread(Path(workspace).resolve)


async def test_a_recovered_error_is_one_retried_request_on_the_turn(tmp_path: Path) -> None:
    """The error step Pi retried is no crash and one `provider_retries` entry, and the replay agrees."""
    result = await _run(tmp_path, body=PI_RECOVERED_ERROR_BODY)
    entry = result.trajectory.model_dump(mode="json")["extra"]["coder_eval"]["turns"][0]
    assert (result.attempt.line.outcome, entry.get("error")) == (Outcome.COMPLETED, None)
    [retry] = entry["provider_retries"]
    assert (retry["kind"], retry.get("code"), retry.get("http_status")) == ("agent_crash", None, None)
    assert retry["at"] is not None
    assert_replays_to_the_stored_trajectory(result, PiHarness())


def test_the_contract_names_the_openrouter_key_as_its_credential() -> None:
    """Pi reads no route, so the launch hands it this key on every route."""
    assert CONTRACT.credential_variables == ("OPENROUTER_API_KEY",)
