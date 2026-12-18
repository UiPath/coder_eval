"""The Grok Build harness runs against a fake ``grok`` whose own audit is the proof, and its model has a rate.

A probe launches `GrokHarness` through `coder_eval.testing.conformance` against a generated
``grok`` and then reads the argv and the environment that child recorded, and the ``config.toml``
and prompt file that the child read out of its own ``GROK_HOME``. Asserting the built launch
instead would prove only that the adapter believes its own bookkeeping.
`KIT` hands the probes and the turns to the scenarios every harness suite shares, whose first is
the totality gate: one probe per enforced row, one per declared permission mode and one for the
cooperative stop, no more.
`TestTheRateCard` prices ``grok-4.7`` through `price_turn`, the way a run prices a turn.

The `Environment` comes from the kit and never from a driver this file builds: a plugin's suite
imports `coder_eval.spi` and `coder_eval.testing` only (arch#opencode-and-pi).
"""

from __future__ import annotations

import asyncio
import os
import tomllib
from pathlib import Path
from typing import Any

import pytest
from grok_conformance_body import (
    GROK_AUTH_ERROR_BODY,
    GROK_BODY,
    GROK_SUBAGENT_BODY,
    GROK_TOOL_THEN_WAIT_BODY,
    SESSION,
)

from coder_eval.spi import (
    ApiRoute,
    BedrockRoute,
    ErrorCategory,
    Outcome,
    PermissionMode,
    RunLimits,
    Settings,
    Usage,
    price_turn,
)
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
from coder_eval_grok.config import GrokAgentConfig
from coder_eval_grok.contract import CONTRACT, CREDENTIAL, EXECUTABLE, MINIMUM_CLI_VERSION
from coder_eval_grok.harness import GrokHarness
from coder_eval_grok.settings import GrokSettings


MARKER = "CONFORMANCE-MARKER-7f3a"
"""A value that could only have come from the config, so finding it proves the path."""

BULLET_RULES = f"- {MARKER}"
"""A system prompt in the shape of a YAML bullet list: grok refuses it as a separate argv value."""

MODEL = "grok-4.7"

FAKE_VERSION = f"grok {MINIMUM_CLI_VERSION} (87734434fd21)"
"""What grok 1.0.112 prints for ``--version``; the header records only the dotted number."""

BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)
"""A conformance kill is measured in the test's own time, not in the production five seconds."""

CAP = RunLimits(max_tool_calls=1)
BASH: dict[str, Any] = {"allowed_tools": ["Bash"]}

BEDROCK_TOKEN = "bedrock-token-only-the-child-may-see"  # noqa: S105 — a fake value the child's audit is read back for


def _home(tmp_path: Path) -> str:
    return str(tmp_path / "home")


async def _run(
    tmp_path: Path,
    *,
    body: str = GROK_BODY,
    version: str = FAKE_VERSION,
    staged: str | None = None,
    limits: RunLimits | None = None,
    route: ApiRoute | None = None,
    settings: Settings | None = None,
    **fields: Any,
) -> Conformance:
    """One turn of the Grok Build harness against a fake ``grok`` first on its PATH."""
    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=body, version=version)
    async with conformance_environment(tmp_path, task_id="plugin/grok-build") as environment:
        spec = conformance_spec(
            GrokAgentConfig(type="grok-build", **fields),
            workspace_cwd=str(environment.workspace_root),
            home=_home(tmp_path),
            skill_roots=(f"{staged}/skills",) if staged is not None else (),
            route=route,
            settings=settings if settings is not None else Settings(),
        )
        return await run_conformance(
            GrokHarness(), spec, env=environment, fake_dir=fake_dir, budgets=BUDGETS, limits=limits
        )


def _value(audit: Audit, flag: str) -> str:
    """The value of ``flag`` in the argv the child recorded: the part after ``flag=``, else the next token."""
    argv = list(audit.argv)
    attached = [token.removeprefix(f"{flag}=") for token in argv if token.startswith(f"{flag}=")]
    if attached:
        return attached[0]
    assert flag in argv, f"{flag} is not in {argv}"
    return argv[argv.index(flag) + 1]


def _values(audit: Audit, flag: str) -> list[str]:
    """Every token after an occurrence of ``flag``, in argv order."""
    argv = list(audit.argv)
    return [argv[index + 1] for index, token in enumerate(argv) if token == flag]


def _config(audit: Audit) -> dict[str, Any]:
    """The ``config.toml`` the child read out of the ``GROK_HOME`` its environment named."""
    home = Path(audit.env["GROK_HOME"])
    [text] = [text for path, text in audit.config_files.items() if Path(path) == home / "config.toml"]
    return tomllib.loads(text)


async def _probe_system_prompt(tmp_path: Path) -> None:
    """A bullet-list prompt reaches ``--rules`` and the turn completes; the user turn reaches the prompt file."""
    result = await _run(tmp_path, system_prompt=BULLET_RULES)
    audit = require_audit(result)
    assert result.attempt.line.outcome is Outcome.COMPLETED
    assert _value(audit, "--rules") == BULLET_RULES
    assert audit.config_files[_value(audit, "--prompt-file")] == PROMPT


async def _probe_plugin_skills(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, staged=STAGED_ROOT))
    assert _config(audit).get("skills") == {"paths": [f"{STAGED_ROOT}/skills"]}


async def _probe_unstaged(tmp_path: Path) -> None:
    """The other half of the `plugin_skills` row: a run that staged nothing offers nothing."""
    assert "skills" not in _config(require_audit(await _run(tmp_path)))


async def _probe_allowed_tools(tmp_path: Path) -> None:
    audit = require_audit(await _run(tmp_path, allowed_tools=["Bash", "Read"]))
    assert _value(audit, "--tools") == "monitor,read_file,run_terminal_command"


async def _probe_disallowed_tools(tmp_path: Path) -> None:
    """Every native of a denied name, and the class rules: ``monitor`` runs a shell, and ``edit`` holds both writers."""
    audit = require_audit(await _run(tmp_path, disallowed_tools=["Bash", "Edit", "Write"]))
    assert _value(audit, "--disallowed-tools") == "monitor,run_terminal_command,search_replace,write"
    assert _values(audit, "--deny") == ["Bash", "Edit"]


async def _probe_plan(tmp_path: Path) -> None:
    """grok's plan mode, with each tool `BaseAgentConfig.denied_tools` denies under `plan` denied by class."""
    audit = require_audit(await _run(tmp_path, permission_mode=PermissionMode.PLAN))
    assert _value(audit, "--permission-mode") == "plan"
    assert _values(audit, "--deny") == ["Bash", "Edit"]
    assert "--always-approve" not in audit.argv


async def _probe_bypass(tmp_path: Path) -> None:
    """The unattended mode: every call is approved and nothing is denied."""
    audit = require_audit(await _run(tmp_path, permission_mode=PermissionMode.BYPASS_PERMISSIONS))
    assert "--always-approve" in audit.argv
    assert "--permission-mode" not in audit.argv
    assert "--deny" not in audit.argv


async def _probe_stop(tmp_path: Path) -> None:
    """The cap is enforced by the runner; the child only has to still be running to take the SIGINT."""
    result = await _run(tmp_path, body=GROK_TOOL_THEN_WAIT_BODY, limits=CAP, **BASH)
    assert_the_turn_stopped(result)
    assert [line.event for line in result.lines if hasattr(line, "event")] == list(STOP_EVENTS)
    assert ("SIGINT" in require_audit(result).signals) is (os.name != "nt"), "a Windows stop is a tree kill"


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_run,
    harness=GrokHarness,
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
    session=lambda _: SESSION,
    recorded_version=MINIMUM_CLI_VERSION,
    below_range=BelowRange(answer="grok 1.0.100 (87734434fd21)", minimum=MINIMUM_CLI_VERSION),
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED, options={"system_prompt": MARKER}),
        "capped": ReplayCase(outcome=Outcome.TOOL_CALL_CAP, body=GROK_TOOL_THEN_WAIT_BODY, limits=CAP, options=BASH),
        "auth error": ReplayCase(outcome=Outcome.CRASHED, body=GROK_AUTH_ERROR_BODY),
        "sub-agent": ReplayCase(outcome=Outcome.COMPLETED, body=GROK_SUBAGENT_BODY),
    },
)
SCENARIOS = conformance_scenarios(KIT)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


class TestTheTurnTheChildScripted:
    async def test_the_direct_route_reaches_the_child(self, tmp_path: Path) -> None:
        """The model, the default endpoint and the key variable grok reads, in the files the child read."""
        audit = require_audit(await _run(tmp_path, model=MODEL))
        entry = _config(audit)["model"][MODEL]
        assert _value(audit, "--model") == MODEL
        assert (entry["base_url"], entry["env_key"], entry["api_backend"]) == (
            GrokSettings.model_fields["grok_base_url"].default,
            CREDENTIAL,
            "chat_completions",
        )

    async def test_the_bedrock_route_reaches_the_child(self, tmp_path: Path) -> None:
        """The token is in the child's environment and in no file or argv token; the model is the region's profile."""
        result = await _run(
            tmp_path,
            route=BedrockRoute(region="eu-north-1", model="a-claude-model"),
            settings=Settings(aws_bearer_token_bedrock=BEDROCK_TOKEN),
            model=MODEL,
        )
        audit = require_audit(result)
        entry = _config(audit)["model"]["eu.xai.grok-4.7"]
        assert audit.env["AWS_BEARER_TOKEN_BEDROCK"] == BEDROCK_TOKEN
        assert (entry["base_url"], entry["env_key"], entry["api_backend"]) == (
            "https://bedrock-runtime.eu-north-1.amazonaws.com/openai/v1",
            "AWS_BEARER_TOKEN_BEDROCK",
            "responses",
        )
        assert _value(audit, "--model") == "eu.xai.grok-4.7"
        assert not any(BEDROCK_TOKEN in text for text in (*audit.argv, *audit.config_files.values()))

    async def test_the_child_runs_in_its_own_grok_home_with_no_updater_and_no_memory(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        assert audit.env["GROK_HOME"].startswith(f"{_home(tmp_path)}/.coder_eval/grok/")
        assert (audit.env["GROK_DISABLE_AUTOUPDATER"], audit.env["GROK_MEMORY"]) == ("1", "0")
        assert Path(_value(audit, "--prompt-file")) == Path(audit.env["GROK_HOME"]) / "prompt.md"

    async def test_the_working_directory_reaches_the_cwd_flag(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path))
        named, ran = _value(audit, "--cwd"), audit.cwd
        assert await asyncio.to_thread(Path(named).resolve) == await asyncio.to_thread(Path(ran).resolve)

    async def test_a_401_is_an_auth_error(self, tmp_path: Path) -> None:
        result = await _run(tmp_path, body=GROK_AUTH_ERROR_BODY)
        assert (result.attempt.line.outcome, result.attempt.error_kind) == (
            Outcome.CRASHED,
            ErrorCategory.AGENT_AUTH_ERROR,
        )


class TestTheRateCard:
    """The import of `coder_eval_grok.harness` above registers ``grok-4.7``; the core table has no such key."""

    MILLION = 1_000_000
    USAGE = Usage(uncached_input=MILLION, output=MILLION, cache_creation=MILLION, cache_read=MILLION)

    def test_the_openrouter_id_is_priced_through_the_provider_suffix(self) -> None:
        assert price_turn(self.USAGE, reported_usd=None, models=["x-ai/grok-4.7"]).source == "rate_card"

    def test_grok_4_7_costs_what_the_bedrock_row_costs(self) -> None:
        cost = price_turn(self.USAGE, reported_usd=None, models=[MODEL])
        assert cost.usd is not None
        assert cost == price_turn(self.USAGE, reported_usd=None, models=["xai.grok-4.7"])
