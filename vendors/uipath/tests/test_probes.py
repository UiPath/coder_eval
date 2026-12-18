"""The ``uip`` version probes over a local environment: the manifest first, the CLI's stdout second.

The manifest cases run on both arms of `read_manifests`: this process's reads, and the shell
script a container runs. The orchestrator's refresh and the batch override are the pipeline's;
the sandbox plumbing is tested by the `PluginToolsStep` cases in ``test_steps.py``.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from uipath_trees import CHMOD_LOCKS, POSIX_SHELL_ONLY, locked, make_fake_uip, make_tool_plugin, record_commands

from coder_eval.spi import CommandResult, Environment
from coder_eval.testing.conformance import ContainerShapedEnvironment, conformance_environment, write_program
from coder_eval_uipath.probes import (
    cli_version_from_manifest,
    looks_like_version,
    read_manifests,
    runtime_uip_versions,
    tool_plugin_versions,
    uip_version,
)


@pytest.fixture(
    params=[
        pytest.param({}, id="host"),
        pytest.param({"driver": ContainerShapedEnvironment}, id="container", marks=POSIX_SHELL_ONLY),
    ]
)
async def either_env(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Environment]:
    """A started environment over ``tmp_path``, once for each arm of `read_manifests`."""
    async with conformance_environment(tmp_path, **request.param) as environment:
        yield environment


@pytest.fixture
async def container_env(tmp_path: Path) -> AsyncIterator[Environment]:
    async with conformance_environment(tmp_path, driver=ContainerShapedEnvironment) as environment:
        yield environment


class TestRuntimeUipVersions:
    async def test_resolves_via_the_explicit_dir_and_prepend(self, env: Environment, tmp_path: Path) -> None:
        """Versions come from the given plugin dir and the prepend, never the process environment."""
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version="1.2.0-alpha.20260605")
        make_fake_uip(tmp_path / "bin", ["1.2.0-alpha.20260605.9999"])
        out = await runtime_uip_versions(env, str(tools_dir), [str(tmp_path / "bin")])
        assert out == {"cli": "1.2.0-alpha.20260605.9999", "maestro-tool": "1.2.0-alpha.20260605"}

    async def test_missing_uip_is_left_out(self, env: Environment, tmp_path: Path) -> None:
        """An empty prepend measures no CLI, without falling back to the host's PATH (R04)."""
        assert await runtime_uip_versions(env, None, [str(tmp_path / "empty")]) == {}

    async def test_none_dir_does_not_discover_host_plugins(self, env: Environment, tmp_path: Path) -> None:
        """No plugin dir means no tool plugins, even when the host's own tree would have some."""
        host_tools = tmp_path / "host" / "node_modules" / "@uipath"
        make_tool_plugin(host_tools, "maestro-tool", name="@uipath/maestro-tool", version="9.9.9-host")
        out = await runtime_uip_versions(env, None, [str(tmp_path / "empty")])
        assert out == {}

    async def test_prefers_the_manifest_over_stdout(self, env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version="1.196.0-alpha.20260605.7426")
        make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version="1.196.0-alpha.20260605.7426")
        make_fake_uip(tmp_path / "bin", ["9.9.9-stale-stdout"])
        out = await runtime_uip_versions(env, str(tools_dir), [str(tmp_path / "bin")])
        assert out["cli"] == "1.196.0-alpha.20260605.7426"
        assert out["maestro-tool"] == "1.196.0-alpha.20260605.7426"

    async def test_falls_back_to_stdout_without_a_manifest(self, env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        tools_dir.mkdir(parents=True)
        make_fake_uip(tmp_path / "bin", ["1.2.0-alpha.20260604.7394"])
        out = await runtime_uip_versions(env, str(tools_dir), [str(tmp_path / "bin")])
        assert out["cli"] == "1.2.0-alpha.20260604.7394"


class TestLooksLikeVersion:
    @pytest.mark.parametrize(
        "value",
        [
            "1.196.0-alpha.20260605.7426",
            "1.2.0-alpha.20260604.7394",
            "1.1.0-alpha.20260519.7220",
            "1.196.0",
            "v1.2.0",
            "  1.2.0  ",
        ],
    )
    def test_accepts_real_versions(self, value: str) -> None:
        assert looks_like_version(value)

    @pytest.mark.parametrize(
        "value",
        ['{"Result": "Success"}', "[]", "unknown", "", "1.2", "not a version", None, [], {"Result": "Success"}],
    )
    def test_rejects_junk(self, value: object) -> None:
        assert not looks_like_version(value)


class TestUipVersion:
    async def test_a_json_envelope_alone_is_no_version(self, env: Environment, tmp_path: Path) -> None:
        make_fake_uip(tmp_path / "bin", ['{"Result": "Success"}'])
        assert await uip_version(env, [str(tmp_path / "bin")]) is None

    async def test_the_version_after_a_sync_envelope_still_wins(self, env: Environment, tmp_path: Path) -> None:
        make_fake_uip(tmp_path / "bin", ['{"Result": "Success", "Code": "VersionSync"}', "1.196.0-alpha.20260605.7426"])
        assert await uip_version(env, [str(tmp_path / "bin")]) == "1.196.0-alpha.20260605.7426"

    async def test_no_uip_is_no_version(self, env: Environment, tmp_path: Path) -> None:
        assert await uip_version(env, [str(tmp_path / "nowhere")]) is None

    async def test_the_overlay_reaches_the_probe(self, env: Environment, tmp_path: Path) -> None:
        """The fallback must not start the version sync on tempdir (arch#uipath)."""
        source = "import os\nif os.environ.get('UIPATH_CLI_DISABLE_VERSION_SYNC') == '1':\n    print('1.2.3')\n"
        write_program(tmp_path / "bin", "uip", source)
        prepend = [str(tmp_path / "bin")]
        assert await uip_version(env, prepend, overlay={"UIPATH_CLI_DISABLE_VERSION_SYNC": "1"}) == "1.2.3"
        assert await uip_version(env, prepend) is None


async def _cli(env: Environment, tools_dir: Path) -> str | None:
    return cli_version_from_manifest(await read_manifests(env, str(tools_dir)))


async def _tools(env: Environment, tools_dir: Path) -> dict[str, str]:
    return tool_plugin_versions(await read_manifests(env, str(tools_dir)))


class TestCliVersionFromManifest:
    async def test_reads_the_cli_package_json(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version="1.2.0-alpha.20260604.7394")
        assert await _cli(either_env, tools_dir) == "1.2.0-alpha.20260604.7394"

    async def test_none_when_absent_or_junk(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        assert await _cli(either_env, tools_dir) is None
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version="not-a-version")
        assert await _cli(either_env, tools_dir) is None

    async def test_a_garbled_manifest_is_none(self, either_env: Environment, tmp_path: Path) -> None:
        cli_dir = tmp_path / "node_modules" / "@uipath" / "cli"
        cli_dir.mkdir(parents=True)
        (cli_dir / "package.json").write_text("{not json", encoding="utf-8")
        assert await _cli(either_env, cli_dir.parent) is None

    async def test_a_linked_cli_directory_is_still_read(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tmp_path / "outside", "cli", name="@uipath/cli", version="3.0.0")
        tools_dir.mkdir(parents=True)
        (tools_dir / "cli").symlink_to(tmp_path / "outside" / "cli", target_is_directory=True)
        assert await _cli(either_env, tools_dir) == "3.0.0"


class TestToolPluginVersions:
    async def test_every_tool_manifest_is_read_by_its_short_name(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version="1.0.0")
        make_tool_plugin(tools_dir, "apps-tool", name="@uipath/apps-tool", version="2.0.0")
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version="3.0.0")
        assert await _tools(either_env, tools_dir) == {"apps-tool": "2.0.0", "maestro-tool": "1.0.0"}

    async def test_a_manifest_without_a_version_is_left_out(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version=None)
        make_tool_plugin(tools_dir, "apps-tool", name="@uipath/apps-tool", version="2.0.0")
        assert await _tools(either_env, tools_dir) == {"apps-tool": "2.0.0"}

    async def test_every_manifest_without_a_version_is_an_empty_result(
        self, either_env: Environment, tmp_path: Path
    ) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version=None)
        assert await _tools(either_env, tools_dir) == {}

    async def test_a_directory_whose_manifest_names_something_else_is_skipped(
        self, either_env: Environment, tmp_path: Path
    ) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "odd-tool", name="@uipath/not-a-plugin", version="1.0.0")
        assert await _tools(either_env, tools_dir) == {}

    async def test_a_missing_directory_is_empty(self, either_env: Environment, tmp_path: Path) -> None:
        assert await _tools(either_env, tmp_path / "nowhere") == {}

    async def test_a_symlinked_tool_directory_is_skipped(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tmp_path / "outside", "linked-tool", name="@uipath/linked-tool", version="1.0.0")
        tools_dir.mkdir(parents=True)
        (tools_dir / "linked-tool").symlink_to(tmp_path / "outside" / "linked-tool", target_is_directory=True)
        assert await _tools(either_env, tools_dir) == {}

    async def test_a_package_json_that_is_a_link_to_a_file_is_read(
        self, either_env: Environment, tmp_path: Path
    ) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tmp_path / "outside", "a-tool", name="@uipath/a-tool", version="1.0.0")
        (tools_dir / "a-tool").mkdir(parents=True)
        (tools_dir / "a-tool" / "package.json").symlink_to(tmp_path / "outside" / "a-tool" / "package.json")
        assert await _tools(either_env, tools_dir) == {"a-tool": "1.0.0"}

    async def test_a_directory_name_with_a_space_is_read(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "sp ace-tool", name="@uipath/sp ace-tool", version="1.0.0")
        assert await _tools(either_env, tools_dir) == {"sp ace-tool": "1.0.0"}

    async def test_a_nested_package_json_is_not_a_tool(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir / "a-tool", "sub", name="@uipath/a-tool", version="1.0.0")
        assert await _tools(either_env, tools_dir) == {}


class TestTheManifestTree:
    async def test_the_cli_comes_first_then_each_tool_by_name(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        for directory in ("maestro-tool", "apps-tool", "cli"):
            make_tool_plugin(tools_dir, directory, name=f"@uipath/{directory}", version="1.0.0")
        assert list(await read_manifests(either_env, str(tools_dir))) == ["cli", "apps-tool", "maestro-tool"]

    async def test_a_tools_dir_that_is_a_file_is_empty(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        tools_dir.parent.mkdir(parents=True)
        tools_dir.write_text("not a directory", encoding="utf-8")
        assert await read_manifests(either_env, str(tools_dir)) == {}

    async def test_a_hidden_tool_directory_is_skipped(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, ".hidden-tool", name="@uipath/hidden-tool", version="1.0.0")
        assert await read_manifests(either_env, str(tools_dir)) == {}

    async def test_a_manifest_that_is_not_a_file_is_skipped(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        (tools_dir / "a-tool" / "package.json").mkdir(parents=True)
        (tools_dir / "cli").mkdir()
        (tools_dir / "cli" / "package.json").symlink_to(tmp_path / "gone.json")
        assert await read_manifests(either_env, str(tools_dir)) == {}

    async def test_a_manifest_that_is_not_utf8_is_still_read(self, either_env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        (tools_dir / "a-tool").mkdir(parents=True)
        text = json.dumps({"name": "@uipath/a-tool", "version": "1.0.0", "note": "@@"})
        (tools_dir / "a-tool" / "package.json").write_bytes(text.encode().replace(b"@@", b"\xff"))
        assert await _tools(either_env, tools_dir) == {"a-tool": "1.0.0"}

    @CHMOD_LOCKS
    async def test_a_tool_directory_that_cannot_be_entered_is_skipped(
        self, either_env: Environment, tmp_path: Path
    ) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "a-tool", name="@uipath/a-tool", version="1.0.0")
        make_tool_plugin(tools_dir, "locked-tool", name="@uipath/locked-tool", version="2.0.0")
        with locked(tools_dir / "locked-tool"):
            assert await _tools(either_env, tools_dir) == {"a-tool": "1.0.0"}

    async def test_a_relative_tools_dir_is_under_the_workspace(
        self, either_env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The environment's commands run in the workspace, so that is where a relative path starts."""
        relative = Path("rel", "node_modules", "@uipath")
        make_tool_plugin(Path(either_env.workspace_root) / relative, "a-tool", name="@uipath/a-tool", version="1.0.0")
        make_tool_plugin(tmp_path / "cwd" / relative, "b-tool", name="@uipath/b-tool", version="2.0.0")
        monkeypatch.chdir(tmp_path / "cwd")
        assert await _tools(either_env, relative) == {"a-tool": "1.0.0"}


class TestOnTheHost:
    """A local environment reads the manifests in this process (ADR 0010#local-step-reads-host)."""

    async def test_the_manifests_are_read_without_a_command(
        self, env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version="3.0.0")
        make_tool_plugin(tools_dir, "a-tool", name="@uipath/a-tool", version="1.0.0")
        make_tool_plugin(tmp_path / "outside", "linked-tool", name="@uipath/linked-tool", version="2.0.0")
        (tools_dir / "linked-tool").symlink_to(tmp_path / "outside" / "linked-tool", target_is_directory=True)
        commands = record_commands(env, monkeypatch)
        assert await read_manifests(env, str(tools_dir)) == {
            "cli": {"name": "@uipath/cli", "version": "3.0.0"},
            "a-tool": {"name": "@uipath/a-tool", "version": "1.0.0"},
        }
        assert commands == []

    async def test_a_manifest_that_cannot_be_read_is_an_empty_entry(
        self, env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As the script's ``cat`` that fails: the entry is there, and it is ``{}``."""
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "a-tool", name="@uipath/a-tool", version="1.0.0")
        refused = tools_dir / "a-tool" / "package.json"
        read_bytes = Path.read_bytes

        def refusing(path: Path) -> bytes:
            if path == refused:
                raise PermissionError(path)
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", refusing)
        assert await read_manifests(env, str(tools_dir)) == {"a-tool": {}}


class TestOneCommand:
    @POSIX_SHELL_ONLY
    async def test_in_a_container_the_manifests_are_read_in_one_command(
        self, container_env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version="3.0.0")
        make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version="1.0.0")
        make_tool_plugin(tools_dir, "apps-tool", name="@uipath/apps-tool", version="2.0.0")
        commands = record_commands(container_env, monkeypatch)
        out = await runtime_uip_versions(container_env, str(tools_dir), [str(tmp_path / "empty")])
        assert out == {"cli": "3.0.0", "apps-tool": "2.0.0", "maestro-tool": "1.0.0"}
        assert len(commands) == 1


class TestAFailedCommandIsNoVersion:
    """A timeout or a failed spawn is a result with no exit code (the ``exec`` contract); the metadata stays empty."""

    @pytest.mark.parametrize(
        "failed",
        [
            CommandResult(command="sh", exit_code=None, error="timed out"),
            CommandResult(command="sh", exit_code=2, stdout="cli/package.json\0{}\0"),
        ],
        ids=["timeout", "nonzero"],
    )
    async def test_a_failed_command_reads_no_manifest(
        self, container_env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: CommandResult
    ) -> None:
        tools_dir = tmp_path / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version="1.0.0")

        async def failing(cmd: str | Sequence[str], **_: Any) -> CommandResult:
            return failed

        monkeypatch.setattr(container_env, "exec", failing)
        assert await read_manifests(container_env, str(tools_dir)) == {}
