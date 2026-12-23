"""`PluginToolsStep`: where the plugin-tools directory comes from, and what the build learns from it."""

from __future__ import annotations

import logging
import os
from pathlib import Path, PurePosixPath

import pytest
from uipath_trees import (
    CHMOD_LOCKS,
    POSIX_SHELL_ONLY,
    WHICH_SEARCHES_CWD,
    locked,
    make_fake_uip,
    make_tool_plugin,
    record_commands,
)

from coder_eval.spi import Environment, WorkspaceBuild
from coder_eval.testing.conformance import ContainerShapedEnvironment, conformance_environment, write_program
from coder_eval_uipath.steps import (
    HOME_PLUGINS,
    PLUGIN_TOOLS_DIR,
    REMEDIATE_HOME_PLUGINS,
    VERSION_SYNC_OFF,
    PluginToolsStep,
    plugin_tools_dir_of_uip,
)


def _build(tmp_path: Path, *, home: str | None = None, prepend: list[str] | None = None) -> WorkspaceBuild:
    return WorkspaceBuild(
        root=PurePosixPath(tmp_path / "workspace"),
        scratch=PurePosixPath(tmp_path / "scratch"),
        ignore=frozenset(),
        path_prepend=prepend or [],
        home=home,
    )


CLI_MANIFEST_VERSION = "1.2.0"
"""What the fake install's ``@uipath/cli/package.json`` says."""

UIP_PRINTS = "1.2.1"
"""What the fake ``uip --version`` prints: another value, so a test tells the two sources apart."""


def _install(tmp_path: Path, *, cli_manifest: bool = True) -> tuple[Path, Path]:
    """A bun-style install: ``uip`` is a symlink into ``@uipath/cli/dist``. Returns (tools_dir, bin_dir)."""
    tools_dir = tmp_path / "install" / "node_modules" / "@uipath"
    if cli_manifest:
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version=CLI_MANIFEST_VERSION)
    make_tool_plugin(tools_dir, "maestro-tool", name="@uipath/maestro-tool", version="1.2.0-alpha.1")
    real = make_fake_uip(tools_dir / "cli" / "dist", [UIP_PRINTS])
    bin_dir = tmp_path / "install" / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    Path(bin_dir / real.name).symlink_to(real)
    return tools_dir, bin_dir


class _ResolvesNothing(ContainerShapedEnvironment):
    """A container whose `realpath` resolved nothing, as busybox ``readlink -f`` past its depth."""

    async def realpath(self, path: str) -> str:
        raise FileNotFoundError(path)


def _echo_the_sync_switch(tools_dir: Path) -> None:
    """The installed ``uip`` prints a version that carries ``UIPATH_CLI_DISABLE_VERSION_SYNC``."""
    source = f"import os\nprint('1.2.1-sync' + os.environ.get({VERSION_SYNC_OFF!r}, ''))\n"
    write_program(tools_dir / "cli" / "dist", "uip", source)


class TestTheWalkFromUip:
    async def test_the_symlinked_uip_is_resolved_to_its_tree(self, env: Environment, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        found = await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(bin_dir)]))
        assert found == tools_dir.resolve().as_posix()

    @POSIX_SHELL_ONLY
    async def test_in_a_container_a_uip_nothing_resolved_is_none(self, tmp_path: Path) -> None:
        """A ``uip`` whose real path the environment could not read is no tree, as an absent ``uip`` is."""
        _, bin_dir = _install(tmp_path)
        async with conformance_environment(tmp_path, driver=_ResolvesNothing) as env:
            assert await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(bin_dir)])) is None

    async def test_no_uip_is_none(self, env: Environment, tmp_path: Path) -> None:
        assert await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(tmp_path / "empty")])) is None

    async def test_a_uip_outside_a_node_modules_tree_is_none(self, env: Environment, tmp_path: Path) -> None:
        make_fake_uip(tmp_path / "bin", ["1.0.0"])
        assert await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(tmp_path / "bin")])) is None

    async def test_a_uip_in_the_cli_package_is_found_on_the_prepend(self, env: Environment, tmp_path: Path) -> None:
        tools_dir = tmp_path / "prefix" / "node_modules" / "@uipath"
        uip = make_fake_uip(tools_dir / "cli" / "bin", [UIP_PRINTS])
        found = await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(uip.parent)]))
        assert found == tools_dir.resolve().as_posix()


class TestOnTheHost:
    """A local environment is searched in this process, never in the host's shell (ADR 0010#local-step-reads-host)."""

    async def test_the_npm_windows_layout_resolves(self, env: Environment, tmp_path: Path) -> None:
        """npm on Windows puts ``uip.cmd`` beside ``node_modules``, outside the package it starts."""
        prefix = tmp_path / "npm"
        tools_dir = prefix / "node_modules" / "@uipath"
        make_tool_plugin(tools_dir, "cli", name="@uipath/cli", version=CLI_MANIFEST_VERSION)
        make_fake_uip(prefix, [UIP_PRINTS])
        build = _build(tmp_path, prepend=[str(prefix)])
        await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: tools_dir.as_posix(), VERSION_SYNC_OFF: "1"}
        assert build.tool_plugins == {"cli": CLI_MANIFEST_VERSION}

    async def test_the_tree_uip_resolves_into_comes_before_a_sibling(self, env: Environment, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        (bin_dir / "node_modules" / "@uipath").mkdir(parents=True)
        found = await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(bin_dir)]))
        assert found == tools_dir.resolve().as_posix()

    async def test_a_sibling_that_is_a_file_is_no_tree(self, env: Environment, tmp_path: Path) -> None:
        prefix = tmp_path / "npm"
        make_fake_uip(prefix, [UIP_PRINTS])
        (prefix / "node_modules").mkdir()
        (prefix / "node_modules" / "@uipath").write_text("not a directory", encoding="utf-8")
        assert await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(prefix)])) is None

    async def test_the_step_sends_no_command(
        self, env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        commands = record_commands(env, monkeypatch)
        build = _build(tmp_path, prepend=[str(bin_dir)])
        await PluginToolsStep().apply(env, build)
        assert build.env_overlay[PLUGIN_TOOLS_DIR] == tools_dir.resolve().as_posix()
        assert commands == []

    async def test_a_pin_is_judged_without_a_command(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pinned = tmp_path / "pinned" / "node_modules" / "@uipath"
        make_tool_plugin(pinned, "cli", name="@uipath/cli", version=CLI_MANIFEST_VERSION)
        async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: str(pinned)}) as env:
            commands = record_commands(env, monkeypatch)
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay[PLUGIN_TOOLS_DIR] == str(pinned)
        assert commands == []

    @WHICH_SEARCHES_CWD
    async def test_an_empty_path_entry_does_not_search_this_process_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, bin_dir = _install(tmp_path)
        monkeypatch.chdir(bin_dir)
        async with conformance_environment(tmp_path, environ={"PATH": ""}) as env:
            found = await plugin_tools_dir_of_uip(env, _build(tmp_path, prepend=[str(tmp_path / "empty")]))
        assert found is None

    async def test_a_relative_pin_is_not_judged_from_this_process_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        relative = Path("rel", "node_modules", "@uipath")
        make_tool_plugin(tmp_path / "cwd" / relative, "a-tool", name="@uipath/a-tool", version="1.0.0")
        monkeypatch.chdir(tmp_path / "cwd")
        async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: relative.as_posix()}) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}

    async def test_a_relative_pin_is_judged_and_read_under_the_workspace(self, tmp_path: Path) -> None:
        relative = Path("rel", "node_modules", "@uipath")
        async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: relative.as_posix()}) as env:
            make_tool_plugin(Path(env.workspace_root) / relative, "a-tool", name="@uipath/a-tool", version="1.0.0")
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: relative.as_posix(), VERSION_SYNC_OFF: "1"}
        assert build.tool_plugins == {"a-tool": "1.0.0"}

    @CHMOD_LOCKS
    async def test_a_pin_under_a_locked_directory_is_no_pin(self, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        pinned = tmp_path / "locked" / "node_modules" / "@uipath"
        make_tool_plugin(pinned, "a-tool", name="@uipath/a-tool", version="1.0.0")
        with locked(tmp_path / "locked"):
            async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: str(pinned)}) as env:
                build = _build(tmp_path, prepend=[str(bin_dir)])
                await PluginToolsStep().apply(env, build)
        assert build.env_overlay[PLUGIN_TOOLS_DIR] == tools_dir.resolve().as_posix()

    @pytest.mark.parametrize(
        "entry",
        [
            pytest.param(
                "",
                id="empty",
                marks=WHICH_SEARCHES_CWD,
            ),
            pytest.param("rel-bin", id="relative"),
        ],
    )
    async def test_a_relative_path_entry_is_searched_under_the_workspace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
    ) -> None:
        """As ``command -v`` in the workspace; the published sibling tree is absolute."""
        make_fake_uip(tmp_path / "cwd" / entry, [UIP_PRINTS])
        (tmp_path / "cwd" / entry / HOME_PLUGINS).mkdir(parents=True)
        monkeypatch.chdir(tmp_path / "cwd")
        path = os.pathsep.join([entry, str(tmp_path / "nowhere")])
        async with conformance_environment(tmp_path, environ={"PATH": path}) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            assert await plugin_tools_dir_of_uip(env, build) is None
            prefix = Path(env.workspace_root) / entry
            make_fake_uip(prefix, [UIP_PRINTS])
            (prefix / HOME_PLUGINS).mkdir(parents=True)
            found = await plugin_tools_dir_of_uip(env, build)
        assert found == (prefix / HOME_PLUGINS).as_posix()


class TestTheStep:
    async def test_it_publishes_the_directory_and_the_plugin_versions(self, env: Environment, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        build = _build(tmp_path, prepend=[str(bin_dir)])
        await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: tools_dir.resolve().as_posix(), VERSION_SYNC_OFF: "1"}
        assert build.tool_plugins == {"cli": CLI_MANIFEST_VERSION, "maestro-tool": "1.2.0-alpha.1"}

    async def test_with_no_cli_manifest_the_cli_version_is_what_uip_prints(
        self, env: Environment, tmp_path: Path
    ) -> None:
        _, bin_dir = _install(tmp_path, cli_manifest=False)
        build = _build(tmp_path, prepend=[str(bin_dir)])
        await PluginToolsStep().apply(env, build)
        assert build.tool_plugins == {"cli": UIP_PRINTS, "maestro-tool": "1.2.0-alpha.1"}

    async def test_nothing_found_leaves_the_build_untouched(self, env: Environment, tmp_path: Path) -> None:
        build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
        await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}
        assert build.tool_plugins is None

    async def test_a_uip_on_the_environment_path_with_no_tree_is_recorded(self, tmp_path: Path) -> None:
        """No plugin-tools directory: the environment's own ``uip --version`` is the CLI, never the host's."""
        make_fake_uip(tmp_path / "bin", [UIP_PRINTS])
        async with conformance_environment(tmp_path, environ={"PATH": str(tmp_path / "bin")}) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}
        assert build.tool_plugins == {"cli": UIP_PRINTS}

    @POSIX_SHELL_ONLY
    async def test_in_a_container_a_uip_on_the_path_with_no_tree_is_recorded(self, tmp_path: Path) -> None:
        make_fake_uip(tmp_path / "bin", [UIP_PRINTS])
        async with conformance_environment(
            tmp_path, environ={"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}, driver=ContainerShapedEnvironment
        ) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}
        assert build.tool_plugins == {"cli": UIP_PRINTS}

    async def test_a_uip_on_the_prepend_is_never_asked(self, env: Environment, tmp_path: Path) -> None:
        """A ``record_cli`` shim sits on the prepend: asking it would record the framework's own call."""
        make_fake_uip(tmp_path / "shim", [UIP_PRINTS])
        build = _build(tmp_path, prepend=[str(tmp_path / "shim")])
        await PluginToolsStep().apply(env, build)
        assert build.tool_plugins is None

    @pytest.mark.parametrize(
        "driver",
        [
            pytest.param(None, id="tempdir"),
            pytest.param(ContainerShapedEnvironment, id="container", marks=POSIX_SHELL_ONLY),
        ],
    )
    async def test_a_uip_on_the_environment_path_is_never_asked_while_the_prepend_shadows_it(
        self, tmp_path: Path, driver: type[ContainerShapedEnvironment] | None
    ) -> None:
        """The agent runs the shim on the prepend, so the ``uip`` behind it is no CLI of the run."""
        make_fake_uip(tmp_path / "shim", ["9.9.9"])
        make_fake_uip(tmp_path / "bin", [UIP_PRINTS])
        path = os.pathsep.join([str(tmp_path / "bin"), os.defpath])
        drivers = {} if driver is None else {"driver": driver}
        async with conformance_environment(tmp_path, environ={"PATH": path}, **drivers) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "shim")])
            await PluginToolsStep().apply(env, build)
        assert build.tool_plugins is None

    async def test_an_authored_pin_that_is_a_directory_wins(self, tmp_path: Path) -> None:
        _, bin_dir = _install(tmp_path)
        pinned = tmp_path / "pinned" / "node_modules" / "@uipath"
        make_tool_plugin(pinned, "apps-tool", name="@uipath/apps-tool", version="7.0.0")
        async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: str(pinned)}) as env:
            build = _build(tmp_path, prepend=[str(bin_dir)])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: str(pinned), VERSION_SYNC_OFF: "1"}
        assert build.tool_plugins == {"cli": UIP_PRINTS, "apps-tool": "7.0.0"}

    async def test_a_cli_that_nothing_measures_is_left_out(self, tmp_path: Path) -> None:
        """No CLI manifest and no ``uip`` to ask: no ``"cli"`` entry, never a placeholder word (R04)."""
        pinned = tmp_path / "pinned" / "node_modules" / "@uipath"
        make_tool_plugin(pinned, "apps-tool", name="@uipath/apps-tool", version="7.0.0")
        async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: str(pinned)}) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.tool_plugins == {"apps-tool": "7.0.0"}

    async def test_an_authored_pin_that_is_not_a_directory_is_ignored(self, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        pin = tmp_path / "pin.txt"
        pin.write_text("not a directory", encoding="utf-8")
        async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: str(pin)}) as env:
            build = _build(tmp_path, prepend=[str(bin_dir)])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: tools_dir.resolve().as_posix(), VERSION_SYNC_OFF: "1"}

    @POSIX_SHELL_ONLY
    async def test_in_a_container_the_pin_is_judged_by_its_shell(self, tmp_path: Path) -> None:
        pinned = tmp_path / "pinned" / "node_modules" / "@uipath"
        make_tool_plugin(pinned, "apps-tool", name="@uipath/apps-tool", version="7.0.0")
        async with conformance_environment(
            tmp_path, environ={PLUGIN_TOOLS_DIR: str(pinned)}, driver=ContainerShapedEnvironment
        ) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: str(pinned)}
        assert build.tool_plugins == {"apps-tool": "7.0.0"}

    async def test_an_authored_pin_that_does_not_exist_is_ignored(self, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        async with conformance_environment(tmp_path, environ={PLUGIN_TOOLS_DIR: str(tmp_path / "gone")}) as env:
            build = _build(tmp_path, prepend=[str(bin_dir)])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: tools_dir.resolve().as_posix(), VERSION_SYNC_OFF: "1"}


class TestTheVersionSync:
    """On tempdir the replicates share the real ``~/.uipath``, so none may re-pin ``uip``."""

    async def test_tempdir_turns_off_the_version_sync(self, env: Environment, tmp_path: Path) -> None:
        _, bin_dir = _install(tmp_path)
        build = _build(tmp_path, prepend=[str(bin_dir)])
        await PluginToolsStep().apply(env, build)
        assert build.env_overlay[VERSION_SYNC_OFF] == "1"

    async def test_an_authored_value_wins(self, tmp_path: Path) -> None:
        _, bin_dir = _install(tmp_path)
        async with conformance_environment(tmp_path, environ={VERSION_SYNC_OFF: "0"}) as env:
            build = _build(tmp_path, prepend=[str(bin_dir)])
            await PluginToolsStep().apply(env, build)
        assert VERSION_SYNC_OFF not in build.env_overlay

    async def test_the_fallback_probe_runs_with_the_sync_off(self, env: Environment, tmp_path: Path) -> None:
        """No CLI manifest: ``uip --version`` runs, and it must not start the sync (arch#uipath)."""
        tools_dir, bin_dir = _install(tmp_path, cli_manifest=False)
        _echo_the_sync_switch(tools_dir)
        build = _build(tmp_path, prepend=[str(bin_dir)])
        await PluginToolsStep().apply(env, build)
        assert build.tool_plugins["cli"] == "1.2.1-sync1"

    async def test_an_authored_value_reaches_the_fallback_probe(self, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path, cli_manifest=False)
        _echo_the_sync_switch(tools_dir)
        async with conformance_environment(tmp_path, environ={VERSION_SYNC_OFF: "0"}) as env:
            build = _build(tmp_path, prepend=[str(bin_dir)])
            await PluginToolsStep().apply(env, build)
        assert build.tool_plugins["cli"] == "1.2.1-sync0"

    async def test_the_tempdir_probe_carries_the_sync_off_value(self, tmp_path: Path) -> None:
        """No plugin-tools directory: ``uip --version`` still must not start the sync."""
        _echo_the_sync_switch(tmp_path / "loose")
        async with conformance_environment(tmp_path, environ={"PATH": str(tmp_path / "loose" / "cli" / "dist")}) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}
        assert build.tool_plugins == {"cli": "1.2.1-sync1"}

    async def test_an_authored_value_reaches_the_probe_with_no_tree(self, tmp_path: Path) -> None:
        _echo_the_sync_switch(tmp_path / "loose")
        environ = {"PATH": str(tmp_path / "loose" / "cli" / "dist"), VERSION_SYNC_OFF: "0"}
        async with conformance_environment(tmp_path, environ=environ) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.tool_plugins == {"cli": "1.2.1-sync0"}

    @POSIX_SHELL_ONLY
    async def test_docker_keeps_the_version_sync_for_the_probe_with_no_tree(self, tmp_path: Path) -> None:
        _echo_the_sync_switch(tmp_path / "loose")
        path = f"{tmp_path / 'loose' / 'cli' / 'dist'}:/usr/bin:/bin"
        async with conformance_environment(tmp_path, environ={"PATH": path}, driver=ContainerShapedEnvironment) as env:
            build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}
        assert build.tool_plugins == {"cli": "1.2.1-sync"}

    @POSIX_SHELL_ONLY
    async def test_docker_keeps_the_version_sync(self, tmp_path: Path) -> None:
        tools_dir, bin_dir = _install(tmp_path)
        async with conformance_environment(tmp_path, driver=ContainerShapedEnvironment) as env:
            build = _build(tmp_path, prepend=[str(bin_dir)])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {PLUGIN_TOOLS_DIR: tools_dir.resolve().as_posix()}

    async def test_no_uip_sets_nothing(self, env: Environment, tmp_path: Path) -> None:
        build = _build(tmp_path, prepend=[str(tmp_path / "empty")])
        await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}


class TestTheRemediation:
    def _leak(self, home: Path) -> Path:
        leaked = home / "node_modules" / "@uipath" / "maestro-tool"
        leaked.mkdir(parents=True)
        (leaked / "package.json").write_text("{}", encoding="utf-8")
        return home / "node_modules" / "@uipath"

    async def test_the_flag_removes_only_the_copied_homes_plugins(self, tmp_path: Path) -> None:
        copied_home = tmp_path / "scratch" / "home"
        leaked = self._leak(copied_home)
        elsewhere = self._leak(tmp_path / "host-home")
        async with conformance_environment(
            tmp_path, environ={REMEDIATE_HOME_PLUGINS: "1"}, driver=ContainerShapedEnvironment
        ) as env:
            await PluginToolsStep().apply(env, _build(tmp_path, home=str(copied_home)))
        assert not leaked.exists()
        assert copied_home.exists()
        assert elsewhere.exists()

    async def test_the_flag_on_a_local_environment_removes_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A local HOME is the host's own, so the remediation never runs there."""
        host_home = tmp_path / "host-home"
        leaked = self._leak(host_home)
        async with conformance_environment(tmp_path, environ={REMEDIATE_HOME_PLUGINS: "1"}) as env:
            with caplog.at_level(logging.WARNING):
                await PluginToolsStep().apply(env, _build(tmp_path, home=str(host_home)))
        assert leaked.exists()
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "is ignored on tempdir: the HOME is the host's" in warnings[0]

    async def test_the_flag_off_removes_nothing(self, tmp_path: Path) -> None:
        copied_home = tmp_path / "scratch" / "home"
        leaked = self._leak(copied_home)
        async with conformance_environment(tmp_path, driver=ContainerShapedEnvironment) as env:
            await PluginToolsStep().apply(env, _build(tmp_path, home=str(copied_home)))
        assert leaked.exists()

    @pytest.mark.parametrize(
        ("value", "removed"), [("0", False), ("false", False), ("", False), ("1", True), (" True ", True), ("on", True)]
    )
    async def test_the_flag_is_read_as_a_boolean(self, tmp_path: Path, value: str, removed: bool) -> None:
        copied_home = tmp_path / "scratch" / "home"
        leaked = self._leak(copied_home)
        async with conformance_environment(
            tmp_path, environ={REMEDIATE_HOME_PLUGINS: value}, driver=ContainerShapedEnvironment
        ) as env:
            await PluginToolsStep().apply(env, _build(tmp_path, home=str(copied_home)))
        assert leaked.exists() is not removed

    async def test_a_flag_that_is_not_a_boolean_is_refused(self, tmp_path: Path) -> None:
        copied_home = tmp_path / "scratch" / "home"
        leaked = self._leak(copied_home)
        async with conformance_environment(
            tmp_path, environ={REMEDIATE_HOME_PLUGINS: "maybe"}, driver=ContainerShapedEnvironment
        ) as env:
            with pytest.raises(ValueError, match=f"{REMEDIATE_HOME_PLUGINS}='maybe' is not a boolean"):
                await PluginToolsStep().apply(env, _build(tmp_path, home=str(copied_home)))
        assert leaked.exists()

    async def test_a_flag_that_is_not_a_boolean_is_not_read_without_a_home(self, tmp_path: Path) -> None:
        """A detached grade has no HOME to clean, so the flag has no effect there."""
        async with conformance_environment(
            tmp_path, environ={REMEDIATE_HOME_PLUGINS: "maybe"}, driver=ContainerShapedEnvironment
        ) as env:
            build = _build(tmp_path, home=None, prepend=[str(tmp_path / "empty")])
            await PluginToolsStep().apply(env, build)
        assert build.env_overlay == {}

    async def test_a_flag_that_is_not_a_boolean_is_ignored_on_tempdir(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        host_home = tmp_path / "host-home"
        leaked = self._leak(host_home)
        async with conformance_environment(tmp_path, environ={REMEDIATE_HOME_PLUGINS: "maybe"}) as env:
            with caplog.at_level(logging.WARNING):
                await PluginToolsStep().apply(env, _build(tmp_path, home=str(host_home)))
        assert leaked.exists()
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert warnings == [f"{REMEDIATE_HOME_PLUGINS} is ignored on tempdir: the HOME is the host's"]

    async def test_the_flag_without_a_copied_home_removes_nothing(self, tmp_path: Path) -> None:
        leaked = self._leak(tmp_path / "host-home")
        async with conformance_environment(tmp_path, environ={REMEDIATE_HOME_PLUGINS: "1"}) as env:
            await PluginToolsStep().apply(env, _build(tmp_path, home=None))
        assert leaked.exists()

    async def test_a_home_with_nothing_leaked_is_fine(self, tmp_path: Path) -> None:
        copied_home = tmp_path / "scratch" / "home"
        copied_home.mkdir(parents=True)
        async with conformance_environment(
            tmp_path, environ={REMEDIATE_HOME_PLUGINS: "1"}, driver=ContainerShapedEnvironment
        ) as env:
            await PluginToolsStep().apply(env, _build(tmp_path, home=str(copied_home)))
        assert copied_home.exists()
