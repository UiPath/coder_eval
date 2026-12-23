"""`launch_spec` and `requested_of`: what the plan and the build hand one attempt."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any, Literal

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.protocol import DOCKER_HOST_ALIAS
from coder_eval.harness.launch import (
    AdapterLaunch,
    CliLaunch,
    FollowedFile,
    LaunchSpec,
    credentials_line,
    first_credential,
    home_copies,
    inherited_credentials,
    launch_spec,
    overlay,
    requested_of,
)
from coder_eval.harness.protocol import InProcessTool
from coder_eval.kernel.cost_tag import COST_HEADER, CostTag
from coder_eval.kernel.llm.transport import ToolSpec
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.criteria.trajectory import CommandExecutedCriterion
from coder_eval.schema.inputs.enums import PermissionMode, PreservationMode
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.routing import ApiRoute, BedrockRoute, DirectRoute, LiteLLMRoute
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.extension import HarnessRef
from coder_eval.schema.records.plan import Routes, StagedPlugins, TaskPlan
from coder_eval.schema.settings import Settings
from coder_eval_adapter.base import CREDENTIALS
from tests.unit.harness.fake_harness import fake_contract


CRITERIA = [CommandExecutedCriterion(description="ran ls", command_pattern="ls")]
KEY = ReplicateKey(variant_id="default", task_id="smoke", replicate=0)


async def _answer(arguments: Mapping[str, Any]) -> str:
    del arguments
    return ""


TOOL = InProcessTool(ToolSpec(name="verdict", description="d", input_schema={}), _answer)


def _build(**overrides: object) -> WorkspaceBuild:
    build = WorkspaceBuild(
        root=PurePosixPath("/work"),
        scratch=PurePosixPath("/scratch"),
        ignore=frozenset(),
        path_prepend=["/scratch/recorder"],
        home="/scratch/home",
        plugin_root="/scratch/plugins",
    )
    for name, value in overrides.items():
        setattr(build, name, value)
    return build


def _plan(
    *,
    staged: StagedPlugins | None = None,
    agent: dict[str, object] | None = None,
    sandbox: SandboxConfig | None = None,
    routes: Routes | None = None,
) -> TaskPlan:
    task = TaskDefinition(
        task_id="smoke",
        description="d",
        initial_prompt="hi",
        agent=agent if agent is not None else {"type": "claude-code"},
        success_criteria=CRITERIA,
        sandbox=sandbox or SandboxConfig(),
    )
    return TaskPlan(
        key=KEY,
        task=task,
        harness=HarnessRef(kind="claude-code", version="2.1.0"),
        routes=routes or Routes(),
        staged_plugins=staged,
        preservation=PreservationMode.NONE,
    )


class TestLaunchSpec:
    def test_it_reads_the_workspace_the_build_produced(self) -> None:
        spec = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none")
        assert (spec.workspace_cwd, spec.home, spec.path_prepend) == ("/work", "/scratch/home", ("/scratch/recorder",))

    def test_it_carries_the_prompt_the_session_and_the_isolation(self) -> None:
        spec = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="container", session="s-1")
        assert (spec.prompt, spec.session, spec.isolation) == ("go", "s-1", "container")

    def test_it_carries_the_login_shell_home_the_build_wrote(self) -> None:
        built = _build(login_shell_home="/scratch/login-shell")
        spec = launch_spec(_plan(), built, prompt="go", settings=Settings(), isolation="none")
        assert spec.login_shell_home == "/scratch/login-shell"
        assert (
            launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none").login_shell_home is None
        )

    def test_no_home_and_no_plugin_root_leave_both_empty(self) -> None:
        spec = launch_spec(
            _plan(), _build(home=None, plugin_root=None), prompt="go", settings=Settings(), isolation="none"
        )
        assert (spec.home, spec.staged_plugin_dirs) == (None, ())

    def test_a_spec_built_by_hand_has_the_four_neutral_defaults(self) -> None:
        config = parse_agent_config(type="claude-code")
        spec = LaunchSpec(prompt="go", config=config, settings=Settings(), workspace_cwd="/w", home=None)
        assert (spec.route, spec.staged_plugin_dirs, spec.session, spec.isolation) == (None, (), None, "none")

    def test_a_spec_built_by_hand_is_no_dialog_turn(self) -> None:
        config = parse_agent_config(type="claude-code")
        assert not LaunchSpec(prompt="go", config=config, settings=Settings(), workspace_cwd="/w", home=None).dialog

    def test_it_carries_whether_a_simulated_user_drives_the_turn(self) -> None:
        spec = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none", dialog=True)
        assert spec.dialog
        assert not launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none").dialog

    def test_a_path_under_home_is_refused_when_the_build_recorded_none(self) -> None:
        config = parse_agent_config(type="claude-code")
        spec = LaunchSpec(prompt="go", config=config, settings=Settings(), workspace_cwd="/w", home="/h")
        assert spec.under_home(".pi/agent") == "/h/.pi/agent"
        refused = LaunchSpec(prompt="go", config=config, settings=Settings(), workspace_cwd="/w", home=None)
        pinned = r"^the build recorded no agent HOME, and this harness keeps its files under it$"
        with pytest.raises(ValueError, match=pinned):
            refused.under_home(".pi/agent")

    def test_it_carries_the_agent_route_of_the_plan(self) -> None:
        route = LiteLLMRoute(model="gpt-x")
        spec = launch_spec(
            _plan(routes=Routes(agent=route)), _build(), prompt="go", settings=Settings(), isolation="none"
        )
        assert spec.route == route

    def test_a_plan_entry_that_never_resolved_is_refused(self) -> None:
        broken = TaskPlan(
            key=KEY,
            load_error="the file was unreadable",
            harness=HarnessRef(kind="claude-code"),
            preservation=PreservationMode.NONE,
        )
        with pytest.raises(ValueError, match="no resolved agent config"):
            launch_spec(broken, _build(), prompt="go", settings=Settings(), isolation="none")

    def test_an_in_process_tool_is_runtime_only_and_defaults_to_empty(self) -> None:
        plain = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none")
        carried = launch_spec(
            _plan(), _build(), prompt="go", settings=Settings(), isolation="none", in_process_tools=[TOOL]
        )
        assert plain.in_process_tools == ()
        assert carried.in_process_tools == (TOOL,)

    def test_a_cost_tag_rides_the_spec_and_the_first_attempt_is_one(self) -> None:
        tag = CostTag(run_id="r1", key=KEY, nonce="abc", turn=1, attempt=1)
        spec = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none", cost_tag=tag)
        plain = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none")
        assert (spec.cost_tag, spec.attempt) == (tag, 1)
        assert plain.cost_tag is None

    def test_the_header_of_a_tag_is_the_cost_header_and_its_grammar(self) -> None:
        tag = CostTag(run_id="r1", key=KEY, nonce="abc", turn=2, attempt=3)
        assert tag.header() == (COST_HEADER, "run=r1;key=default/smoke/0;nonce=abc;turn=2;attempt=3")

    def test_the_header_refuses_a_delimiter_in_an_identifier(self) -> None:
        with pytest.raises(ValueError, match="cannot hold"):
            CostTag(run_id="r;1", key=KEY, nonce="abc", turn=1, attempt=1).header()


def _docker(network: Literal["bridge", "none", "host"] = "bridge") -> SandboxConfig:
    return SandboxConfig(driver="docker", docker=DockerDriverConfig(image="img", network=network))


class TestTheAgentSettings:
    """The agent reads the proxy from inside its environment."""

    def test_a_docker_agent_on_a_bridge_gets_the_loopback_proxy_through_the_host_alias(self) -> None:
        settings = Settings(litellm_base_url="http://localhost:4000")
        spec = launch_spec(_plan(sandbox=_docker()), _build(), prompt="go", settings=settings, isolation="container")
        assert spec.settings.litellm_base_url == f"http://{DOCKER_HOST_ALIAS}:4000"
        assert settings.litellm_base_url == "http://localhost:4000", "the host keeps its own URL"

    def test_a_host_networked_docker_agent_keeps_the_url(self) -> None:
        settings = Settings(litellm_base_url="http://localhost:4000")
        plan = _plan(sandbox=_docker("host"))
        spec = launch_spec(plan, _build(), prompt="go", settings=settings, isolation="container")
        assert spec.settings is settings

    def test_a_tempdir_agent_gets_the_same_settings(self) -> None:
        settings = Settings(litellm_base_url="http://localhost:4000")
        assert launch_spec(_plan(), _build(), prompt="go", settings=settings, isolation="none").settings is settings

    def test_a_docker_agent_without_a_proxy_gets_the_same_settings(self) -> None:
        settings = Settings(litellm_base_url=None)
        plan = _plan(sandbox=_docker())
        assert launch_spec(plan, _build(), prompt="go", settings=settings, isolation="container").settings is settings


class TestTheWithheldCredentials:
    """A withheld name is blanked last, in `overlay`, never removed."""

    def test_a_withheld_name_travels_on_the_spec_and_is_blank_in_the_overlay(self) -> None:
        built = _build(env_overlay={"KEEP": "1"})
        spec = launch_spec(_plan(), built, prompt="go", settings=Settings(), isolation="none", withheld=("X",))
        assert spec.withheld == ("X",)
        assert spec.env_overlay == built.env_overlay
        assert overlay(spec, {}) == {"HOME": "/scratch/home", "KEEP": "1", "X": ""}

    def test_a_withheld_name_the_build_sets_is_blanked(self) -> None:
        built = _build(env_overlay={"X": "from-a-step"})
        spec = launch_spec(_plan(), built, prompt="go", settings=Settings(), isolation="none", withheld=("X",))
        assert overlay(spec, {})["X"] == ""

    def test_a_withheld_name_the_launch_sets_is_blanked(self) -> None:
        spec = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none", withheld=("X",))
        merged = overlay(spec, {"X": "from-the-harness", "KEEP": "1"})
        assert merged["X"] == ""
        assert merged["KEEP"] == "1"

    def test_nothing_withheld_is_the_home_the_build_then_the_launch(self) -> None:
        built = _build(env_overlay={"KEEP": "1", "BOTH": "build"}, home="/home/agent")
        spec = launch_spec(_plan(), built, prompt="go", settings=Settings(), isolation="none")
        assert spec.withheld == ()
        assert overlay(spec, {"BOTH": "launch"}) == {"HOME": "/home/agent", "KEEP": "1", "BOTH": "launch"}

    def test_an_adapter_launchs_repr_holds_no_credential_value(self) -> None:
        text = repr(AdapterLaunch(request={}, env={"FAKE_API_KEY": "s3cr3t", "PLAIN": "1"}, credentials={"T": "held"}))
        assert "s3cr3t" not in text
        assert "held" not in text
        assert "'PLAIN': '1'" in text

    def test_a_cli_launchs_repr_holds_no_credential_value(self) -> None:
        text = repr(CliLaunch(argv=("x",), env={"FAKE_API_KEY": "s3cr3t", "PLAIN": "1"}, credentials={"T": "held"}))
        assert "s3cr3t" not in text
        assert "held" not in text
        assert "'PLAIN': '1'" in text

    def test_a_cli_launchs_repr_names_its_followed_files_and_still_masks_credentials(self) -> None:
        followed = FollowedFile("journal", "/h/sessions/*/log/journal.jsonl")
        text = repr(
            CliLaunch(argv=("x",), env={"FAKE_API_KEY": "s3cr3t"}, credentials={"T": "held"}, follow=(followed,))
        )
        assert f"follow={(followed,)!r}" in text
        assert "s3cr3t" not in text
        assert "held" not in text

    def test_the_credentials_line_is_the_adapters_message_shape(self) -> None:
        line = credentials_line({"A": 'x"\ny'})
        assert json.loads(line) == {"type": CREDENTIALS, "values": {"A": 'x"\ny'}}
        assert line.endswith(b"\n")
        assert line.count(b"\n") == 1


class TestTheAgentsCredential:
    """`inherited_credentials` picks the names; `LaunchSpec.credentials` carries the agent's value, masked."""

    NAMES = ("FAKE_PRIMARY_KEY", "FAKE_SECONDARY_TOKEN")

    @pytest.mark.parametrize("route", [DirectRoute(), None], ids=["direct", "no-route"])
    def test_a_direct_or_absent_route_gives_the_set_names_in_declared_order(self, route: ApiRoute | None) -> None:
        environ = {"FAKE_SECONDARY_TOKEN": "b", "FAKE_PRIMARY_KEY": "a", "OTHER_KEY": "c"}
        assert inherited_credentials(self.NAMES, route, environ) == self.NAMES

    def test_an_empty_value_is_unset(self) -> None:
        environ = {"FAKE_PRIMARY_KEY": "", "FAKE_SECONDARY_TOKEN": "b"}
        assert inherited_credentials(self.NAMES, None, environ) == ("FAKE_SECONDARY_TOKEN",)

    def test_no_name_with_a_value_gives_nothing(self) -> None:
        assert inherited_credentials(self.NAMES, DirectRoute(), {"FAKE_PRIMARY_KEY": "", "PATH": "/bin"}) == ()

    @pytest.mark.parametrize(
        "route", [BedrockRoute(region="us-east-1"), LiteLLMRoute(model="gpt-x")], ids=["bedrock", "litellm"]
    )
    def test_a_gateway_route_gives_nothing(self, route: ApiRoute) -> None:
        assert inherited_credentials(self.NAMES, route, {"FAKE_PRIMARY_KEY": "a"}) == ()

    def test_the_spec_carries_the_credential_and_its_repr_holds_no_value(self) -> None:
        spec = launch_spec(
            _plan(), _build(), prompt="go", settings=Settings(), isolation="none", credentials={"FAKE_KEY": "s3cr3t"}
        )
        assert spec.credentials == {"FAKE_KEY": "s3cr3t"}
        assert "s3cr3t" not in repr(spec)

    def test_a_spec_without_credentials_carries_none(self) -> None:
        assert launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none").credentials == {}


SETTINGS_FILE = ".x/settings"
LOGIN_FILE = ".x/login"
KEYED = fake_contract(credential_variables=("X_KEY",)).model_copy(
    update={"home_files": (SETTINGS_FILE,), "login_files": (LOGIN_FILE,)}
)
KEYLESS = KEYED.model_copy(update={"credential_variables": ()})
BOTH = (SETTINGS_FILE, LOGIN_FILE)


class TestTheHomeCopies:
    """The login files travel only when the launch's own credential is the host's login."""

    @pytest.mark.parametrize(
        ("contract", "route", "environ", "no_mount", "expected"),
        [
            (KEYED, DirectRoute(), {}, False, BOTH),
            (KEYED, DirectRoute(), {"X_KEY": "k"}, False, (SETTINGS_FILE,)),
            (KEYED, DirectRoute(), {"X_KEY": ""}, False, BOTH),
            (KEYED, None, {}, False, BOTH),
            (KEYED, BedrockRoute(region="us-east-1"), {}, False, (SETTINGS_FILE,)),
            (KEYED, DirectRoute(), {}, True, ()),
            (KEYLESS, DirectRoute(), {}, False, BOTH),
        ],
        ids=["no-key", "key-set", "blank-key", "no-route", "bedrock", "opt-out", "no-declared-variable"],
    )
    def test_the_login_files_travel_only_with_the_login(
        self,
        contract: HarnessContract,
        route: ApiRoute | None,
        environ: dict[str, str],
        no_mount: bool,
        expected: tuple[str, ...],
    ) -> None:
        credentials = first_credential(contract.credential_variables, route, environ)
        assert home_copies(contract, route, credentials, no_mount=no_mount) == expected


class TestThePluginPaths:
    """The build decides them: staged copies under docker, the sources under tempdir."""

    def test_the_spec_carries_the_plugin_dirs_and_the_skill_roots_the_build_recorded(self) -> None:
        built = _build(plugin_dirs=("/host/a/my-plugin",), skill_roots=("/host/a/my-plugin/skills",))
        spec = launch_spec(_plan(), built, prompt="go", settings=Settings(), isolation="none")
        assert (spec.staged_plugin_dirs, spec.skill_roots) == (("/host/a/my-plugin",), ("/host/a/my-plugin/skills",))

    def test_a_build_that_offers_no_plugin_offers_nothing(self) -> None:
        spec = launch_spec(_plan(), _build(), prompt="go", settings=Settings(), isolation="none")
        assert (spec.staged_plugin_dirs, spec.skill_roots) == ((), ())


class TestTheFollowedFile:
    """A followed file names a stream and an absolute ``/``-joined path whose pattern starts below ``/``."""

    @pytest.mark.parametrize(
        ("stream", "path"),
        [
            ("journal", "/h/log/journal.jsonl"),
            ("journal", "/h/sessions/*/log/journal.jsonl"),
            ("events_2", "/h/**/x.jsonl"),
            ("journal", "C:\\Users\\x/sessions/*/log/journal.jsonl"),
        ],
        ids=["fixed", "glob", "double-star", "windows-root"],
    )
    def test_a_valid_entry_is_kept_as_given(self, stream: str, path: str) -> None:
        assert (FollowedFile(stream, path).stream, FollowedFile(stream, path).path) == (stream, path)

    @pytest.mark.parametrize(
        ("stream", "path", "message"),
        [
            ("Journal", "/h/j.jsonl", "the stream name 'Journal' does not match ^[a-z][a-z0-9_]*$"),
            ("a-b", "/h/j.jsonl", "the stream name 'a-b' does not match ^[a-z][a-z0-9_]*$"),
            ("", "/h/j.jsonl", "the stream name '' does not match ^[a-z][a-z0-9_]*$"),
            ("journal", "", "the followed path '' does not start with an absolute folder"),
            ("journal", "*.jsonl", "the followed path '*.jsonl' does not start with an absolute folder"),
            ("journal", "/*/x", "the followed path '/*/x' does not start with an absolute folder"),
            ("journal", "./*.jsonl", "the followed path './*.jsonl' does not start with an absolute folder"),
            ("journal", "sessions/*/x", "the followed path 'sessions/*/x' does not start with an absolute folder"),
            ("journal", "j.jsonl", "the followed path 'j.jsonl' does not start with an absolute folder"),
            ("journal", "//*/x", "the followed path '//*/x' starts its pattern at /, so each poll walks every file"),
        ],
        ids=[
            "upper-case",
            "dash",
            "empty-stream",
            "empty-path",
            "glob-first",
            "glob-under-empty-root",
            "dot-relative",
            "relative-glob",
            "relative-file",
            "glob-under-slash",
        ],
    )
    def test_a_bad_entry_is_refused(self, stream: str, path: str, message: str) -> None:
        with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
            FollowedFile(stream, path)

    @pytest.mark.parametrize(
        ("path", "split"),
        [
            ("/h/sessions/*/log/journal.jsonl", ("/h/sessions", "*/log/journal.jsonl")),
            ("/h/**/x.jsonl", ("/h", "**/x.jsonl")),
            ("/h/log/journal.jsonl", ("/h/log/journal.jsonl", None)),
        ],
        ids=["glob", "double-star", "no-glob"],
    )
    def test_the_split_is_the_root_then_the_pattern(self, path: str, split: tuple[str, str | None]) -> None:
        assert FollowedFile("journal", path).split() == split

    def test_a_cli_launch_follows_nothing_by_default(self) -> None:
        assert CliLaunch(argv=("x",)).follow == ()


class TestRequestedOf:
    def test_it_records_the_mode_and_the_tools_the_plan_asked_for(self) -> None:
        plan = _plan(
            agent={
                "type": "claude-code",
                "permission_mode": "plan",
                "allowed_tools": ["Bash"],
                "disallowed_tools": ["Write"],
            }
        )
        assert plan.task is not None
        assert plan.task.agent is not None
        requested = requested_of(plan.task.agent, None, model=None)
        assert requested.permission_mode is PermissionMode.PLAN
        assert (requested.allowed_tools, requested.disallowed_tools) == (["Bash"], ["Write"])

    def test_the_model_is_the_one_the_launch_pins_not_the_configs(self) -> None:
        plan = _plan(agent={"type": "claude-code", "model": "a"})
        assert plan.task is not None
        assert plan.task.agent is not None
        assert requested_of(plan.task.agent, None, model="b").model == "b"

    def test_the_skills_come_from_what_the_plan_staged(self) -> None:
        plan = _plan()
        assert plan.task is not None
        assert plan.task.agent is not None
        staged = StagedPlugins(sources=["/host/a"], skills_offered=["alpha", "beta"])
        assert requested_of(plan.task.agent, staged, model=None).skills_offered == ["alpha", "beta"]

    def test_no_staged_plugins_is_unmeasured_rather_than_an_empty_list(self) -> None:
        plan = _plan()
        assert plan.task is not None
        assert plan.task.agent is not None
        assert requested_of(plan.task.agent, None, model=None).skills_offered is None

    @pytest.mark.parametrize(
        ("kind", "expected"), [("pi", PermissionMode.BYPASS_PERMISSIONS), ("codex", None)], ids=["pi", "codex"]
    )
    def test_an_unset_mode_records_the_kind_default(self, kind: str, expected: PermissionMode | None) -> None:
        plan = _plan(agent={"type": kind})
        assert plan.task is not None
        assert plan.task.agent is not None
        assert requested_of(plan.task.agent, None, model=None).permission_mode is expected
