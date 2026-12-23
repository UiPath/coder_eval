"""Every ENFORCED contract row reaches the real CLI, proved on the fake child's own audit.

A probe launches `ClaudeHarness` through `coder_eval.testing.conformance`, with its real adapter in
its own process, against a generated ``claude`` and then reads the argv, the stdin and the
environment that child recorded. Asserting
the built `ClaudeAgentOptions` instead would prove only that the adapter believes its own
bookkeeping; the audit is what the process really got. `KIT` hands the probes and the turns to the
scenarios every harness suite shares, whose first is the totality gate: one probe per enforced row,
one per declared permission mode and one for the cooperative stop, no more.

``claude_settings``, ``sdk_options`` and the ``replace`` prompt are not contract rows, so they
carry their own cases rather than entries in the probe map the totality gate compares.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from conformance_body import (
    CLAUDE_BODY,
    INTERRUPT_SIGNALS,
    INTERRUPTED_EXIT,
    SESSION,
    TOOL_THEN_IGNORE_SIGINT_BODY,
    TOOL_THEN_WAIT_BODY,
)

from coder_eval.spi import Outcome, PermissionMode, RunLimits
from coder_eval.testing.conformance import (
    ADAPTER_STOP_EVENTS,
    PROMPT,
    STOP_ROW,
    STOP_SIGNAL,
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
from coder_eval_adapter.base import CHILD_PREFIX
from coder_eval_claude.adapter import argv_of, from_data
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.contract import CONTRACT, EXECUTABLE, MINIMUM_CLI_VERSION
from coder_eval_claude.harness import ClaudeHarness
from coder_eval_claude.launch import ALWAYS_DENIED, options_data


MARKER = "CONFORMANCE-MARKER-7f3a"
"""A value that could only have come from the config, so finding it proves the path."""

FAKE_VERSION = "2.1.278 (Claude Code)"
FAKE_NUMBERS = "2.1.278"
STAGED_PLUGIN = "/staged/plugins/probe-skill"
PROBE_SKILL = "probe-skill"

BUDGETS = RunnerBudgets(interrupt_seconds=0.5 if os.name != "nt" else 3.0, reap_seconds=0.5)
"""A conformance kill is measured in the test's own time, not in the production five seconds. On
Windows the adapter's interrupt is a ``taskkill`` process, which alone can take most of half a second."""

DEADLINE_DURING_THE_KILL = RunnerBudgets(turn_timeout_s=0.6, interrupt_seconds=4.0, reap_seconds=2.0)
"""A deadline short enough to fire while the stop runs on a child ignoring SIGINT: the adapter kills
that child `kill_after(4.0)` (1.5 s) after the stop, well past the deadline."""

CAP = RunLimits(max_tool_calls=1)
BASH: dict[str, Any] = {"allowed_tools": ["Bash"]}

type Probe = Callable[[Path], Awaitable[None]]


async def _run(
    tmp_path: Path,
    *,
    body: str = CLAUDE_BODY,
    version: str = FAKE_VERSION,
    staged: tuple[str, ...] = (),
    limits: RunLimits | None = None,
    budgets: RunnerBudgets = BUDGETS,
    **fields: Any,
) -> Conformance:
    """One turn of the Claude harness against a fake ``claude`` first on its PATH."""
    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=body, version=version)
    async with conformance_environment(tmp_path, task_id="plugin/claude", harness=ClaudeHarness) as environment:
        spec = conformance_spec(
            ClaudeCodeAgentConfig(type="claude-code", **fields),
            workspace_cwd=str(environment.workspace_root),
            staged_plugin_dirs=staged,
        )
        return await run_conformance(
            ClaudeHarness(), spec, env=environment, fake_dir=fake_dir, budgets=budgets, limits=limits
        )


def _value(audit: Audit, flag: str) -> str:
    """The value of ``flag`` in the argv the child recorded, in either form (``--settings`` goes as two arguments)."""
    argv = list(audit.argv)
    joined = [item.removeprefix(f"{flag}=") for item in argv if item.startswith(f"{flag}=")]
    if joined:
        return joined[0]
    assert flag in argv, f"{flag} is not in {argv}"
    return argv[argv.index(flag) + 1]


def _carries(argv: Sequence[str], flag: str) -> bool:
    """Whether ``argv`` passes ``flag``, as one ``flag=value`` token or as ``flag`` then its value."""
    return any(item == flag or item.startswith(f"{flag}=") for item in argv)


def _same_directory(left: str, right: str) -> bool:
    """One path against another through their real names: a macOS temp dir is a symlink."""
    return Path(left).resolve() == Path(right).resolve()


def _plugin_dir_flag() -> str:
    """How the SDK spells a local plugin directory, read from its own command builder."""
    config = ClaudeCodeAgentConfig(type="claude-code")
    spec = conformance_spec(config, workspace_cwd="/workspace", staged_plugin_dirs=(STAGED_PLUGIN,))
    argv = argv_of(from_data(options_data(spec), (), _no_relay), EXECUTABLE)
    (item,) = [item for item in argv if item.endswith(f"={STAGED_PLUGIN}")]
    return item.removesuffix(f"={STAGED_PLUGIN}")


async def _no_relay(name: str, arguments: Mapping[str, Any]) -> str:
    raise AssertionError(f"rendering the argv called {name} with {arguments}")


async def _probe_system_prompt(tmp_path: Path) -> None:
    """The prompt reaches the append flag, and the user turn reaches the child unchanged."""
    result = await _run(tmp_path, system_prompt=MARKER)
    audit = require_audit(result)
    assert _value(audit, "--append-system-prompt") == MARKER
    assert MARKER not in audit.stdin
    assert PROMPT in audit.stdin


async def _probe_plugin_skills(tmp_path: Path) -> None:
    """The staged directory reaches the plugin flag, and what the CLI listed is recorded."""
    result = await _run(tmp_path, staged=(STAGED_PLUGIN,))
    assert _value(require_audit(result), _plugin_dir_flag()) == STAGED_PLUGIN
    assert result.applied.skills_listed == [PROBE_SKILL]


async def _probe_allowed_tools(tmp_path: Path) -> None:
    """The list is both the offered set and the pre-approval."""
    result = await _run(tmp_path, allowed_tools=["Bash", "Read"])
    audit = require_audit(result)
    assert _value(audit, "--tools") == "Bash,Read"
    assert _value(audit, "--allowedTools").split(",")[:2] == ["Bash", "Read"]


async def _probe_disallowed_tools(tmp_path: Path) -> None:
    """The configured denials arrive, and `ToolSearch` and `Monitor` are denied whatever the config said."""
    result = await _run(tmp_path, disallowed_tools=["WebFetch"])
    assert _value(require_audit(result), "--disallowedTools").split(",") == ["WebFetch", *ALWAYS_DENIED]


def _probe_permission_mode(mode: PermissionMode) -> Probe:
    async def probe(tmp_path: Path) -> None:
        result = await _run(tmp_path, permission_mode=mode)
        assert _value(require_audit(result), "--permission-mode") == mode.value

    return probe


async def _probe_stop(tmp_path: Path) -> None:
    """The cap is enforced by the runner: a ``stop`` line, which the adapter turns into SIGINT to the CLI's group.

    The stop keeps the adapter, so the kept ``reap_done`` carries the CLI's own exit code.
    """
    result = await _run(tmp_path, body=TOOL_THEN_WAIT_BODY, limits=CAP, **BASH)
    assert_the_turn_stopped(result)
    assert [line.event for line in result.lines if hasattr(line, "event")] == list(ADAPTER_STOP_EVENTS)
    assert require_audit(result).signals == INTERRUPT_SIGNALS
    (reaped,) = [line for line in result.lines if getattr(line, "event", None) == "reap_done"]
    assert (reaped.signal, reaped.exit_code) == (STOP_SIGNAL, INTERRUPTED_EXIT)  # type: ignore[attr-defined]


async def _probe_unstaged(tmp_path: Path) -> None:
    """A run with no plugin root loads no plugin.

    The other half of the `plugin_skills` row: a run that staged nothing offers the CLI nothing,
    rather than pointing it at a directory that is not there.
    """
    result = await _run(tmp_path)
    flag = _plugin_dir_flag()
    assert not _carries(require_audit(result).argv, flag)
    assert result.applied.skills_listed == []


KIT = ConformanceKit(
    contract=CONTRACT,
    run=_run,
    harness=ClaudeHarness,
    probes={
        "system_prompt": _probe_system_prompt,
        "plugin_skills": _probe_plugin_skills,
        "allowed_tools": _probe_allowed_tools,
        "disallowed_tools": _probe_disallowed_tools,
        **{f"permission_mode={mode.value}": _probe_permission_mode(mode) for mode in PermissionMode},
        STOP_ROW: _probe_stop,
    },
    unstaged=_probe_unstaged,
    session=lambda _: SESSION,
    recorded_version=FAKE_NUMBERS,
    below_range=BelowRange(answer="1.9.0 (Claude Code)", minimum=MINIMUM_CLI_VERSION),
    replays={
        "complete": ReplayCase(outcome=Outcome.COMPLETED),
        "capped": ReplayCase(outcome=Outcome.TOOL_CALL_CAP, body=TOOL_THEN_WAIT_BODY, limits=CAP, options=BASH),
        "cap_outlived_the_deadline": ReplayCase(
            outcome=Outcome.TOOL_CALL_CAP,
            body=TOOL_THEN_IGNORE_SIGINT_BODY,
            limits=CAP,
            options={"budgets": DEADLINE_DURING_THE_KILL, **BASH},
        ),
    },
)
"""``cap_outlived_the_deadline``: the cap latches, its kill outlives the deadline, and ``attempt_ended``
names TOOL_CALL_CAP, because the kill keeps the outcome that asked for it. ``capped``: no ``result``
line arrives, so `finish` flushes the open message group, live and on replay."""
SCENARIOS = conformance_scenarios(KIT)


SIGINT_IGNORED = pytest.mark.skipif(
    os.name == "nt",
    reason="the kill outlives the deadline only while the child ignores SIGINT; on Windows the stop is a tree"
    + " kill (ADR 0027#windows-interrupt-kills-tree)",
)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(name, marks=SIGINT_IGNORED if name == "replay cap_outlived_the_deadline" else ())
        for name in sorted(SCENARIOS)
    ],
)
async def test_the_shared_scenario(name: str, tmp_path: Path) -> None:
    await SCENARIOS[name](tmp_path)


def test_the_contract_lists_the_two_claude_login_files() -> None:
    """An isolated driver copies the settings file from the host HOME, the login file only when the
    login is the agent's credential, and nothing else of ``~/.claude``."""
    assert CONTRACT.home_files == (".claude/settings.json",)
    assert CONTRACT.login_files == (".claude/.credentials.json",)


def test_the_contract_names_the_credentials_in_the_enforced_order() -> None:
    """The enforced order: a gateway token, then the OAuth token, then the API key."""
    assert CONTRACT.credential_variables == ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


class TestTheFieldsBesideTheContract:
    """`claude_settings`, `sdk_options` and the ``replace`` prompt are Claude's own, so no contract row names them."""

    async def test_a_settings_dict_reaches_the_settings_flag_as_json(self, tmp_path: Path) -> None:
        settings = {"permissions": {"deny": [f"Read({MARKER}/**)"]}}
        result = await _run(tmp_path, claude_settings=settings)
        assert json.loads(_value(require_audit(result), "--settings")) == settings

    async def test_one_allowed_tool_is_the_only_tool_offered_and_pre_approved(self, tmp_path: Path) -> None:
        audit = require_audit(await _run(tmp_path, allowed_tools=["Read"]))
        assert (_value(audit, "--tools"), _value(audit, "--allowedTools")) == ("Read", "Read")

    async def test_no_allowed_tools_passes_no_tool_set(self, tmp_path: Path) -> None:
        assert not _carries(require_audit(await _run(tmp_path)).argv, "--tools")

    async def test_an_sdk_option_reaches_its_own_flag(self, tmp_path: Path) -> None:
        result = await _run(tmp_path, sdk_options={"effort": "low"})
        assert _value(require_audit(result), "--effort") == "low"

    async def test_replace_reaches_the_child_as_the_system_prompt_flag(self, tmp_path: Path) -> None:
        """The contract names only ``append``, so ``replace`` is probed here and not in the table."""
        audit = require_audit(await _run(tmp_path, system_prompt=MARKER, system_prompt_mode="replace"))
        assert _value(audit, "--system-prompt") == MARKER
        assert not _carries(audit.argv, "--append-system-prompt")
        assert MARKER not in audit.stdin


class TestTheTurnTheChildScripted:
    async def test_the_turn_completes_and_the_model_the_cli_named_is_recorded(self, tmp_path: Path) -> None:
        result = await _run(tmp_path, model="fake-haiku")
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert result.applied.model == "fake-haiku"
        assert result.applied.mcp_tools == ["mcp__fake__ping"]

    async def test_the_runner_records_the_adapter_and_the_adapter_names_the_cli(self, tmp_path: Path) -> None:
        """`process_spawned` is the adapter's; the CLI's pid is a stored stderr line."""
        result = await _run(tmp_path)
        spawned = [line for line in result.lines if getattr(line, "event", None) == "process_spawned"]
        assert [line.owner for line in spawned] == ["runner"]  # type: ignore[attr-defined]
        children = [line for line in result.lines if getattr(line, "line", "").startswith(CHILD_PREFIX)]
        assert len(children) == 1
        assert spawned[0].pid != int(children[0].line.split()[-1])  # type: ignore[attr-defined]

    async def test_the_cwd_and_the_entrypoint_marker_are_what_the_launch_asked_for(self, tmp_path: Path) -> None:
        result = await _run(tmp_path)
        audit = require_audit(result)
        assert _same_directory(audit.cwd, audit.env["PWD"])
        assert audit.env["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"
