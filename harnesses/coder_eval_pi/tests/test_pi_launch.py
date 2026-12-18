"""`build_launch`: the argv one Pi turn runs as, and the tool flags the uniform fields become.

It tests the argv over `build_launch(spec)`, the tool flags and the session continuity. The
reader's line limit and the DEVNULL stdin are the runner's contract, and
`tests/unit/harness/test_runner_fake_cli.py` covers them. The session directory lives inside the
environment and goes with it (arch#opencode-and-pi), so no `stop()` removes it here.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from coder_eval.spi import BaseAgentConfig, CliLaunch, LaunchSpec, PermissionMode, PreflightProblem, Settings
from coder_eval_pi.config import PiAgentConfig
from coder_eval_pi.contract import DEFAULT_TOOLS, SESSION_SUBDIR
from coder_eval_pi.harness import SKILLS_DENIED, SKILLS_PLAN_DENIED, SKILLS_UNREADABLE, PiHarness
from coder_eval_pi.launch import active_tools, build_launch, tool_flags


SESSION = "coder-eval-000000000000"
"""A minted id every case can pass, so nothing here depends on a fresh uuid."""

HOME = "/home/agent"
PLUGIN_ROOT = "/scratch/plugins"
"""The two paths a case asserts about, named here rather than read off a shared fixture."""


def _argv(spec: LaunchSpec) -> list[str]:
    launch = build_launch(spec, session_id=SESSION)
    assert isinstance(launch, CliLaunch)
    return list(launch.argv)


def _value(argv: list[str], flag: str) -> str:
    assert flag in argv, f"{flag} is not in {argv}"
    return argv[argv.index(flag) + 1]


def _flags(**fields: object) -> list[str]:
    return tool_flags(PiAgentConfig(type="pi", **fields))


PLUGINS = [{"type": "local", "path": PLUGIN_ROOT}]
"""One staged skills source, enough to turn the staged-skills gate on."""

TOOL_CASES: list[tuple[dict[str, object], frozenset[str]]] = [
    ({}, DEFAULT_TOOLS),
    ({"allowed_tools": []}, DEFAULT_TOOLS),
    ({"allowed_tools": ["Read"]}, frozenset({"read"})),
    ({"allowed_tools": ["Grep"]}, frozenset({"grep"})),
    ({"allowed_tools": ["Skill"]}, frozenset()),
    ({"allowed_tools": ["Bash", "Read"], "disallowed_tools": ["Bash"]}, frozenset({"read"})),
    ({"disallowed_tools": ["Read", "Bash"]}, frozenset({"edit", "write"})),
    ({"disallowed_tools": ["Grep"]}, DEFAULT_TOOLS),
    ({"permission_mode": PermissionMode.PLAN}, frozenset({"read"})),
    ({"allowed_tools": ["Bash", "Grep"], "permission_mode": PermissionMode.PLAN}, frozenset({"grep"})),
]
"""Uniform tool fields -> the native tools Pi runs with (Pi 0.87.1, ``dist/core/sdk.js:140-145``)."""


def _preflight(**fields: object) -> list[PreflightProblem]:
    return PiHarness.preflight(PiAgentConfig(type="pi", **fields), Settings(), None)


class TestArgvConstruction:
    def test_the_base_flags_and_the_session(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(home=HOME, model="openrouter/moonshotai/kimi-k3"))
        assert argv[:6] == ["pi", "-p", "--mode", "json", "--no-context-files", "--no-approve"]
        assert _value(argv, "--model") == "openrouter/moonshotai/kimi-k3"
        assert _value(argv, "--thinking") == "medium"
        assert _value(argv, "--session-dir") == f"{HOME}/{SESSION_SUBDIR}"
        assert _value(argv, "--session-id") == SESSION
        assert "--no-session" not in argv

    def test_the_prompt_is_one_argv_element_after_a_dash_dash(self, spec: Callable[..., LaunchSpec]) -> None:
        """Shell safety: the prompt is never interpolated into a shell string."""
        argv = _argv(spec(prompt="rm -rf / ; echo $(whoami)"))
        assert argv[-2:] == ["--", "rm -rf / ; echo $(whoami)"]

    def test_the_tool_flags_and_the_system_prompt_are_forwarded(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(allowed_tools=["Read", "Bash"], system_prompt="be terse"))
        assert _value(argv, "--tools") == "bash,read"
        assert argv.index("--tools") > argv.index("--thinking")
        assert _value(argv, "--append-system-prompt") == "be terse"

    def test_each_skill_root_becomes_one_skill_flag_in_order(self, spec: Callable[..., LaunchSpec]) -> None:
        argv = _argv(spec(skill_roots=(f"{PLUGIN_ROOT}/skills", "/src/bare"), home=HOME))
        assert [argv[i + 1] for i, flag in enumerate(argv) if flag == "--skill"] == [
            f"{PLUGIN_ROOT}/skills",
            "/src/bare",
        ]

    def test_nothing_staged_means_no_skill_flag(self, spec: Callable[..., LaunchSpec]) -> None:
        assert "--skill" not in _argv(spec())

    def test_a_build_with_no_home_is_refused_by_name(self, spec: Callable[..., LaunchSpec]) -> None:
        """The session directory has nowhere to go, and the runner records an agent_config_error crash."""
        with pytest.raises(ValueError, match="no agent HOME"):
            _argv(spec(home=None))

    def test_another_kinds_config_is_refused(self, spec: Callable[..., LaunchSpec]) -> None:
        with pytest.raises(TypeError, match="takes PiAgentConfig"):
            _argv(spec(config=BaseAgentConfig(type="not-pi")))


class TestToolFlags:
    def test_an_allowlist_maps_canonical_names_to_pi_tools(self) -> None:
        assert _flags(allowed_tools=["Bash", "Read"]) == ["--tools", "bash,read"]

    def test_a_denylist_expands_to_every_equivalent(self) -> None:
        assert _flags(disallowed_tools=["Edit"]) == ["--exclude-tools", "edit,multiedit,patch"]

    def test_plan_denies_write_edit_and_bash(self) -> None:
        assert _flags(permission_mode=PermissionMode.PLAN) == ["--exclude-tools", "bash,edit,multiedit,patch,write"]

    def test_an_allowlist_with_no_pi_equivalent_disables_every_tool(self) -> None:
        assert _flags(allowed_tools=["Skill"]) == ["--no-tools"]

    def test_a_deny_wins_over_an_allow_without_a_separate_exclude(self) -> None:
        assert _flags(allowed_tools=["Bash", "Read"], disallowed_tools=["Bash"]) == ["--tools", "read"]

    def test_plan_wins_over_an_allowed_bash(self) -> None:
        assert _flags(allowed_tools=["Bash", "Read"], permission_mode=PermissionMode.PLAN) == ["--tools", "read"]

    def test_no_fields_emit_no_flags(self) -> None:
        assert _flags() == []

    def test_an_empty_allowlist_restricts_nothing(self) -> None:
        assert _flags(allowed_tools=[]) == []

    def test_the_tool_map_covers_the_canonical_vocabulary(self) -> None:
        names = PiHarness.tool_names
        assert names is not None
        assert names.names["Edit"] == ("edit", "multiedit", "patch")
        assert names.names["Skill"] == ()


class TestActiveTools:
    @pytest.mark.parametrize(("fields", "expected"), TOOL_CASES)
    def test_the_native_set_pi_runs_with(self, fields: dict[str, object], expected: frozenset[str]) -> None:
        assert active_tools(PiAgentConfig(type="pi", **fields)) == expected

    @pytest.mark.parametrize(("fields", "expected"), TOOL_CASES)
    def test_the_argv_starts_pi_with_the_same_set(self, fields: dict[str, object], expected: frozenset[str]) -> None:
        """Pi's own arithmetic over the flags lands on the set the staged-skills gate checks."""
        match _flags(**fields):
            case ["--tools", names]:
                started = frozenset(names.split(","))
            case ["--no-tools"]:
                started = frozenset()
            case ["--exclude-tools", names]:
                started = DEFAULT_TOOLS - set(names.split(","))
            case []:
                started = DEFAULT_TOOLS
            case other:
                pytest.fail(f"unexpected tool flags {other}")
        assert started == expected


class TestTheStagedSkillsGate:
    @pytest.mark.parametrize(
        ("fields", "refused"),
        [
            ({"allowed_tools": ["Grep"]}, PreflightProblem(SKILLS_UNREADABLE, path="agent.allowed_tools")),
            ({"allowed_tools": ["Skill"]}, PreflightProblem(SKILLS_UNREADABLE, path="agent.allowed_tools")),
            ({"disallowed_tools": ["Read", "Bash"]}, PreflightProblem(SKILLS_DENIED, path="agent.disallowed_tools")),
            (
                {"allowed_tools": ["Bash", "Read"], "disallowed_tools": ["Read", "Bash"]},
                PreflightProblem(SKILLS_DENIED, path="agent.disallowed_tools"),
            ),
            (
                {"disallowed_tools": ["Read"], "permission_mode": PermissionMode.PLAN},
                PreflightProblem(SKILLS_DENIED, path="agent.disallowed_tools"),
            ),
            (
                {"allowed_tools": ["Bash", "Grep"], "permission_mode": PermissionMode.PLAN},
                PreflightProblem(SKILLS_PLAN_DENIED, path="agent.permission_mode"),
            ),
        ],
        ids=["grep-only", "no-native-equivalent", "deny-list", "deny-list-over-allowlist", "deny-and-plan", "plan"],
    )
    def test_skills_with_neither_read_nor_bash_are_refused_at_the_cause(
        self, fields: dict[str, object], refused: PreflightProblem
    ) -> None:
        assert _preflight(plugins=PLUGINS, **fields) == [refused]

    @pytest.mark.parametrize(
        "fields",
        [
            {},
            {"allowed_tools": ["Read"]},
            {"allowed_tools": ["Bash"]},
            {"disallowed_tools": ["Read"]},
            {"permission_mode": PermissionMode.PLAN},
        ],
    )
    def test_skills_with_read_or_bash_are_accepted(self, fields: dict[str, object]) -> None:
        assert _preflight(plugins=PLUGINS, **fields) == []

    @pytest.mark.parametrize("plugins", [None, []])
    def test_no_staged_skill_is_never_refused(self, plugins: list[object] | None) -> None:
        assert _preflight(plugins=plugins, allowed_tools=["Grep"]) == []

    @pytest.mark.parametrize(
        ("message", "field"),
        [
            (SKILLS_UNREADABLE, "agent.allowed_tools"),
            (SKILLS_DENIED, "agent.disallowed_tools"),
            (SKILLS_PLAN_DENIED, "agent.allowed_tools"),
        ],
    )
    def test_the_message_names_both_fixes(self, message: str, field: str) -> None:
        assert field in message
        assert "agent.plugins" in message

    def test_another_kinds_config_is_not_checked(self) -> None:
        assert PiHarness.preflight(BaseAgentConfig(type="not-pi"), Settings(), None) == []


class TestSessionContinuity:
    def test_successive_launches_of_one_harness_reuse_the_id(self, spec: Callable[..., LaunchSpec]) -> None:
        """Multi-turn stitching: both invocations carry the same id and the same directory."""
        harness = PiHarness()
        first, second = harness.launch(spec()), harness.launch(spec(session="an-id-the-cli-reported"))
        assert isinstance(first, CliLaunch)
        assert isinstance(second, CliLaunch)
        assert _value(list(first.argv), "--session-id") == _value(list(second.argv), "--session-id")
        assert _value(list(first.argv), "--session-dir") == _value(list(second.argv), "--session-dir")

    def test_two_harnesses_mint_two_ids(self, spec: Callable[..., LaunchSpec]) -> None:
        """One instance per replicate, so two replicates must not share a session file."""
        launches = [PiHarness().launch(spec()) for _ in range(2)]
        ids = {_value(list(launch.argv), "--session-id") for launch in launches if isinstance(launch, CliLaunch)}
        assert len(ids) == 2
        assert all(one.startswith("coder-eval-") for one in ids)


class TestTheHalvesTheRunnerOwns:
    def test_preflight_refuses_nothing_else(self) -> None:
        """The CLI owns its own provider configuration, so a route is nothing to check."""
        assert PiHarness.preflight(PiAgentConfig(type="pi"), Settings(), None) == []


def test_a_launch_uploads_nothing(spec: Callable[..., LaunchSpec]) -> None:
    """Pi creates its own session directory, so nothing travels as a config file."""
    launch = build_launch(spec(system_prompt="be terse"), session_id=SESSION)
    assert isinstance(launch, CliLaunch)
    assert launch.config_files == ()
    assert launch.env == {}
    assert launch.stdin is None
