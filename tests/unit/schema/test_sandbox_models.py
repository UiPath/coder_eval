"""``sandbox:``: the driver block, the language environments, templates and the working dir."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from coder_eval import __version__
from coder_eval.schema.inputs.container_paths import RESERVED_CONTAINER_DIRS
from coder_eval.schema.inputs.merge_strategy import merge_strategy_of
from coder_eval.schema.inputs.sandbox import (
    DockerBuildConfig,
    DockerDriverConfig,
    NodeEnvConfig,
    PythonEnvConfig,
    ResourceLimits,
    SandboxConfig,
    secret_env_name,
)
from coder_eval.schema.inputs.templates import RepoSource, StarterFilesSource, TemplateDirSource


def _strategy(model: type, field: str) -> str:
    return merge_strategy_of(model.model_fields[field])


@pytest.mark.parametrize(
    ("model", "field", "expected"),
    [
        (SandboxConfig, "template_sources", "append"),
        (SandboxConfig, "mock_path_dirs", "replace"),
        (SandboxConfig, "record_cli", "replace"),
        (SandboxConfig, "ignore_patterns", "replace"),
        (SandboxConfig, "driver", "replace"),
        (SandboxConfig, "docker", "deep"),
        (SandboxConfig, "python", "deep"),
        (SandboxConfig, "node", "deep"),
        (SandboxConfig, "limits", "deep"),
        (DockerDriverConfig, "env_passthrough_extra", "append"),
        (DockerDriverConfig, "env_passthrough", "replace"),
        (DockerDriverConfig, "extra_mounts", "replace"),
        (DockerDriverConfig, "network", "replace"),
        (DockerBuildConfig, "secrets", "replace"),
        (DockerBuildConfig, "extra_args", "replace"),
        (PythonEnvConfig, "env_packages", "replace"),
        (NodeEnvConfig, "env_packages", "replace"),
    ],
)
def test_the_declared_merge_strategy(model: type, field: str, expected: str) -> None:
    assert _strategy(model, field) == expected


def test_the_defaults() -> None:
    sandbox = SandboxConfig()
    assert sandbox.driver == "tempdir"
    assert sandbox.node is None
    assert sandbox.python is not None
    assert sandbox.python.env_packages == []
    assert sandbox.limits.timeout is None
    assert sandbox.docker.network == "bridge"


class TestTheContainerNetwork:
    """Three modes, of which `host` is what a harness reaching its agent over loopback needs."""

    @pytest.mark.parametrize("network", ["bridge", "none", "host"])
    def test_each_mode_is_accepted(self, network: str) -> None:
        assert DockerDriverConfig(network=network).network == network  # type: ignore[arg-type]

    def test_any_other_value_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="network"):
            DockerDriverConfig(network="macvlan")  # type: ignore[arg-type]

    def test_llm_only_is_refused_with_its_hint(self) -> None:
        with pytest.raises(ValidationError) as caught:
            DockerDriverConfig.model_validate({"network": "llm_only"})
        assert [error["msg"] for error in caught.value.errors()] == [
            "Value error, network: llm_only is not a value; use none (no network) or bridge (full network)."
        ]


class TestTheAgentUser:
    """`user` is root or a positive uid, strictly: a YAML `-D` value is never coerced."""

    def test_the_default_is_uid_1000(self) -> None:
        """Root is the escape hatch, not the default."""
        assert DockerDriverConfig().user == 1000

    def test_root_is_accepted(self) -> None:
        assert DockerDriverConfig(user="root").user == "root"

    def test_a_uid_is_accepted(self) -> None:
        assert DockerDriverConfig(user=1000).user == 1000

    @pytest.mark.parametrize("value", [0, -1, True, 1.0, "1000", "node", "1000:1000"])
    def test_anything_else_is_refused_naming_the_field(self, value: object) -> None:
        with pytest.raises(ValidationError, match="user"):
            DockerDriverConfig(user=value)  # type: ignore[arg-type]


class TestGradeIsolation:
    """Where the grade runs, once the agent is done."""

    def test_it_defaults_to_the_execute_container(self) -> None:
        """`same` is what the run already has; `fresh` costs a commit and a container start."""
        assert DockerDriverConfig().grade_isolation == "same"

    def test_fresh_is_accepted(self) -> None:
        assert DockerDriverConfig(grade_isolation="fresh").grade_isolation == "fresh"

    def test_any_other_value_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="grade_isolation"):
            DockerDriverConfig(grade_isolation="snapshot")  # type: ignore[arg-type]


class TestTheIntegrityDiff:
    """Whether a final docker grade waits for `docker diff` and records `Grade.integrity`."""

    def test_it_is_off_by_default(self) -> None:
        assert DockerDriverConfig().integrity is False

    def test_a_task_can_turn_it_on(self) -> None:
        assert DockerDriverConfig(integrity=True).integrity is True


def test_the_docker_image_tag_follows_the_installed_version() -> None:
    assert SandboxConfig().docker.image == f"coder-eval-agent:{__version__}"


def test_python_can_be_switched_off() -> None:
    assert SandboxConfig.model_validate({"python": None}).python is None


def test_a_sandbox_round_trips() -> None:
    sandbox = SandboxConfig(
        driver="docker",
        docker=DockerDriverConfig(env_passthrough_extra=["X"], network="none"),
        template_sources=[TemplateDirSource(path="/t")],
        node=NodeEnvConfig(env_packages=["@uipath/cli@0.1.5"]),
    )
    assert SandboxConfig.model_validate(sandbox.model_dump()) == sandbox


def test_the_ignore_patterns_alias_still_works() -> None:
    assert SandboxConfig.model_validate({"additional_ignore_patterns": ["!dist"]}).ignore_patterns == ["!dist"]


def test_an_unknown_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="drivr"):
        SandboxConfig.model_validate({"drivr": "docker"})


def test_two_repo_sources_are_rejected() -> None:
    sources = [RepoSource(url="a"), RepoSource(url="b")]
    with pytest.raises(ValidationError, match="Only one RepoSource"):
        SandboxConfig(template_sources=sources)


def test_a_repo_source_must_come_first() -> None:
    sources = [TemplateDirSource(path="/t"), RepoSource(url="a")]
    with pytest.raises(ValidationError, match="must be the first element"):
        SandboxConfig(template_sources=sources)


def test_a_repo_source_first_is_valid() -> None:
    sources = [RepoSource(url="a"), TemplateDirSource(path="/t"), StarterFilesSource(files=[])]
    assert len(SandboxConfig(template_sources=sources).template_sources or []) == 3


def test_many_template_sources_warn() -> None:
    sources = [TemplateDirSource(path=f"/t{index}") for index in range(11)]
    with pytest.warns(UserWarning, match="Many template sources"):
        SandboxConfig(template_sources=sources)


def test_the_working_dir_defaults_to_none() -> None:
    assert DockerDriverConfig().working_dir is None


@pytest.mark.parametrize("value", ["/root", "/app", "auto", "/srv/work"])
def test_a_working_dir_outside_the_reserved_tree_is_accepted(value: str) -> None:
    assert DockerDriverConfig(working_dir=value).working_dir == value


@pytest.mark.parametrize(
    "value",
    ["/", "/work", "/work/", "/work/input", "/work/anything", "/opt/coder-eval", "/opt/coder-eval/scratch"],
)
def test_a_working_dir_that_collides_with_a_framework_path_is_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="framework-reserved"):
        DockerDriverConfig(working_dir=value)


def test_a_relative_working_dir_is_rejected() -> None:
    with pytest.raises(ValidationError, match="absolute path"):
        DockerDriverConfig(working_dir="root")


def test_every_reserved_container_dir_is_refused_as_a_working_dir() -> None:
    """The validator reads the shared set, so a new framework path is covered without an edit."""
    for path in RESERVED_CONTAINER_DIRS:
        with pytest.raises(ValidationError):
            DockerDriverConfig(working_dir=path)
        if path != "/":
            with pytest.raises(ValidationError):
                DockerDriverConfig(working_dir=f"{path}/child")


@pytest.mark.parametrize("value", ["/root", "/app", "/srv/build", "/opt/coder-eval-other"])
def test_a_working_dir_outside_the_reserved_subtrees_is_accepted(value: str) -> None:
    assert DockerDriverConfig(working_dir=value).working_dir == value


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_cpus", 0),
        ("max_pids", 0),
        ("max_cpus", -1.0),
        ("timeout", 0),
        ("timeout", -1),
        ("max_memory_mb", 0),
        ("max_memory_mb", -1),
        ("max_disk_mb", 0),
        ("max_disk_mb", -1),
    ],
)
def test_a_resource_limit_outside_its_bound_is_rejected(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        ResourceLimits(**{field: value})


def test_the_node_block_is_off_until_declared() -> None:
    assert SandboxConfig().node is None
    assert SandboxConfig.model_validate({"node": {}}).node == NodeEnvConfig()


def test_an_unknown_node_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="packages"):
        NodeEnvConfig.model_validate({"packages": ["x"]})


class TestBuildSecretSpecs:
    """A secret spec is ``id=<id>,env=<NAME>`` and nothing else."""

    @pytest.mark.parametrize("spec", ["id=x,env=Y", "env=Y,id=x", "id=demo_secret,env=DEMO_SECRET"])
    def test_an_id_and_an_env_name_is_valid(self, spec: str) -> None:
        assert DockerBuildConfig(secrets=[spec]).secrets == [spec]
        assert secret_env_name(spec) == spec.split("env=")[1].split(",")[0]

    @pytest.mark.parametrize(
        "spec",
        [
            "id=NPM_TOKEN",
            "id=f,src=/path",
            "type=file,id=f,env=Y",
            'id=x,env="Y"',
            'id="x",env=Y',
            "id=x ,env=Y",
            "id=x, env=Y",
            "id=x,env=Y,",
            "ID=x,ENV=Y",
            "id=x,env=",
            "id=x,env=Y,env=Z",
            "id=x,id=y,env=Y",
            "env=Y",
            "id=,env=Y",
            "id=x,env=1Y",
            "id=x,env=Y Z",
            "",
        ],
        ids=[
            "id-alone",
            "a-file",
            "a-type",
            "a-quoted-value",
            "a-quoted-id",
            "a-space-in-the-id",
            "a-space-before-a-key",
            "a-trailing-comma",
            "upper-case-keys",
            "an-empty-env",
            "a-repeated-env",
            "a-repeated-id",
            "no-id",
            "an-empty-id",
            "not-a-variable-name",
            "a-space",
            "empty",
        ],
    )
    def test_any_other_form_is_refused_naming_the_spec(self, spec: str) -> None:
        with pytest.raises(ValidationError, match=re.escape(f"build secret spec {spec!r}")):
            DockerBuildConfig(secrets=[spec])


def test_the_env_passthrough_default_has_no_home() -> None:
    assert "HOME" not in DockerDriverConfig().env_passthrough
