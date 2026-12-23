"""`EnvWorkspace`: the only view of the agent's files that exists above this layer.

Containment is the subject of most of it. The old `Sandbox` answered these questions against a
host path; here they are answered against an `Environment`, so the same assertions hold inside a
container.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.grade_env import READ_ONLY_MODE, staged_reference_path
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import EnvError, Environment, EnvSpec
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.kernel.ports import Workspace
from coder_eval.schema.inputs.container_paths import CONTAINER_GRADER_DIR
from tests.contract.env.conftest import build_environment, plant, python_command, run_python, shim, symlink


def _workspace(
    env: Environment,
    *,
    venv_bin: str | None = None,
    prepend: list[str] | None = None,
    env_overlay: dict[str, str] | None = None,
) -> EnvWorkspace:
    build = WorkspaceBuild(
        root=env.workspace_root,
        scratch=env.scratch_root,
        ignore=effective_ignore_patterns(),
        path_prepend=prepend or [],
        venv_bin=venv_bin,
        env_overlay=env_overlay or {},
    )
    return EnvWorkspace(env, build)


async def _handed_over(env: Environment) -> EnvWorkspace:
    """`_workspace` after `hand_over`: a grade command runs as the agent, so it writes only what the agent owns."""
    workspace = _workspace(env)
    await env.hand_over(workspace._build)
    return workspace


async def _plant(env: Environment, **files: str) -> None:
    await plant(env, {relative.replace("__", "/"): content for relative, content in files.items()})


class TestTheProtocol:
    async def test_it_satisfies_the_kernel_workspace_protocol(self, env: Environment) -> None:
        assert isinstance(_workspace(env), Workspace)

    async def test_the_root_is_the_environments_workspace(self, env: Environment) -> None:
        assert _workspace(env).root == env.workspace_root


class TestReading:
    async def test_read_text_returns_one_files_contents(self, env: Environment) -> None:
        await _plant(env, a__b__c="hello")
        assert await _workspace(env).read_text("a/b/c") == "hello"

    async def test_read_text_on_an_absent_file_raises(self, env: Environment) -> None:
        with pytest.raises(FileNotFoundError, match="no file matches"):
            await _workspace(env).read_text("nope.txt")

    async def test_read_text_refuses_to_guess_between_two_matches(self, env: Environment) -> None:
        await _plant(env, one="1", two="2")
        with pytest.raises(ValueError, match="refusing to guess"):
            await _workspace(env).read_text("*o*")

    async def test_read_text_survives_non_utf8_bytes(self, env: Environment) -> None:
        await plant(env, {"binary.dat": b"\xff\xfe"})
        assert await _workspace(env).read_text("binary.dat") == "��"

    async def test_exists_answers_for_a_file(self, env: Environment) -> None:
        await _plant(env, present="x")
        workspace = _workspace(env)
        assert await workspace.exists("present")
        assert not await workspace.exists("absent")

    async def test_exists_answers_for_a_directory(self, env: Environment) -> None:
        """A task may assert that a build directory was created; only `exists` can answer that."""
        await env.exec(["mkdir", "-p", f"{env.workspace_root}/built"])
        assert await _workspace(env).exists("built")
        assert await _workspace(env)._matches("built") == []

    async def test_glob_is_sorted_and_workspace_relative(self, env: Environment) -> None:
        await _plant(env, z__b="1", a__b="2")
        assert await _workspace(env)._matches("**/b") == ["a/b", "z/b"]

    async def test_label_names_the_one_file_a_pattern_resolved_to(self, env: Environment) -> None:
        await _plant(env, src__only="x")
        workspace = _workspace(env)
        assert await workspace.label("**/only") == "src/only"

    async def test_label_falls_back_to_the_pattern_when_it_is_ambiguous(self, env: Environment) -> None:
        await _plant(env, one="1", two="2")
        assert await _workspace(env).label("*o*") == "*o*"


class TestContainment:
    async def test_a_traversal_matches_nothing(self, env: Environment) -> None:
        """An out-of-workspace path is indistinguishable from an absent one, by design."""
        workspace = _workspace(env)
        assert not await workspace.exists("../../etc/hosts")
        with pytest.raises(FileNotFoundError):
            await workspace.read_text("../../etc/hosts")

    async def test_an_absolute_path_is_joined_onto_the_root(self, env: Environment) -> None:
        await _plant(env, etc__hosts="not the host's")
        assert await _workspace(env).read_text("/etc/hosts") == "not the host's"

    async def test_an_absolute_path_to_a_real_host_file_matches_nothing(self, env: Environment) -> None:
        assert not await _workspace(env).exists("/etc/hosts")

    async def test_a_symlink_out_of_the_workspace_reads_as_absent(self, env: Environment) -> None:
        """The escape is a task-authoring defect, not a verdict about the agent."""
        await symlink(env, "/etc/hosts", f"{env.workspace_root}/escape")
        workspace = _workspace(env)
        assert not await workspace.exists("escape")
        with pytest.raises(FileNotFoundError):
            await workspace.read_text("escape")

    async def test_a_glob_drops_the_matches_that_escape(self, env: Environment) -> None:
        await _plant(env, inside__keep_me="k")
        await symlink(env, "/etc/hosts", f"{env.workspace_root}/inside/escape_me")
        assert await _workspace(env)._matches("inside/*") == ["inside/keep_me"]

    async def test_a_path_the_environment_cannot_resolve_reads_as_absent(
        self, env: Environment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A path whose real path nothing resolved is not inside the root, whatever it reads."""
        await _plant(env, unresolved="what a link chain reaches")
        _refuse_to_resolve(env, monkeypatch, f"{env.workspace_root}/unresolved")
        workspace = _workspace(env)
        assert not await workspace.exists("unresolved")
        with pytest.raises(FileNotFoundError, match="no file matches"):
            await workspace.read_text("unresolved")

    async def test_a_root_the_environment_cannot_resolve_is_an_env_error(
        self, env: Environment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _plant(env, present="x")
        _refuse_to_resolve(env, monkeypatch, str(env.workspace_root))
        with pytest.raises(EnvError, match="cannot resolve the workspace root"):
            await _workspace(env).read_text("present")

    async def test_a_link_chain_the_grader_cannot_resolve_does_not_read_the_reference(
        self, env: Environment, tmp_path: Path
    ) -> None:
        """busybox `readlink -f` gives up on a long chain with exit 1 and no output, while the kernel
        still follows it to the staged reference."""
        if not env.capabilities.grader_layer:
            pytest.skip("the chain is the grader layer's readlink limit; a host link target cannot be that long")
        reference = tmp_path / "reference"
        reference.mkdir()
        (reference / "answer.txt").write_text("the reference answer\n", encoding="utf-8")
        staged = staged_reference_path(env)
        await run_python(env, _LINK_CHAIN, staged)
        await env.upload(reference, staged, mode=READ_ONLY_MODE)
        followed = await env.exec(["cat", "out.txt"])
        assert followed.stdout == "the reference answer\n", "the kernel follows the chain to the reference"
        with pytest.raises(FileNotFoundError, match="no file matches"):
            await _workspace(env).read_text("out.txt")


_LINK_CHAIN = (
    "import os, sys\n"
    "ref = sys.argv[1]\n"
    "os.symlink(ref + '/.' * 450, 'l0')\n"
    "for i in range(1, 6): os.symlink(f'l{i - 1}' + '/.' * 480, f'l{i}')\n"
    "os.symlink('l5/answer.txt', 'out.txt')\n"
)
"""Six links of about 960 characters each, then ``out.txt`` through them to ``answer.txt`` of the reference."""


def _refuse_to_resolve(env: Environment, monkeypatch: pytest.MonkeyPatch, refused: str) -> None:
    """``env.realpath`` raises `FileNotFoundError` for ``refused``, as a driver does when nothing resolved it."""
    real = env.realpath

    async def realpath(path: str) -> str:
        if path == refused:
            raise FileNotFoundError(path)
        return await real(path)

    monkeypatch.setattr(env, "realpath", realpath)


class TestRun:
    async def test_it_receives_only_the_explicit_environment(
        self, spec: Callable[..., EnvSpec], driver: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`Workspace.run` receives only the explicit env (R06, arch#environment)."""
        environment = build_environment(driver, spec(environ={**os.environ, "MARKER": "base"}))
        await environment.start()
        try:
            monkeypatch.setenv("CODER_EVAL_LEAK", "1")
            workspace = _workspace(environment)
            leak = python_command(environment, "import os; print(os.environ.get('CODER_EVAL_LEAK'))")
            leaked = await workspace.run(leak, timeout_seconds=10, env={})
            assert leaked.stdout.strip() == "None"
            marker = python_command(environment, "import os; print(os.environ['MARKER'])")
            explicit = await workspace.run(marker, timeout_seconds=10, env={"MARKER": "explicit"})
            assert explicit.stdout.strip() == "explicit"
        finally:
            await environment.stop()

    async def test_it_adds_the_three_keys_a_workspace_local_resolution_needs(self, env: Environment) -> None:
        workspace = _workspace(env)
        command = python_command(
            env, "import os; print(os.environ.get('NODE_PATH', '') + '|' + os.environ['NPM_CONFIG_PREFIX'])"
        )
        printed = await workspace.run(command, timeout_seconds=10, env={})
        assert printed.stdout.strip() == f"|{env.workspace_root}/.npm-prefix"

    async def test_the_builds_overlay_sits_under_the_callers_env(self, env: Environment) -> None:
        """What a workspace step learned (``PLUGIN_TOOLS_DIR``) reaches a criterion command."""
        workspace = _workspace(env, env_overlay={"PLUGIN_TOOLS_DIR": "/opt/tools", "SHADOWED": "build"})
        command = python_command(env, "import os; print(os.environ['PLUGIN_TOOLS_DIR'] + '|' + os.environ['SHADOWED'])")
        printed = await workspace.run(command, timeout_seconds=10, env={"SHADOWED": "caller"})
        assert printed.stdout.strip() == "/opt/tools|caller"

    async def test_the_virtual_env_is_exported_only_when_there_is_one(self, env: Environment) -> None:
        command = python_command(env, "import os; print(os.environ.get('VIRTUAL_ENV'))")
        plain = await _workspace(env).run(command, timeout_seconds=10, env={})
        assert plain.stdout.strip() == "None"
        venv = f"{env.workspace_root}/.venv"
        with_venv = await _workspace(env, venv_bin=f"{venv}/bin").run(command, timeout_seconds=10, env={})
        assert with_venv.stdout.strip() == venv

    async def test_the_venvs_executables_reach_the_criterions_path(self, env: Environment) -> None:
        """The venv's executables reach the criterion's PATH, not only its variable."""
        venv_bin = f"{env.workspace_root}/.venv/bin"
        await shim(env, f"{venv_bin}/venv_tool", "from-venv")
        result = await _workspace(env, venv_bin=venv_bin).run("venv_tool", timeout_seconds=10, env={})
        assert result.stdout.strip() == "from-venv"

    async def test_the_workspaces_node_binaries_reach_the_criterions_path(self, env: Environment) -> None:
        """`node_modules/.bin` is on the criterion's PATH."""
        node_bin = f"{env.workspace_root}/node_modules/.bin"
        await shim(env, f"{node_bin}/node_tool", "from-node")
        result = await _workspace(env).run("node_tool", timeout_seconds=10, env={})
        assert result.stdout.strip() == "from-node"

    async def test_the_builds_mock_directories_resolve_first(self, env: Environment) -> None:
        """``say_hello``, the name the corpus actually mocks: not a shell builtin, which never
        consults PATH."""
        mocks = f"{env.workspace_root}/mocks"
        await shim(env, f"{mocks}/say_hello", "mocked")
        result = await _workspace(env, prepend=[mocks]).run("say_hello", timeout_seconds=10, env={})
        assert result.stdout.strip() == "mocked"

    async def test_a_mock_named_like_a_busybox_applet_wins(self, env: Environment) -> None:
        """The grader layer is not on a command's PATH (ADR 0012#grade-runs-own-tools)."""
        mocks = f"{env.workspace_root}/mocks"
        await shim(env, f"{mocks}/sort", "mocked")
        result = await _workspace(env, prepend=[mocks]).run("echo real | sort", timeout_seconds=10, env={})
        assert result.stdout.strip() == "mocked"

    @pytest.mark.skipif(os.name == "nt", reason="a Windows host has no grep of its own")
    async def test_a_command_gets_the_environments_own_grep(self, env: Environment) -> None:
        """BusyBox `grep` has no `--include`, so a negative check over it would pass on its exit 2."""
        await plant(env, {"flows/a.flow": "needle", "flows/a.txt": "needle"})
        result = await _workspace(env).run("grep -rl needle --include='*.flow' .", timeout_seconds=10, env={})
        assert result.exit_code == 0, result.stderr
        assert result.stdout.split() == ["./flows/a.flow"]

    async def test_the_shell_is_still_the_graders(self, env: Environment) -> None:
        if not env.capabilities.grader_layer:
            pytest.skip("without a grader layer the shell is the environment's own")
        result = await _workspace(env).run("readlink /proc/$$/exe; true", timeout_seconds=10, env={})
        assert result.stdout.strip() == f"{CONTAINER_GRADER_DIR}/busybox"

    async def test_the_callers_prepend_wins_over_the_builds(self, env: Environment) -> None:
        for name in ("build", "caller"):
            await shim(env, f"{env.workspace_root}/{name}/tool", name)
        result = await _workspace(env, prepend=[f"{env.workspace_root}/build"]).run(
            "tool", timeout_seconds=10, env={}, path_prepend=[f"{env.workspace_root}/caller"]
        )
        assert result.stdout.strip() == "caller"

    async def test_the_working_directory_is_the_workspace(self, env: Environment) -> None:
        result = await _workspace(env).run(
            python_command(env, "import os; print(os.getcwd())"), timeout_seconds=10, env={}
        )
        assert await env.realpath(result.stdout.strip()) == await env.realpath(str(env.workspace_root))

    async def test_a_timeout_is_a_result(self, env: Environment) -> None:
        result = await _workspace(env).run(
            python_command(env, "import time; time.sleep(30)"), timeout_seconds=0.5, env={}
        )
        assert result.exit_code is None
        assert "timed out" in (result.error or "")

    @pytest.mark.skipif(os.name == "nt", reason="sh backgrounds the child, and the kill is POSIX only")
    async def test_a_backgrounded_child_is_gone_when_run_returns(self, env: Environment) -> None:
        """A grade command leaves no process. `ps` runs in the environment, so it reads the container's
        pids; a killed child that is still a zombie, not yet reaped, is gone (`tests/process.py`)."""
        workspace = await _handed_over(env)
        started = await workspace.run("sleep 30 >/dev/null 2>&1 & echo $! > pid", timeout_seconds=10, env={})
        assert started.exit_code == 0, started.stderr
        probe = await env.exec(
            "command -v ps >/dev/null || exit 2; "
            + 'p=$(cat pid) && [ -n "$p" ] || exit 3; '
            + """ps -o pid=,stat= -A | awk -v pid="$p" '$1 == pid {print $2}'"""
        )
        assert probe.exit_code == 0, probe.stderr
        state = probe.stdout.strip()
        assert state == "" or state.startswith("Z"), state

    async def test_non_utf8_output_does_not_kill_the_run(self, env: Environment) -> None:
        command = python_command(env, "import sys; sys.stdout.buffer.write(bytes([255]))")
        result = await _workspace(env).run(command, timeout_seconds=10, env={})
        assert result.exit_code == 0
        assert "�" in result.stdout


class TestTheListing:
    """A grade workspace lists its files once, and again only after a command ran."""

    async def test_the_workspace_is_listed_once_until_a_command_runs(
        self, env: Environment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _plant(env, a="1", b="2")
        walks: list[str] = []
        real_walk = env.walk

        async def counting(root: str) -> list[str]:
            walks.append(root)
            return await real_walk(root)

        monkeypatch.setattr(env, "walk", counting)
        workspace = _workspace(env)
        assert await workspace._matches("*") == ["a", "b"]
        assert await workspace.read_text("a") == "1"
        assert await workspace.exists("b")
        assert len(walks) == 1
        await workspace.run("exit 0", timeout_seconds=30, env={})
        assert await workspace.read_text("b") == "2"
        assert len(walks) == 2

    async def test_a_file_a_command_wrote_is_seen_by_the_next_read(self, env: Environment) -> None:
        workspace = await _handed_over(env)
        assert await workspace._matches("new.txt") == []
        await workspace.run(python_command(env, "open('new.txt', 'w').write('x')"), timeout_seconds=30, env={})
        assert await workspace.read_text("new.txt") == "x"

    async def test_a_link_a_command_moved_out_of_the_workspace_reads_as_absent(self, env: Environment) -> None:
        await _plant(env, inside="i")
        await symlink(env, "inside", f"{env.workspace_root}/a")
        workspace = await _handed_over(env)
        assert await workspace.read_text("a") == "i"
        relink = python_command(env, "import os; os.remove('a'); os.symlink('/etc/hosts', 'a')")
        await workspace.run(relink, timeout_seconds=30, env={})
        assert await workspace._matches("a") == []

    async def test_a_file_written_behind_the_workspaces_back_waits_for_a_command(self, env: Environment) -> None:
        workspace = _workspace(env)
        assert await workspace._matches("late.txt") == []
        await _plant(env, **{"late.txt": "y"})
        assert await workspace._matches("late.txt") == []
        await workspace.run("exit 0", timeout_seconds=30, env={})
        assert await workspace._matches("late.txt") == ["late.txt"]
