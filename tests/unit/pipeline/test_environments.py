"""`env_spec` and `environment_for`: the `EnvSpec` a plan entry gives, the task timeout it carries to
docker, and the run's skill trees it carries only for a task that stages plugins (ADR 0010)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from coder_eval.env.protocol import BuildError
from coder_eval.harness.registry import harness_home_names
from coder_eval.pipeline.environments import (
    GradeRefusedError,
    agent_credentials,
    check_image_digest,
    env_spec,
    environment_for,
    launch_credentials,
    withheld_credentials,
)
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.routing import BedrockRoute
from coder_eval.schema.inputs.sandbox import DockerDriverConfig
from coder_eval.schema.records.plan import Routes, StagedPlugins, TaskPlan
from tests.unit.pipeline.conftest import compile_fake, fake_task


pytestmark = pytest.mark.usefixtures("fake_kind")


def _entry(tmp_path: Path, **fields: object) -> TaskPlan:
    return compile_fake([fake_task(tmp_path / "tasks", **fields)]).tasks[0]


def _with_limits(entry: TaskPlan, run_limits: object) -> TaskPlan:
    assert entry.task is not None
    return entry.model_copy(update={"task": entry.task.model_copy(update={"run_limits": run_limits})})


def _timeout(entry: TaskPlan, tmp_path: Path) -> int | None:
    spec = env_spec(entry, environ={}, workspace=tmp_path / "ws", preservation=PreservationMode.MOVE_ON_WRITE)
    return spec.task_timeout_seconds


def test_the_task_timeout_reaches_the_spec(tmp_path: Path) -> None:
    assert _timeout(_entry(tmp_path, run_limits={"task_timeout": 900}), tmp_path) == 900


def test_a_task_without_run_limits_gives_no_timeout(tmp_path: Path) -> None:
    assert _timeout(_with_limits(_entry(tmp_path), None), tmp_path) is None


def test_run_limits_without_a_task_timeout_gives_no_timeout(tmp_path: Path) -> None:
    entry = _entry(tmp_path)
    assert entry.task is not None
    assert entry.task.run_limits is not None
    unbounded = _with_limits(entry, entry.task.run_limits.model_copy(update={"task_timeout": None}))
    assert _timeout(unbounded, tmp_path) is None


def test_an_unresolved_entry_is_refused(tmp_path: Path) -> None:
    entry = _entry(tmp_path).model_copy(update={"task": None, "load_error": "broken"})
    with pytest.raises(BuildError, match="did not resolve"):
        _timeout(entry, tmp_path)


def _trees_on_the_spec(entry: TaskPlan, tmp_path: Path) -> Path | None:
    env = environment_for(
        entry,
        environ={},
        workspace=tmp_path / "ws",
        preservation=PreservationMode.MOVE_ON_WRITE,
        skill_trees=tmp_path / "trees",
    )
    return env.spec.skill_trees


def test_the_vendor_dir_reaches_the_spec(tmp_path: Path) -> None:
    env = environment_for(
        _entry(tmp_path),
        environ={},
        workspace=tmp_path / "ws",
        preservation=PreservationMode.MOVE_ON_WRITE,
        vendor_dir=tmp_path / "node_modules",
    )
    assert env.spec.vendor_dir == tmp_path / "node_modules"


def test_a_task_that_stages_plugins_gets_the_runs_skill_trees(tmp_path: Path) -> None:
    entry = _entry(tmp_path).model_copy(update={"staged_plugins": StagedPlugins(sources=["/skills/plugin"])})
    assert _trees_on_the_spec(entry, tmp_path) == tmp_path / "trees"


@pytest.mark.parametrize("staged", [None, StagedPlugins()], ids=["none", "no-sources"])
def test_a_task_without_skills_sees_no_other_tasks_trees(tmp_path: Path, staged: StagedPlugins | None) -> None:
    """A no-skills control arm must not find the treatment arm's skills under the mount."""
    entry = _entry(tmp_path).model_copy(update={"staged_plugins": staged})
    assert _trees_on_the_spec(entry, tmp_path) is None


def _on_docker(entry: TaskPlan, docker: DockerDriverConfig) -> TaskPlan:
    assert entry.task is not None
    sandbox = entry.task.sandbox.model_copy(update={"driver": "docker", "docker": docker})
    return entry.model_copy(update={"task": entry.task.model_copy(update={"sandbox": sandbox})})


def _secrets(entry: TaskPlan, environ: dict[str, str], tmp_path: Path) -> dict[str, str]:
    spec = env_spec(entry, environ=environ, workspace=tmp_path / "ws", preservation=PreservationMode.MOVE_ON_WRITE)
    return dict(spec.secrets)


HOST = {
    "UIPATH_ACCESS_TOKEN": "uipath-not-real",
    "AZURE_API_KEY": "azure-not-real",
    "ANTHROPIC_API_KEY": "sk-ant-not-real",
    "AWS_BEARER_TOKEN_BEDROCK": "bedrock-not-real",
    "OPENROUTER_API_KEY": "sk-or-not-real",
    "CLAUDE_CODE_OAUTH_TOKEN": "oat-not-real",
    "API_BACKEND": "anthropic",
    "UNLISTED_TOKEN": "not-forwarded",
}
"""A host with a task secret, an author-added one, the model credentials, a plain name and an unlisted one."""


class TestTheTaskSecrets:
    """`env_spec`: a forwarded credential that is not a model credential is a task secret (ADR 0009)."""

    def test_only_the_forwarded_task_secrets_are_carried(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image="img:1", env_passthrough_extra=["AZURE_API_KEY"])
        secrets = _secrets(_on_docker(_entry(tmp_path), docker), HOST, tmp_path)
        assert secrets == {"UIPATH_ACCESS_TOKEN": "uipath-not-real", "AZURE_API_KEY": "azure-not-real"}

    def test_a_name_a_registered_harness_declares_is_a_model_credential(
        self, tmp_path: Path, fake_kind: Callable[[str], None]
    ) -> None:
        fake_kind("CredentialedHarness")
        docker = DockerDriverConfig(image="img:1", env_passthrough=["FAKE_PRIMARY_KEY", "OTHER_TOKEN"])
        environ = {"FAKE_PRIMARY_KEY": "a", "OTHER_TOKEN": "b"}
        assert _secrets(_on_docker(_entry(tmp_path), docker), environ, tmp_path) == {"OTHER_TOKEN": "b"}

    def test_tempdir_carries_no_secret(self, tmp_path: Path) -> None:
        assert _secrets(_entry(tmp_path), HOST, tmp_path) == {}

    @pytest.mark.parametrize("name", ["GEMINI_API_KEY", "CODEX_API_KEY"])
    def test_a_harness_settings_credential_is_a_model_credential(self, tmp_path: Path, name: str) -> None:
        """The harness gets it through its launch; a task that forwards it gets no task secret."""
        docker = DockerDriverConfig(image="img:1", env_passthrough_extra=[name])
        assert _secrets(_on_docker(_entry(tmp_path), docker), {name: "not-real", **HOST}, tmp_path) == {
            "UIPATH_ACCESS_TOKEN": "uipath-not-real"
        }

    def test_a_task_secret_with_a_newline_is_refused_before_any_container(self, tmp_path: Path) -> None:
        """An env-file line cannot carry a newline, so every exec would fail; the error names the variable."""
        docker = DockerDriverConfig(image="img:1", env_passthrough_extra=["SERVICE_PEM_KEY"])
        environ = {"SERVICE_PEM_KEY": "-----BEGIN KEY-----\nnot-real\n-----END KEY-----"}
        with pytest.raises(BuildError, match=r"SERVICE_PEM_KEY.*newline") as caught:
            _secrets(_on_docker(_entry(tmp_path), docker), environ, tmp_path)
        assert "not-real" not in str(caught.value)

    def test_a_docker_task_on_the_host_driver_carries_no_secret(self, tmp_path: Path) -> None:
        """A detached grade adopts a docker task's directory on the host: no exec there takes an env-file."""
        docker = DockerDriverConfig(image="img:1", env_passthrough_extra=["SERVICE_PEM_KEY"])
        env = environment_for(
            _on_docker(_entry(tmp_path), docker),
            environ={"SERVICE_PEM_KEY": "a\nb", **HOST},
            workspace=tmp_path / "ws",
            preservation=PreservationMode.MOVE_ON_WRITE,
            driver="tempdir",
        )
        assert env.spec.secrets == {}


class TestTheAgentCredentials:
    """`agent_credentials`: the declared names the agent inherits with a value, in the enforced order."""

    @pytest.fixture
    def entry(self, tmp_path: Path, fake_kind: Callable[[str], None]) -> TaskPlan:
        fake_kind("CredentialedHarness")
        return _entry(tmp_path)

    def test_both_set_gives_both_in_order(self, entry: TaskPlan) -> None:
        environ = {"FAKE_SECONDARY_TOKEN": "b", "FAKE_PRIMARY_KEY": "a"}
        assert agent_credentials(entry, environ) == ("FAKE_PRIMARY_KEY", "FAKE_SECONDARY_TOKEN")

    def test_only_the_second_set(self, entry: TaskPlan) -> None:
        assert agent_credentials(entry, {"FAKE_SECONDARY_TOKEN": "b"}) == ("FAKE_SECONDARY_TOKEN",)

    def test_an_empty_value_is_unset(self, entry: TaskPlan) -> None:
        environ = {"FAKE_PRIMARY_KEY": "", "FAKE_SECONDARY_TOKEN": "b"}
        assert agent_credentials(entry, environ) == ("FAKE_SECONDARY_TOKEN",)

    def test_none_set_gives_an_empty_tuple(self, entry: TaskPlan) -> None:
        assert agent_credentials(entry, {"PATH": "/usr/bin"}) == ()

    def test_docker_counts_the_declared_names_without_a_passthrough_entry(self, entry: TaskPlan) -> None:
        on_docker = _on_docker(entry, DockerDriverConfig(image="img:1", env_passthrough=["FAKE_SECONDARY_TOKEN"]))
        environ = {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b"}
        assert agent_credentials(on_docker, environ) == ("FAKE_PRIMARY_KEY", "FAKE_SECONDARY_TOKEN")

    def test_docker_counts_a_declared_name_the_passthrough_list_lacks(self, entry: TaskPlan) -> None:
        on_docker = _on_docker(entry, DockerDriverConfig(image="img:1", env_passthrough=["API_BACKEND"]))
        assert agent_credentials(on_docker, {"FAKE_PRIMARY_KEY": "a"}) == ("FAKE_PRIMARY_KEY",)
        assert launch_credentials(on_docker, {"FAKE_PRIMARY_KEY": "a"}) == {"FAKE_PRIMARY_KEY": "a"}

    def test_docker_skips_a_declared_name_set_to_empty_for_the_next_one(self, entry: TaskPlan) -> None:
        on_docker = _on_docker(entry, DockerDriverConfig(image="img:1", env_passthrough=["API_BACKEND"]))
        environ = {"FAKE_PRIMARY_KEY": "", "FAKE_SECONDARY_TOKEN": "b"}
        assert agent_credentials(on_docker, environ) == ("FAKE_SECONDARY_TOKEN",)
        assert launch_credentials(on_docker, environ) == {"FAKE_SECONDARY_TOKEN": "b"}

    def test_a_kind_that_declares_none_gives_none(self, tmp_path: Path) -> None:
        assert agent_credentials(_entry(tmp_path), {"FAKE_PRIMARY_KEY": "a"}) is None

    def test_a_route_that_is_not_direct_gives_none(self, entry: TaskPlan) -> None:
        routed = entry.model_copy(update={"routes": Routes(agent=BedrockRoute(region="us-east-1"))})
        assert agent_credentials(routed, {"FAKE_PRIMARY_KEY": "a"}) is None

    def test_an_unresolved_entry_gives_none(self, entry: TaskPlan) -> None:
        assert agent_credentials(entry.model_copy(update={"task": None}), {"FAKE_PRIMARY_KEY": "a"}) is None

    def test_a_kind_that_reads_no_route_counts_as_direct(self, entry: TaskPlan) -> None:
        unrouted = entry.model_copy(update={"routes": Routes()})
        assert agent_credentials(unrouted, {"FAKE_PRIMARY_KEY": "a"}) == ("FAKE_PRIMARY_KEY",)

    def test_the_pi_agent_gets_its_openrouter_key(self, tmp_path: Path) -> None:
        pi = _entry(tmp_path, agent={"type": "pi"})
        assert pi.routes.agent is None
        assert agent_credentials(pi, {"OPENROUTER_API_KEY": "or", "ANTHROPIC_API_KEY": "k"}) == ("OPENROUTER_API_KEY",)

    def test_the_claude_agent_on_bedrock_gets_none(self, tmp_path: Path) -> None:
        claude = _entry(tmp_path, agent={"type": "claude-code"})
        routed = claude.model_copy(update={"routes": Routes(agent=BedrockRoute(region="us-east-1"))})
        assert agent_credentials(routed, {"ANTHROPIC_API_KEY": "k"}) is None


class TestTheWithheldCredentials:
    """`withheld_credentials`: every inherited declared name after the first."""

    @pytest.fixture
    def entry(self, tmp_path: Path, fake_kind: Callable[[str], None]) -> TaskPlan:
        fake_kind("CredentialedHarness")
        return _entry(tmp_path)

    def test_two_set_withholds_the_second(self, entry: TaskPlan) -> None:
        environ = {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b"}
        assert withheld_credentials(entry, environ) == ("FAKE_SECONDARY_TOKEN",)

    def test_three_set_withholds_the_second_and_the_third(self, entry: TaskPlan) -> None:
        environ = {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b", "FAKE_TERTIARY_TOKEN": "c"}
        assert withheld_credentials(entry, environ) == ("FAKE_SECONDARY_TOKEN", "FAKE_TERTIARY_TOKEN")

    def test_only_the_second_set_withholds_nothing(self, entry: TaskPlan) -> None:
        assert withheld_credentials(entry, {"FAKE_SECONDARY_TOKEN": "b"}) == ()

    def test_none_set_withholds_nothing(self, entry: TaskPlan) -> None:
        assert withheld_credentials(entry, {"PATH": "/usr/bin"}) == ()

    def test_a_kind_that_declares_none_withholds_nothing(self, tmp_path: Path) -> None:
        assert withheld_credentials(_entry(tmp_path), {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b"}) == ()

    def test_a_route_that_is_not_direct_withholds_nothing(self, entry: TaskPlan) -> None:
        routed = entry.model_copy(update={"routes": Routes(agent=BedrockRoute(region="us-east-1"))})
        assert withheld_credentials(routed, {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b"}) == ()

    def test_docker_withholds_the_second_declared_name_as_a_local_driver_does(self, entry: TaskPlan) -> None:
        on_docker = _on_docker(entry, DockerDriverConfig(image="img:1", env_passthrough=["FAKE_SECONDARY_TOKEN"]))
        environ = {"FAKE_PRIMARY_KEY": "a", "FAKE_SECONDARY_TOKEN": "b"}
        assert withheld_credentials(on_docker, environ) == ("FAKE_SECONDARY_TOKEN",)
        assert withheld_credentials(on_docker, environ) == withheld_credentials(entry, environ)

    def test_the_claude_agent_uses_the_oauth_token_and_does_not_see_the_key(self, tmp_path: Path) -> None:
        """With both set, the key is blanked and the token is used."""
        claude = _entry(tmp_path, agent={"type": "claude-code"})
        environ = {"ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t"}
        assert agent_credentials(claude, environ) == ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
        assert withheld_credentials(claude, environ) == ("ANTHROPIC_API_KEY",)

    def test_a_claude_docker_launch_takes_the_first_declared_name_as_the_tempdir_launch_does(
        self, tmp_path: Path
    ) -> None:
        """The contract's order decides on both drivers, whatever the default passthrough list holds."""
        claude = _entry(tmp_path, agent={"type": "claude-code"})
        assert claude.harness.contract is not None
        names = claude.harness.contract.credential_variables
        environ = {name: f"{name.lower()}-not-real" for name in names[:2]}
        on_docker = _on_docker(claude, DockerDriverConfig(image="img:1"))
        assert launch_credentials(on_docker, environ) == {names[0]: environ[names[0]]}
        assert launch_credentials(on_docker, environ) == launch_credentials(claude, environ)
        assert withheld_credentials(on_docker, environ) == (names[1],)


class TestTheCaptureIgnore:
    """`env_spec` hands a capture the private HOME folders of every registered harness (ADR 0011)."""

    @pytest.mark.parametrize("driver", ["tempdir", "docker"])
    def test_every_spec_carries_the_union_over_the_registered_harnesses(self, tmp_path: Path, driver: str) -> None:
        entry = _entry(tmp_path)
        if driver == "docker":
            entry = _on_docker(entry, DockerDriverConfig(image="img:1"))
        spec = env_spec(entry, environ={}, workspace=tmp_path / "ws", preservation=PreservationMode.MOVE_ON_WRITE)
        assert spec.capture_ignore == harness_home_names()

    def test_the_union_holds_another_harnesss_login(self) -> None:
        """A task of one kind whose image bakes another kind's login must not capture it."""
        assert {".claude", ".codex"} <= harness_home_names()

    def test_the_union_holds_the_claude_state_file(self) -> None:
        """Claude Code writes `$HOME/.claude.json`, which no `.claude` pattern matches."""
        assert {".claude.json", ".claude.json.backup"} <= harness_home_names()


class TestTheImageDigestCheck:
    """A grade in a different image is a grade of a different environment (unit)."""

    def test_a_matching_digest_passes(self) -> None:
        check_image_digest("sha256:a", "sha256:a")

    def test_a_different_digest_is_refused_naming_both(self) -> None:
        with pytest.raises(GradeRefusedError, match=r"sha256:a.*sha256:b"):
            check_image_digest("sha256:a", "sha256:b")

    @pytest.mark.parametrize(
        ("recorded", "actual"), [(None, "sha256:b"), ("sha256:a", None)], ids=["unrecorded", "unknowable"]
    )
    def test_an_unknown_digest_is_not_a_mismatch(self, recorded: str | None, actual: str | None) -> None:
        """Unmeasured is not evidence of a difference; a migrated run records no digest at all."""
        check_image_digest(recorded, actual)
