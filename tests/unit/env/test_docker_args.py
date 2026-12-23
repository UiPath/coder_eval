"""The `docker run` argv, judged without a daemon.

The argv is where a value leaks if it leaks, which is why several of these assert on what is
*absent* from it.
"""

from __future__ import annotations

import dataclasses
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from coder_eval.env.docker_args import (
    GRADER_SH,
    KEEPALIVE_CEILING_SECONDS,
    KEEPALIVE_MARGIN_SECONDS,
    LATE_START_MARK,
    PID_MARK,
    ContainerOwner,
    agent_user_flags,
    chown_script,
    config_names,
    exec_argv,
    extra_mounts,
    forwarded_names,
    grader_exec_argv,
    keepalive_seconds,
    late_start_guard,
    run_argv,
    sweep_script,
    validate_extra_mount,
    wrapper_argv,
)
from coder_eval.env.docker_proc import env_file
from coder_eval.env.protocol import (
    DOCKER_HOST_ALIAS,
    AdapterFiles,
    BuildError,
    EnvSpec,
    container_url,
    rewrite_loopback,
)
from coder_eval.schema.inputs.container_paths import (
    CONTAINER_ADAPTER_DIR,
    CONTAINER_GRADER_DIR,
    CONTAINER_HOME,
    CONTAINER_SKILLS_DIR,
    CONTAINER_VENDOR_DIR,
)
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, ResourceLimits, SandboxConfig
from tests.factories import env_spec


pytestmark = pytest.mark.skipif(os.name == "nt", reason="docker needs a POSIX host (ADR 0010#docker-needs-a-posix)")


POSIX_SHELL = "/bin/sh"
NOBODYS = "4242:4242"
"""An owner no test file has, so the walk selects every entry; the fake `chown` changes nothing."""


IMAGE = "coder-eval-agent:latest"
VOLUME = "coder-eval-grader-1.37.0"


def _spec(
    tmp_path: Path,
    *,
    docker: DockerDriverConfig | None = None,
    limits: ResourceLimits | None = None,
    environ: dict[str, str] | None = None,
) -> EnvSpec:
    return env_spec(
        tmp_path,
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(
            driver="docker",
            docker=docker or DockerDriverConfig(image=IMAGE),
            limits=limits or ResourceLimits(),
        ),
        task_id="suite/row",
        environ=environ or {},
    )


def _argv(spec: EnvSpec, *, workdir: str | None = None) -> list[str]:
    return run_argv(
        spec,
        container="c1",
        image=IMAGE,
        grader_volume=VOLUME,
        container_owner=ContainerOwner("h", 7),
        mounts=extra_mounts(spec),
        workdir=workdir,
    )


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[index + 1] for index, item in enumerate(argv) if item == flag]


class TestRewriteLoopback:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://localhost:4000", f"http://{DOCKER_HOST_ALIAS}:4000"),
            ("http://127.0.0.1:4000/v1", f"http://{DOCKER_HOST_ALIAS}:4000/v1"),
            ("http://localhost", f"http://{DOCKER_HOST_ALIAS}"),
            ("https://[::1]:8080", f"https://{DOCKER_HOST_ALIAS}:8080"),
        ],
        ids=["port", "port-and-path", "no-port", "ipv6"],
    )
    def test_a_loopback_url_is_rewritten_to_the_host_alias(self, url: str, expected: str) -> None:
        assert rewrite_loopback(url) == expected

    def test_a_remote_url_is_left_alone(self) -> None:
        assert rewrite_loopback("https://api.example.com/v1") is None


class TestContainerUrl:
    @pytest.mark.parametrize(
        ("url", "network", "expected"),
        [
            ("http://localhost:4000", "bridge", f"http://{DOCKER_HOST_ALIAS}:4000"),
            ("http://127.0.0.1:4000/v1", "bridge", f"http://{DOCKER_HOST_ALIAS}:4000/v1"),
            ("http://localhost:4000", "host", "http://localhost:4000"),
            ("https://proxy.example.com", "bridge", "https://proxy.example.com"),
        ],
        ids=["loopback-on-bridge", "path-kept", "loopback-on-host", "remote-on-bridge"],
    )
    def test_the_url_a_container_on_the_network_uses(self, url: str, network: str, expected: str) -> None:
        assert container_url(url, network) == expected


def _forwarded(spec: EnvSpec) -> list[str]:
    return forwarded_names(spec.sandbox.docker, spec.environ)


class TestForwardedNames:
    def test_only_the_names_present_in_the_environment_are_forwarded(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["PRESENT", "ABSENT"])
        assert _forwarded(_spec(tmp_path, docker=docker, environ={"PRESENT": "x"})) == ["PRESENT"]

    def test_the_extra_list_merges_with_the_declared_one(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["A"], env_passthrough_extra=["B"])
        assert _forwarded(_spec(tmp_path, docker=docker, environ={"A": "1", "B": "2"})) == ["A", "B"]

    def test_a_wildcard_forwards_every_matching_name(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["VENDOR_*"])
        environ = {"VENDOR_KEY": "1", "VENDOR_URL": "2", "OTHER": "3"}
        assert _forwarded(_spec(tmp_path, docker=docker, environ=environ)) == ["VENDOR_KEY", "VENDOR_URL"]

    def test_a_wildcard_matching_nothing_forwards_nothing(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["NOPE_*"])
        assert _forwarded(_spec(tmp_path, docker=docker, environ={"OTHER": "1"})) == []

    def test_home_is_never_forwarded(self, tmp_path: Path) -> None:
        """HOME is ``/root`` in the container; the host's would point every tool at nothing."""
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["HOME", "KEEP"])
        assert _forwarded(_spec(tmp_path, docker=docker, environ={"HOME": "/h", "KEEP": "1"})) == ["KEEP"]

    def test_the_default_allowlist_passes_the_vendor_keys(self, tmp_path: Path) -> None:
        environ = {"ANTHROPIC_API_KEY": "sk-1", "OPENROUTER_API_KEY": "sk-2"}
        assert _forwarded(_spec(tmp_path, environ=environ)) == ["ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"]

    def test_the_default_allowlist_does_not_pass_the_gemini_key(self, tmp_path: Path) -> None:
        """The Antigravity adapter receives the key on stdin; the model fallback is still forwarded."""
        spec = _spec(tmp_path, environ={"GEMINI_API_KEY": "AIza-not-a-real-key", "ANTIGRAVITY_MODEL": "gemini"})
        assert _forwarded(spec) == ["ANTIGRAVITY_MODEL"]
        assert "AIza-not-a-real-key" not in " ".join(_argv(spec))

    def test_a_task_that_names_the_gemini_key_sets_nothing_on_the_container(self, tmp_path: Path) -> None:
        """It passes the filter, but a model credential reaches only the harness's launch (ADR 0009)."""
        docker = DockerDriverConfig(image=IMAGE, env_passthrough_extra=["GEMINI_API_KEY"])
        spec = _spec(tmp_path, docker=docker, environ={"GEMINI_API_KEY": "AIza-not-a-real-key"})
        assert _forwarded(spec) == ["GEMINI_API_KEY"]
        assert config_names(spec.sandbox.docker, spec.environ) == []
        assert "AIza-not-a-real-key" not in " ".join(_argv(spec))

    @pytest.mark.parametrize("name", ["CODEX_API_KEY", "GEMINI_API_KEY"])
    def test_the_default_allowlist_does_not_list_an_adapter_key(self, name: str) -> None:
        """Each adapter receives its key on stdin, never from the container's environment."""
        assert name not in SandboxConfig().docker.env_passthrough

    def test_the_default_allowlist_passes_the_oauth_token_with_no_value_in_the_argv(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, environ={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-not-real"})
        assert _forwarded(spec) == ["CLAUDE_CODE_OAUTH_TOKEN"]
        assert "sk-ant-oat-not-real" not in " ".join(_argv(spec))

    def test_the_default_allowlist_sets_the_anthropic_base_url_on_the_container(self, tmp_path: Path) -> None:
        """A gateway's ANTHROPIC_AUTH_TOKEN reaches the agent through the launch; its URL must follow it."""
        spec = _spec(tmp_path, environ={"ANTHROPIC_BASE_URL": "https://gateway.example.test"})
        assert config_names(spec.sandbox.docker, spec.environ) == ["ANTHROPIC_BASE_URL"]


class TestForwardedValues:
    @pytest.mark.parametrize("name", ["API_BACKEND", "AWS_REGION"])
    def test_a_plain_name_is_forwarded_without_its_value(self, tmp_path: Path, name: str) -> None:
        """`--env NAME` tells docker to copy the value at run time, so the value never reaches the argv."""
        spec = _spec(tmp_path, environ={name: "plain-value-7"})
        argv = _argv(spec)
        assert name in _flag_values(argv, "--env")
        assert "plain-value-7" not in " ".join(argv)

    @pytest.mark.parametrize(
        "name", ["ANTHROPIC_API_KEY", "UIPATH_ACCESS_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "AWS_BEARER_TOKEN_BEDROCK"]
    )
    def test_a_credential_named_variable_is_not_on_the_containers_config(self, tmp_path: Path, name: str) -> None:
        """A model credential reaches only a launch and a task secret each exec's env-file (ADR 0009)."""
        spec = _spec(tmp_path, environ={name: "sk-not-real-0005", "API_BACKEND": "anthropic"})
        argv = _argv(spec)
        assert _forwarded(spec) == sorted([name, "API_BACKEND"])
        assert not any(value.split("=", 1)[0] == name for value in _flag_values(argv, "--env"))
        assert "API_BACKEND" in _flag_values(argv, "--env")

    def test_a_credential_an_author_adds_is_not_on_the_containers_config(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough_extra=["AZURE_API_KEY", "my_vendor_secret"])
        spec = _spec(tmp_path, docker=docker, environ={"AZURE_API_KEY": "az-1", "my_vendor_secret": "s-2"})
        assert _flag_values(_argv(spec), "--env") == []

    def test_a_loopback_base_url_is_forwarded_rewritten_with_a_host_alias(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["LITELLM_BASE_URL"])
        spec = _spec(tmp_path, docker=docker, environ={"LITELLM_BASE_URL": "http://localhost:4000"})
        argv = _argv(spec)
        assert f"LITELLM_BASE_URL=http://{DOCKER_HOST_ALIAS}:4000" in _flag_values(argv, "--env")
        assert f"{DOCKER_HOST_ALIAS}:host-gateway" in _flag_values(argv, "--add-host")

    def test_a_remote_base_url_is_forwarded_by_name_only(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["LITELLM_BASE_URL"])
        spec = _spec(tmp_path, docker=docker, environ={"LITELLM_BASE_URL": "https://api.example.com"})
        assert "LITELLM_BASE_URL" in _flag_values(_argv(spec), "--env")

    def test_a_host_networked_container_keeps_the_loopback_url_as_written(self, tmp_path: Path) -> None:
        """It shares the host's loopback, and `--add-host` with `--network host` is a docker conflict."""
        docker = DockerDriverConfig(image=IMAGE, network="host", env_passthrough=["LITELLM_BASE_URL"])
        spec = _spec(tmp_path, docker=docker, environ={"LITELLM_BASE_URL": "http://localhost:4000"})
        argv = _argv(spec)
        assert "LITELLM_BASE_URL" in _flag_values(argv, "--env")
        assert "--add-host" not in argv

    def test_an_offline_container_forwards_no_base_url(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, network="none", env_passthrough=["LITELLM_BASE_URL"])
        spec = _spec(tmp_path, docker=docker, environ={"LITELLM_BASE_URL": "http://localhost:4000"})
        argv = _argv(spec)
        assert "LITELLM_BASE_URL" not in _flag_values(argv, "--env")
        assert "--add-host" not in argv

    @pytest.mark.parametrize(
        ("passthrough", "environ"),
        [
            (["OTHER"], {"LITELLM_BASE_URL": "http://localhost:4000", "OTHER": "1"}),
            (["LITELLM_BASE_URL"], {}),
            (["LITELLM_BASE_URL"], {"LITELLM_BASE_URL": "https://api.example.com"}),
        ],
        ids=["narrowed-passthrough", "no-url", "remote-url"],
    )
    def test_a_bridge_network_always_gets_the_host_alias(
        self, tmp_path: Path, passthrough: list[str], environ: dict[str, str]
    ) -> None:
        """The alias does not depend on the passthrough list or the URL."""
        docker = DockerDriverConfig(image=IMAGE, network="bridge", env_passthrough=passthrough)
        argv = _argv(_spec(tmp_path, docker=docker, environ=environ))
        assert _flag_values(argv, "--add-host") == [f"{DOCKER_HOST_ALIAS}:host-gateway"]

    def test_a_narrowed_passthrough_does_not_forward_the_base_url(self, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, env_passthrough=["OTHER"])
        spec = _spec(tmp_path, docker=docker, environ={"LITELLM_BASE_URL": "http://localhost:4000", "OTHER": "1"})
        assert not any(value.startswith("LITELLM_BASE_URL") for value in _flag_values(_argv(spec), "--env"))

    @pytest.mark.parametrize("network", ["host", "none"])
    def test_host_and_none_networks_get_no_alias(self, tmp_path: Path, network: str) -> None:
        docker = DockerDriverConfig(image=IMAGE, network=network, env_passthrough=["LITELLM_BASE_URL"])  # type: ignore[arg-type]
        spec = _spec(tmp_path, docker=docker, environ={"LITELLM_BASE_URL": "http://localhost:4000"})
        assert "--add-host" not in _argv(spec)


class TestRunArgv:
    def test_the_container_is_detached_reaped_and_kept_alive(self, tmp_path: Path) -> None:
        argv = _argv(_spec(tmp_path))
        assert argv[:3] == ["docker", "run", "-d"]
        assert "--rm" in argv
        assert "--init" in argv
        assert argv[-4:] == ["--entrypoint", "sleep", IMAGE, str(KEEPALIVE_CEILING_SECONDS)]

    def test_the_container_names_its_owner_before_the_entrypoint(self, tmp_path: Path) -> None:
        argv = _argv(_spec(tmp_path))
        assert _flag_values(argv, "--label") == ["org.coder-eval.owner-host=h", "org.coder-eval.owner-pid=7"]
        assert max(i for i, item in enumerate(argv) if item == "--label") < argv.index("--entrypoint")

    def test_the_keepalive_is_the_timeout_plus_the_margin(self, tmp_path: Path) -> None:
        spec = dataclasses.replace(_spec(tmp_path), task_timeout_seconds=1800)
        assert keepalive_seconds(spec) == 1800 + KEEPALIVE_MARGIN_SECONDS
        assert _argv(spec)[-1] == str(1800 + KEEPALIVE_MARGIN_SECONDS)

    def test_the_keepalive_without_a_timeout_is_the_ceiling(self, tmp_path: Path) -> None:
        assert keepalive_seconds(_spec(tmp_path)) == KEEPALIVE_CEILING_SECONDS

    def test_the_grader_volume_is_mounted_read_only(self, tmp_path: Path) -> None:
        assert f"{VOLUME}:/opt/coder-eval/grader:ro" in _flag_values(_argv(_spec(tmp_path)), "-v")

    def test_the_workspace_is_bind_mounted_at_work(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        assert f"{spec.workspace}:/work" in _flag_values(_argv(spec), "-v")

    def test_a_relative_workspace_is_mounted_by_its_absolute_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The default `runs_dir` is relative; docker reads `runs/...` as a volume name and refuses it."""
        monkeypatch.chdir(tmp_path)
        spec = dataclasses.replace(_spec(tmp_path), workspace=Path("runs/r/default/t/00/artifacts"))
        assert f"{tmp_path / 'runs/r/default/t/00/artifacts'}:/work" in _flag_values(_argv(spec), "-v")

    def test_working_dir_mode_replaces_the_bind_mount_with_a_w_flag(self, tmp_path: Path) -> None:
        """Nothing is mounted: a bind mount at the image's own WORKDIR would hide what it baked in."""
        spec = _spec(tmp_path)
        argv = _argv(spec, workdir="/app")
        assert _flag_values(argv, "-w") == ["/app"]
        assert not any(value.endswith(":/work") for value in _flag_values(argv, "-v"))

    def test_no_w_flag_without_working_dir(self, tmp_path: Path) -> None:
        assert "-w" not in _argv(_spec(tmp_path))

    @pytest.mark.parametrize(
        ("network", "expected"),
        [("none", "none"), ("bridge", "bridge"), ("host", "host")],
        ids=["offline", "bridge", "host"],
    )
    def test_the_network_is_what_the_task_asked_for(self, tmp_path: Path, network: str, expected: str) -> None:
        docker = DockerDriverConfig(image=IMAGE, network=network)  # type: ignore[arg-type]
        assert _flag_values(_argv(_spec(tmp_path, docker=docker)), "--network") == [expected]

    def test_the_resource_limits_become_flags(self, tmp_path: Path) -> None:
        limits = ResourceLimits(max_memory_mb=512, max_cpus=2.0, max_pids=64, max_disk_mb=100)
        argv = _argv(_spec(tmp_path, limits=limits))
        assert _flag_values(argv, "--memory") == ["512m"]
        assert _flag_values(argv, "--cpus") == ["2.0"]
        assert _flag_values(argv, "--pids-limit") == ["64"]
        assert _flag_values(argv, "--storage-opt") == ["size=100m"]

    def test_an_unset_limit_becomes_no_flag(self, tmp_path: Path) -> None:
        argv = _argv(_spec(tmp_path))
        for flag in ("--memory", "--cpus", "--pids-limit", "--storage-opt"):
            assert flag not in argv


class TestValidateExtraMount:
    @pytest.fixture
    def source(self, tmp_path: Path) -> Path:
        directory = tmp_path / "data"
        directory.mkdir()
        return directory

    def test_a_plain_entry_defaults_to_read_only(self, source: Path) -> None:
        assert validate_extra_mount(f"{source}:/data", environ={}).volume == f"{source}:/data:ro"

    @pytest.mark.parametrize("mode", ["ro", "rw"], ids=["read-only", "read-write"])
    def test_an_explicit_mode_is_kept(self, source: Path, mode: str) -> None:
        assert validate_extra_mount(f"{source}:/data:{mode}", environ={}).volume == f"{source}:/data:{mode}"

    @pytest.mark.parametrize(
        ("mount", "problem"),
        [
            ("/only-one-part", "expected `src:dst"),
            ("a:b:c:d", "expected `src:dst"),
            (":/data", "empty source path"),
            ("/src:", "empty destination path"),
            ("/src:relative", "must be an absolute path"),
            ("/src:/data:wx", "mode must be 'ro' or 'rw'"),
        ],
        ids=["one-part", "four-parts", "no-source", "no-destination", "relative-destination", "bad-mode"],
    )
    def test_a_malformed_entry_is_refused(self, mount: str, problem: str) -> None:
        with pytest.raises(ValueError, match=problem):
            validate_extra_mount(mount, environ={})

    def test_a_source_that_is_not_there_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="does not exist on host"):
            validate_extra_mount(f"{tmp_path / 'absent'}:/data", environ={})

    @pytest.mark.parametrize(
        "destination",
        ["/", "/work", "/work/sub", "/opt/coder-eval", "/opt/coder-eval/grader", "/opt/coder-eval/scratch/references"],
        ids=["root", "workspace", "under-workspace", "framework", "grader", "references"],
    )
    def test_a_destination_that_shadows_the_framework_is_refused(self, source: Path, destination: str) -> None:
        with pytest.raises(ValueError, match="shadows a framework-owned mount"):
            validate_extra_mount(f"{source}:{destination}", environ={})

    def test_a_variable_in_the_source_is_expanded(self, source: Path) -> None:
        assert validate_extra_mount("$DATA:/data", environ={"DATA": str(source)}).volume == f"{source}:/data:ro"

    def test_a_variable_in_the_destination_is_expanded(self, source: Path) -> None:
        assert validate_extra_mount(f"{source}:$DEST", environ={"DEST": "/mnt"}).volume == f"{source}:/mnt:ro"

    def test_an_expansion_that_introduces_a_colon_is_refused(self, source: Path) -> None:
        with pytest.raises(ValueError, match="introduced a ':'"):
            validate_extra_mount("$DATA:/data", environ={"DATA": f"{source}:extra"})

    def test_a_message_never_names_the_expansion(self, tmp_path: Path) -> None:
        """The message names what the author wrote, never what it expanded to."""
        withheld = "/very/private/path"
        with pytest.raises(ValueError, match=r"\$SECRET") as raised:
            validate_extra_mount("$SECRET:/data", environ={"SECRET": withheld})
        assert withheld not in str(raised.value)

    def test_a_home_relative_source_is_expanded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / "data").mkdir()
        assert validate_extra_mount("~/data:/data", environ={}).volume == f"{tmp_path / 'data'}:/data:ro"

    @pytest.mark.parametrize("destination", ["~", "~/.aws", "~/.aws/"], ids=["bare", "below", "trailing-slash"])
    def test_a_home_relative_destination_is_the_containers_home(
        self, monkeypatch: pytest.MonkeyPatch, source: Path, destination: str
    ) -> None:
        """The destination is a container path, so `~` is the container HOME, not the host's."""
        monkeypatch.setenv("HOME", "/host/home")
        expected = CONTAINER_HOME + destination[1:].rstrip("/")
        assert (
            validate_extra_mount(f"{source}:{destination}", environ={"HOME": "/host/home"}).volume
            == f"{source}:{expected}:ro"
        )

    @pytest.mark.parametrize("variable", ["$HOME", "${HOME}"], ids=["plain", "braced"])
    def test_a_home_variable_in_the_destination_is_the_containers_home(self, source: Path, variable: str) -> None:
        mount = f"{source}:{variable}/.config"
        assert (
            validate_extra_mount(mount, environ={"HOME": "/host/home"}).volume
            == f"{source}:{CONTAINER_HOME}/.config:ro"
        )

    def test_the_source_still_expands_against_the_host(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".aws").mkdir()
        mounted = validate_extra_mount("$HOME/.aws:~/.aws", environ={"HOME": str(tmp_path)})
        assert mounted.volume == f"{tmp_path / '.aws'}:{CONTAINER_HOME}/.aws:ro"
        assert validate_extra_mount("~/.aws:/data", environ={}).volume == f"{tmp_path / '.aws'}:/data:ro"

    @pytest.mark.parametrize(
        "destination",
        ["~/../opt/coder-eval", "$HOME/../opt/coder-eval", "//opt/coder-eval", "/data/../work", "/opt/./coder-eval/"],
        ids=["tilde-dot-dot", "home-dot-dot", "double-slash", "dot-dot", "dot"],
    )
    def test_a_destination_is_checked_as_docker_cleans_it(self, source: Path, destination: str) -> None:
        """Docker cleans the destination before it mounts, so the reserved check reads the clean path."""
        with pytest.raises(ValueError, match="shadows a framework-owned mount"):
            validate_extra_mount(f"{source}:{destination}", environ={})

    @pytest.mark.parametrize(
        ("destination", "expected"),
        [("//data", "/data"), ("///data/", "/data"), ("/data/./x/../y", "/data/y"), ("~/.aws/", "/root/.aws")],
    )
    def test_the_destination_is_returned_clean(self, source: Path, destination: str, expected: str) -> None:
        assert validate_extra_mount(f"{source}:{destination}", environ={}).volume == f"{source}:{expected}:ro"

    @pytest.mark.parametrize("destination", ["~alice/data", "~alice"], ids=["below", "bare"])
    def test_a_named_users_home_in_a_destination_is_refused(self, source: Path, destination: str) -> None:
        mount = f"{source}:{destination}"
        with pytest.raises(ValueError, match="named user's home") as raised:
            validate_extra_mount(mount, environ={})
        assert repr(mount) in str(raised.value)

    def test_a_home_destination_is_pruned_from_the_hand_over(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The hand-over walk prunes what the container mounts, so it must be the container path."""
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".aws").mkdir()
        docker = DockerDriverConfig(image=IMAGE, extra_mounts=["~/.aws:~/.aws:ro"])
        spec = _spec(tmp_path, docker=docker, environ={"HOME": str(tmp_path)})
        assert [mount.destination for mount in extra_mounts(spec)] == [f"{CONTAINER_HOME}/.aws"]

    def test_a_trailing_slash_destination_is_pruned_without_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`find -path` never matches a pattern that ends in `/`, so the prune path has none."""
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".aws").mkdir()
        docker = DockerDriverConfig(image=IMAGE, extra_mounts=["~/.aws/:~/.aws/:ro"])
        spec = _spec(tmp_path, docker=docker, environ={"HOME": str(tmp_path)})
        mounts = [mount.destination for mount in extra_mounts(spec)]
        assert mounts == [f"{CONTAINER_HOME}/.aws"]
        assert f"-path {CONTAINER_HOME}/.aws -prune" in chown_script("1000:1000", [CONTAINER_HOME], skip=mounts)

    @pytest.mark.parametrize("drive", ["C:\\Users\\me\\data", "c:/Users/me/data"], ids=["backslash", "forward-slash"])
    def test_a_windows_drive_letter_is_not_read_as_a_separator(self, drive: str) -> None:
        """The refusal must be about the missing source, not about the entry having four parts."""
        with pytest.raises(ValueError, match="does not exist on host"):
            validate_extra_mount(f"{drive}:/data", environ={})

    def test_a_bare_drive_letter_is_not_a_drive_prefix(self) -> None:
        """``C:`` with no separator is a two-part entry whose destination is relative."""
        with pytest.raises(ValueError, match="must be an absolute path"):
            validate_extra_mount("C:data", environ={})

    def test_a_credential_cannot_be_expanded_into_a_mount_path(self, source: Path) -> None:
        """The spec's mapping is the whole host environment — it must be, or `--env NAME` forwards
        nothing — so the expansion reads a credential-free view of it instead."""
        environ = {"ANTHROPIC_API_KEY": str(source), "MY_TOKEN": str(source)}
        for name in environ:
            with pytest.raises(ValueError, match="does not exist on host"):
                validate_extra_mount(f"${name}:/data", environ=environ)

    def test_a_credential_cannot_be_expanded_into_a_mount_destination(self, source: Path) -> None:
        with pytest.raises(ValueError, match="must be an absolute path"):
            validate_extra_mount(f"{source}:$SOME_SECRET", environ={"SOME_SECRET": "/data"})

    def test_an_ordinary_variable_still_expands(self, source: Path) -> None:
        """The filter is about credential-shaped NAMES, not about expansion as such."""
        assert validate_extra_mount("$DATA_DIR:/data", environ={"DATA_DIR": str(source)}).source == str(source)

    @pytest.mark.parametrize(
        ("drive", "message"),
        [("C:\\Users\\me\\data:/data:wx", "mode must be"), ("C:\\Users\\me\\data:", "empty destination")],
        ids=["bad-mode", "empty-destination"],
    )
    def test_a_drive_letter_entry_is_still_judged_on_its_other_parts(self, drive: str, message: str) -> None:
        """The drive prefix must not be read as a separator, or these refusals name the wrong thing."""
        with pytest.raises(ValueError, match=message):
            validate_extra_mount(drive, environ={})

    def test_a_unc_source_is_not_a_drive_prefix(self) -> None:
        r"""``\\host\share`` has no drive letter, so it is an ordinary two-part entry."""
        with pytest.raises(ValueError, match="does not exist on host"):
            validate_extra_mount(r"\\host\share:/data", environ={})

    def test_the_destinations_are_reported_for_the_diff_mask(self, source: Path, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, extra_mounts=[f"{source}:/data", f"{source}:/more:rw"])
        assert [mount.destination for mount in extra_mounts(_spec(tmp_path, docker=docker))] == ["/data", "/more"]

    def test_the_runs_skill_trees_are_mounted_read_only(self, tmp_path: Path) -> None:
        """One read-only mount from `docker run`, filled later by `PluginStep`."""
        spec = dataclasses.replace(_spec(tmp_path), skill_trees=tmp_path / "trees")
        assert f"{tmp_path / 'trees'}:{CONTAINER_SKILLS_DIR}:ro" in _flag_values(_argv(spec), "-v")

    def test_no_skill_trees_is_no_skills_mount(self, tmp_path: Path) -> None:
        assert not [value for value in _flag_values(_argv(_spec(tmp_path)), "-v") if CONTAINER_SKILLS_DIR in value]

    def test_the_mounts_reach_the_argv(self, source: Path, tmp_path: Path) -> None:
        docker = DockerDriverConfig(image=IMAGE, extra_mounts=[f"{source}:/data"])
        assert f"{source}:/data:ro" in _flag_values(_argv(_spec(tmp_path, docker=docker)), "-v")


class TestTheAdapterMounts:
    def test_the_two_adapter_files_are_mounted_read_only_after_the_skills(self, tmp_path: Path) -> None:
        adapter = AdapterFiles(package_dir=tmp_path / "coder_eval_adapter", module_file=tmp_path / "plugin/adapter.py")
        spec = dataclasses.replace(_spec(tmp_path), skill_trees=tmp_path / "trees", adapter=adapter)
        volumes = _flag_values(_argv(spec), "-v")
        skills = volumes.index(f"{tmp_path / 'trees'}:{CONTAINER_SKILLS_DIR}:ro")
        assert volumes[skills + 1 : skills + 3] == [
            f"{tmp_path / 'coder_eval_adapter'}:{CONTAINER_ADAPTER_DIR}/coder_eval_adapter:ro",
            f"{tmp_path / 'plugin/adapter.py'}:{CONTAINER_ADAPTER_DIR}/adapter.py:ro",
        ]

    def test_a_relative_adapter_path_is_mounted_by_its_absolute_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        adapter = AdapterFiles(package_dir=Path("pkg"), module_file=Path("adapter.py"))
        volumes = _flag_values(_argv(dataclasses.replace(_spec(tmp_path), adapter=adapter)), "-v")
        assert f"{tmp_path / 'pkg'}:{CONTAINER_ADAPTER_DIR}/coder_eval_adapter:ro" in volumes

    def test_no_adapter_is_no_adapter_mount(self, tmp_path: Path) -> None:
        assert not [value for value in _flag_values(_argv(_spec(tmp_path)), "-v") if CONTAINER_ADAPTER_DIR in value]


class TestTheVendorMount:
    def test_the_vendor_dir_is_mounted_read_only_after_the_adapter(self, tmp_path: Path) -> None:
        adapter = AdapterFiles(package_dir=tmp_path / "coder_eval_adapter", module_file=tmp_path / "plugin/adapter.py")
        spec = dataclasses.replace(_spec(tmp_path), adapter=adapter, vendor_dir=tmp_path / "node_modules")
        volumes = _flag_values(_argv(spec), "-v")
        module = volumes.index(f"{tmp_path / 'plugin/adapter.py'}:{CONTAINER_ADAPTER_DIR}/adapter.py:ro")
        assert volumes[module + 1] == f"{tmp_path / 'node_modules'}:{CONTAINER_VENDOR_DIR}/node_modules:ro"

    def test_a_vendor_dir_that_holds_home_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        (tmp_path / "home" / "node_modules").mkdir(parents=True)
        (tmp_path / "link").symlink_to(tmp_path / "home")
        for vendor_dir in (
            tmp_path,
            tmp_path / "home",
            Path("/"),
            tmp_path / "home" / "node_modules" / "..",
            tmp_path / "link",
        ):
            with pytest.raises(BuildError, match="vendor dir"):
                _argv(dataclasses.replace(_spec(tmp_path), vendor_dir=vendor_dir))

    def test_a_vendor_dir_under_home_is_mounted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every documented install is under HOME: only HOME itself and its parents are refused."""
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        vendor = tmp_path / "home" / "sdk" / "node_modules"
        volumes = _flag_values(_argv(dataclasses.replace(_spec(tmp_path), vendor_dir=vendor)), "-v")
        assert f"{vendor}:{CONTAINER_VENDOR_DIR}/node_modules:ro" in volumes

    def test_no_vendor_dir_is_no_vendor_mount(self, tmp_path: Path) -> None:
        assert not [value for value in _flag_values(_argv(_spec(tmp_path)), "-v") if CONTAINER_VENDOR_DIR in value]

    def test_a_relative_vendor_dir_is_mounted_by_its_absolute_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        volumes = _flag_values(_argv(dataclasses.replace(_spec(tmp_path), vendor_dir=Path("node_modules"))), "-v")
        assert f"{tmp_path / 'node_modules'}:{CONTAINER_VENDOR_DIR}/node_modules:ro" in volumes

    def test_an_extra_mount_cannot_shadow_the_vendor_dir(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="shadows a framework-owned mount"):
            validate_extra_mount(f"{tmp_path}:{CONTAINER_VENDOR_DIR}", environ={})


OLD_SWEEP_1234 = (
    'spare="1 1234 $$"; killed=""; pass=0; while :; do pids=$(ps -o pid= -A) || exit 1; new=""; '
    'for p in $pids; do case " $spare $killed " in *" $p "*) continue;; esac; '
    'kill -9 "$p" 2>/dev/null && new="$new $p"; done; [ -z "$new" ] && break; '
    'killed="$killed$new"; pass=$((pass + 1)); if [ "$pass" -ge 5 ]; then '
    'echo "still killing after 5 passes:$new" >&2; echo $killed; exit 1; fi; done; echo $killed'
)
"""`sweep_script(1234)` before a spared process existed, recorded byte for byte."""


class TestTheSparedProcess:
    def test_no_spared_process_leaves_the_sweep_unchanged(self) -> None:
        assert sweep_script(1234) == OLD_SWEEP_1234
        assert sweep_script(1234, None) == OLD_SWEEP_1234

    def test_the_spared_pid_joins_the_spare_set_only_when_its_ticks_match(self) -> None:
        script = sweep_script(1234, (4321, "777"))
        guard = '[ "$(cut -d\\  -f22 /proc/4321/stat 2>/dev/null)" = 777 ] && spare="$spare 4321"; '
        assert script == OLD_SWEEP_1234.replace('spare="1 1234 $$"; ', f'spare="1 1234 $$"; {guard}')

    def test_the_ticks_are_quoted(self) -> None:
        assert "= 'a b' ]" in sweep_script(None, (4321, "a b"))


class TestTheAgentUser:
    def test_root_adds_no_flag(self) -> None:
        assert agent_user_flags("root") == []

    def test_a_uid_is_also_the_group(self) -> None:
        """A bare uid gets gid 0, root's group."""
        assert agent_user_flags(1000) == ["--user", "1000:1000"]


class TestTheExecArgv:
    """`exec_argv`: the one `docker exec` builder of `exec_stream`."""

    def test_root_is_the_container_at_the_working_dir(self) -> None:
        assert exec_argv("c1", cwd="/work", user_flags=agent_user_flags("root"), env_flags=[]) == [
            "exec",
            "-i",
            "-w",
            "/work",
            "c1",
        ]

    def test_a_uid_runs_as_the_uid_before_the_working_dir(self) -> None:
        argv = exec_argv("c1", cwd="/work", user_flags=agent_user_flags(1000), env_flags=["--env-file", "/s/o.env"])
        assert argv == ["exec", "-i", "--user", "1000:1000", "-w", "/work", "--env-file", "/s/o.env", "c1"]

    def test_no_overlay_value_is_a_token(self, tmp_path: Path) -> None:
        overlay = {"MARK": "the-overlay-value"}
        with env_file(overlay, tmp_path, keep=False) as flags:
            argv = exec_argv("c1", cwd="/work", user_flags=[], env_flags=flags)
        assert not any("MARK" in token or "the-overlay-value" in token for token in argv)
        assert argv == ["exec", "-i", "-w", "/work", *flags, "c1"]


class TestTheChownScript:
    def test_the_hand_over_command_is_exactly_the_spikes(self) -> None:
        script = chown_script("1000:1000", ["/work", "/root"], ["/opt/coder-eval/scratch/recorder/log"])
        tree = (
            "-xdev ! \\( -user 1000 -group 1000 \\) \\( -type d -o -type l -o -type f -links 1 \\) "
            "-exec chown -h 1000:1000 {} +"
        )
        report = "printf '%s\\n' \"$e\" | grep -v 'No such file or directory' >&2 && exit 1"
        tolerant = f" 2>&1 >/dev/null) || {{ {report}; }}; "
        checks = (
            "[ -d /work ] || { echo '/work: not a directory' >&2; exit 1; }; "
            "[ -d /root ] || { echo '/root: not a directory' >&2; exit 1; }; "
        )
        assert script == (
            f"{checks}e=$(find /work {tree}{tolerant}e=$(find /root {tree}{tolerant}"
            "e=$(if [ -f /opt/coder-eval/scratch/recorder/log ] && [ ! -L /opt/coder-eval/scratch/recorder/log ]; "
            f"then chown 1000:1000 /opt/coder-eval/scratch/recorder/log; fi{tolerant}true"
        )

    @pytest.mark.parametrize(
        ("roots", "files"),
        [(["/"], []), (["/work"], ["/"]), (["//"], []), (["/work/.."], []), (["/."], [])],
        ids=["root", "file", "double-slash", "dot-dot", "dot"],
    )
    def test_slash_is_refused(self, roots: list[str], files: list[str]) -> None:
        with pytest.raises(ValueError, match="refusing to chown /"):
            chown_script("1000:1000", roots, files)

    def test_every_path_is_quoted(self) -> None:
        awkward = "/work/it's a dir"
        script = chown_script("1000:1000", [awkward], [awkward + "/log"])
        assert f"find {shlex.quote(awkward)} -xdev" in script
        assert f"chown 1000:1000 {shlex.quote(awkward + '/log')};" in script

    def test_a_mount_under_a_root_is_pruned(self) -> None:
        """A bind mount under HOME is the host's, read-only or not: the walk leaves it alone."""
        script = chown_script("1000:1000", ["/root"], skip=["/root/.aws"])
        assert "find /root -xdev -path /root/.aws -prune -o ! \\( -user 1000" in script

    def test_an_entry_already_owned_by_the_target_is_skipped(self) -> None:
        """Both halves of the owner: an entry of the right uid but another group is still chowned."""
        script = chown_script("501:20", ["/work", "/root"])
        assert script.count("! \\( -user 501 -group 20 \\) \\( -type d") == 2


def _run_with_fake_chown(tmp_path: Path, body: str, script: str) -> subprocess.CompletedProcess[str]:
    """Run ``script`` with a `chown` on PATH whose loop over its arguments is ``body``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "chown"
    fake.write_text(f'#!/bin/sh\nfail=0\nfor arg in "$@"; do\n{body}\ndone\nexit $fail\n', encoding="utf-8")
    fake.chmod(0o755)
    return subprocess.run(
        [POSIX_SHELL, "-c", script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        timeout=30,
        check=False,
    )


def _tree(root: Path, *names: str) -> Path:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x", encoding="utf-8")
    return root


class TestTheChownScriptInAShell:
    """The script's exit code under a host `sh`, with a `chown` that fails as the test asks."""

    def test_a_vanished_entry_does_not_fail_the_script(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path / "tree", "a", "b")
        body = 'case "$arg" in */a) echo "chown: $arg: No such file or directory" >&2; fail=1;; esac'
        done = _run_with_fake_chown(tmp_path, body, chown_script(NOBODYS, [str(tree)]))
        assert done.returncode == 0, done.stderr

    def test_a_real_error_still_fails_the_script_and_is_reported(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path / "tree", "a", "b")
        body = (
            'case "$arg" in */a) echo "chown: $arg: No such file or directory" >&2; fail=1;; '
            '*/b) echo "chown: $arg: Operation not permitted" >&2; fail=1;; esac'
        )
        done = _run_with_fake_chown(tmp_path, body, chown_script(NOBODYS, [str(tree)]))
        assert done.returncode == 1
        assert "Operation not permitted" in done.stderr
        assert "No such file or directory" not in done.stderr

    def test_a_failure_with_no_message_still_fails_the_script(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path / "tree", "a")
        done = _run_with_fake_chown(tmp_path, "fail=1", chown_script(NOBODYS, [str(tree)]))
        assert done.returncode == 1

    def test_a_missing_root_fails_the_script(self, tmp_path: Path) -> None:
        """`find` says ENOENT for a missing root too; that is a wrong root, not a vanished entry."""
        done = _run_with_fake_chown(tmp_path, "fail=0", chown_script(NOBODYS, [str(tmp_path / "missing")]))
        assert done.returncode == 1
        assert "not a directory" in done.stderr

    def test_a_failed_first_root_stops_the_second(self, tmp_path: Path) -> None:
        first, second = _tree(tmp_path / "first", "a"), _tree(tmp_path / "second", "b")
        seen = tmp_path / "seen.txt"
        body = (
            f'echo "$arg" >> {shlex.quote(str(seen))}; '
            'case "$arg" in */first/a) echo "chown: $arg: Operation not permitted" >&2; fail=1;; esac'
        )
        done = _run_with_fake_chown(tmp_path, body, chown_script(NOBODYS, [str(first), str(second)]))
        assert done.returncode == 1
        assert str(first / "a") in seen.read_text(encoding="utf-8")
        assert str(second) not in seen.read_text(encoding="utf-8")


DEADLINE = 1700000000
"""A deadline in epoch seconds: long past, so a guard that runs on the host clock exits 124."""

WRAPPER_GUARD = late_start_guard(DEADLINE, date=f"{CONTAINER_GRADER_DIR}/date")
"""The wrapper's first statement: the grader layer's ``date``, which the host does not have."""


def _path_under_the_wrapper(path_prepend: list[str]) -> str:
    """The PATH a command sees when the real wrapper script, its guard removed, starts it on the
    host shell. The guard is cut whole: it holds a ``; `` inside its braces."""
    _, flag, script, *positional = wrapper_argv(path_prepend, deadline=DEADLINE)
    unguarded = script.removeprefix(f"{WRAPPER_GUARD}; ")
    assert unguarded != script
    done = subprocess.run(
        [POSIX_SHELL, flag, unguarded, *positional, "printenv", "PATH"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={"PATH": "/usr/bin:/bin"},
        timeout=30,
        check=True,
    )
    return done.stdout.strip()


class TestTheWrapperPath:
    def test_an_empty_prepend_adds_no_empty_entry(self) -> None:
        """An empty PATH entry is the current directory, which is the agent's workspace."""
        path = _path_under_the_wrapper([])
        assert path == "/usr/bin:/bin"
        assert "" not in path.split(":")

    def test_a_prepend_goes_in_front(self) -> None:
        assert _path_under_the_wrapper(["/opt/a", "/opt/b"]) == "/opt/a:/opt/b:/usr/bin:/bin"

    def test_the_handshake_reads_the_start_time_with_the_graders_cut(self) -> None:
        """The prepend comes from the workspace, so a bare `cut` could be the agent's."""
        script = wrapper_argv(["/work/node_modules/.bin"], deadline=DEADLINE)[2]
        assert f"$({CONTAINER_GRADER_DIR}/cut -d" in script
        assert "$(cut " not in script


class TestTheWrapperGuard:
    """The agent's wrapper takes the grader's late-start guard (ADR 0010#late-grader-start-does-nothing)."""

    def test_the_guard_is_the_first_statement_and_reads_the_graders_date(self) -> None:
        """Before the PATH prepend, so no `date` of the workspace can answer it."""
        script = wrapper_argv(["/work/mocks"], deadline=DEADLINE)[2]
        assert script.startswith(f'{WRAPPER_GUARD}; if [ -n "$1" ]; then PATH=')
        assert f'"$({CONTAINER_GRADER_DIR}/date +%s)" -lt {DEADLINE}' in WRAPPER_GUARD
        assert script.index(LATE_START_MARK) < script.index(PID_MARK) < script.index('exec "$@"')

    @pytest.mark.parametrize(("deadline", "code"), [(DEADLINE, 124), (2**40, 0)], ids=["late", "in time"])
    def test_a_guard_past_its_deadline_says_so_and_exits_124(self, deadline: int, code: int) -> None:
        done = subprocess.run(
            [POSIX_SHELL, "-c", f"{late_start_guard(deadline, date='date')}; echo ran"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert done.returncode == code
        assert (done.stderr.strip(), done.stdout.strip()) == ((LATE_START_MARK, "") if code else ("", "ran"))


class TestTheGraderExec:
    """One argv for a script on the grader layer: its PATH is the grader directory and nothing else."""

    GUARD = f'[ "$(date +%s)" -lt 1700000000 ] || {{ echo {shlex.quote(LATE_START_MARK)} >&2; exit 124; }}; '
    """What a script that starts at or after the deadline 1700000000 does: it says so and exits 124."""

    def test_without_a_user_it_runs_as_the_container_s_default(self) -> None:
        assert grader_exec_argv("box", "cat /x", deadline=1700000000) == (
            "exec",
            "box",
            GRADER_SH,
            "-c",
            f"PATH={CONTAINER_GRADER_DIR}; export PATH; {self.GUARD}cat /x",
        )

    def test_a_user_goes_before_the_container(self) -> None:
        argv = grader_exec_argv("box", "chown 1000:1000 /home", user=("-u", "0"), deadline=1700000000)
        assert argv[:4] == ("exec", "-u", "0", "box")
        assert argv[-1] == f"PATH={CONTAINER_GRADER_DIR}; export PATH; {self.GUARD}chown 1000:1000 /home"
