"""Every ENFORCED contract row reaches the real CLI, proved on the fake child's own audit.

A probe launches `OpenCodeHarness` through `coder_eval.testing.conformance` against a generated
``opencode`` and then reads the argv and the environment that child recorded, and — for the
system prompt — the file the launch actually uploaded into the environment. Asserting the built
config instead would prove only that the adapter believes its own bookkeeping.
`KIT` hands the probes and the turns to the scenarios every harness suite shares, whose first is
the totality gate: one probe per enforced row, one per declared permission mode and one for the
cooperative stop, no more.

The `Environment` comes from the kit and never from a driver this file builds: a plugin's suite
imports `coder_eval.spi` and `coder_eval.testing` only (arch#opencode-and-pi).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from opencode_conformance_body import OPENCODE_BODY, OPENCODE_TOOL_THEN_WAIT_BODY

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
    assert_the_turn_stopped,
    conformance_environment,
    conformance_scenarios,
    conformance_spec,
    require_audit,
    run_conformance,
    write_fake_cli,
)
from coder_eval_opencode.config import OpenCodeAgentConfig
from coder_eval_opencode.contract import CONFIG_CONTENT_VAR, CONTRACT, EXECUTABLE, MINIMUM_CLI_VERSION
from coder_eval_opencode.harness import OpenCodeHarness


MARKER = "CONFORMANCE-MARKER-7f3a"
"""A value that could only have come from the config, so finding it proves the path."""

FAKE_VERSION = "1.18.30"

BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)
"""A conformance kill is measured in the test's own time, not in the production five seconds."""

CAP = RunLimits(max_tool_calls=1)
BASH: dict[str, Any] = {"allowed_tools": ["Bash"]}


def _home(tmp_path: Path) -> str:
    return str(tmp_path / "home")


async def _run(
    tmp_path: Path,
    *,
    body: str = OPENCODE_BODY,
    version: str = FAKE_VERSION,
    staged: str | None = None,
    limits: RunLimits | None = None,
    **fields: Any,
) -> Conformance:
    """One turn of the OpenCode harness against a fake ``opencode`` first on its PATH."""
    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=body, version=version)
    async with conformance_environment(tmp_path, task_id="plugin/opencode") as environment:
        spec = conformance_spec(
            OpenCodeAgentConfig(type="opencode", **fields),
            workspace_cwd=str(environment.workspace_root),
            home=_home(tmp_path),
            skill_roots=(f"{staged}/skills",) if staged is not None else (),
        )
        return await run_conformance(
            OpenCodeHarness(), spec, env=environment, fake_dir=fake_dir, budgets=BUDGETS, limits=limits
        )


def _injected(audit: Audit) -> dict[str, Any]:
    """The config layer the child really received, read back out of its own environment."""
    assert CONFIG_CONTENT_VAR in audit.env, f"{CONFIG_CONTENT_VAR} is not in the child's environment"
    return json.loads(audit.env[CONFIG_CONTENT_VAR])


async def _probe_system_prompt(tmp_path: Path) -> None:
    """The prompt is a file the injected config names, and it never rides on the argv."""
    audit = require_audit(await _run(tmp_path, system_prompt=MARKER))
    (instructions,) = _injected(audit)["instructions"]
    assert instructions.startswith(_home(tmp_path))
    assert await asyncio.to_thread(Path(instructions).read_text, encoding="utf-8") == MARKER
    assert MARKER not in audit.argv
    assert audit.argv[-1] == PROMPT


async def _probe_plugin_skills(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, staged=STAGED_ROOT))
    assert _injected(audit)["skills"] == {"paths": [f"{STAGED_ROOT}/skills"]}


async def _probe_allowed_tools(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, allowed_tools=["Bash", "Read"]))
    permission = _injected(audit)["permission"]
    assert permission["*"] == "deny"
    assert (permission["bash"], permission["read"]) == ("allow", "allow")


async def _probe_disallowed_tools(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, disallowed_tools=["Edit"]))
    assert _injected(audit)["permission"] == {"edit": "deny"}


async def _probe_plan(tmp_path: Path) -> None:
    """Each tool `BaseAgentConfig.denied_tools` denies under `plan` is denied; the run stays unattended."""
    audit = require_audit(await _run(tmp_path, permission_mode=PermissionMode.PLAN))
    assert _injected(audit)["permission"] == {"edit": "deny", "bash": "deny"}
    assert "--auto" in audit.argv


async def _probe_bypass(tmp_path: Path) -> None:
    """The unattended mode: no denial at all, and the variable stays off the overlay."""
    audit = require_audit(await _run(tmp_path, permission_mode=PermissionMode.BYPASS_PERMISSIONS))
    assert CONFIG_CONTENT_VAR not in audit.env
    assert "--auto" in audit.argv


async def _probe_unstaged(tmp_path: Path) -> None:
    """The other half of the `plugin_skills` row: a run that staged nothing offers nothing."""
    audit = require_audit(await _run(tmp_path, disallowed_tools=["Edit"]))
    assert "skills" not in _injected(audit)


async def _probe_stop(tmp_path: Path) -> None:
    """The cap is enforced by the runner; the child only has to still be running to take the SIGINT."""
    result = await _run(tmp_path, body=OPENCODE_TOOL_THEN_WAIT_BODY, limits=CAP, **BASH)
    assert_the_turn_stopped(result)
    assert [line.event for line in result.lines if hasattr(line, "event")] == list(STOP_EVENTS)
    assert ("SIGINT" in require_audit(result).signals) is (os.name != "nt"), "a Windows stop is a tree kill"


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_run,
    harness=OpenCodeHarness,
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
    session=lambda _: "ses_conformance",
    recorded_version=FAKE_VERSION,
    below_range=BelowRange(answer="1.17.9", minimum=MINIMUM_CLI_VERSION),
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED, options={"system_prompt": MARKER}),
        "capped": ReplayCase(
            outcome=Outcome.TOOL_CALL_CAP, body=OPENCODE_TOOL_THEN_WAIT_BODY, limits=CAP, options=BASH
        ),
    },
)
SCENARIOS = conformance_scenarios(KIT)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


async def test_the_working_directory_reaches_the_dir_flag(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path))
    argv = list(audit.argv)
    named, ran = argv[argv.index("--dir") + 1], audit.cwd
    assert await asyncio.to_thread(Path(named).resolve) == await asyncio.to_thread(Path(ran).resolve)


def test_the_contract_names_the_openrouter_key_as_its_credential() -> None:
    """OpenCode reads no route, so the launch hands it this key on every route."""
    assert CONTRACT.credential_variables == ("OPENROUTER_API_KEY",)
