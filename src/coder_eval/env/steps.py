"""The builder steps: what turns an empty environment into the workspace the agent is given.

Each step takes its configuration at construction and does one thing to an environment. The
order is that of `build_steps` and `regrade_steps` in `env/workspace.py`; nothing here knows what
runs before it except through `WorkspaceBuild`, which is the only thing a step may write to.

A template is materialised on the host and uploaded once, because a later source overwrites an
earlier one and the replacement rules (a symlink over a directory, a file over a link) need to
see what is already there.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from coder_eval.env import host
from coder_eval.env.build import BuilderStep, WorkspaceBuild
from coder_eval.env.command_retry import retry_command
from coder_eval.env.ignore import NODE_MODULES_DIRNAME, VENV_DIRNAME, effective_ignore_patterns, should_ignore_path
from coder_eval.env.paths import DRIVE_PREFIX, WorkspaceEscapeError, contain, is_within
from coder_eval.env.protocol import (
    SPAWN_FAILED,
    BuildError,
    EnvError,
    Environment,
    remove_after_failure,
    require_ok,
    stage_tree,
    staging_dir,
)
from coder_eval.kernel.cancel import finished
from coder_eval.kernel.retry import CLONE_RETRY, INSTALL_RETRY
from coder_eval.schema.inputs.container_paths import CONTAINER_HOME, IMAGE_VERSIONS_PATH
from coder_eval.schema.inputs.sandbox import NodeEnvConfig, PythonEnvConfig, SandboxConfig
from coder_eval.schema.inputs.templates import RepoSource, StarterFilesSource, TemplateDirSource, TemplateSource
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.execution import CommandResult


logger = logging.getLogger(__name__)


CLONE_TIMEOUT_SECONDS = 60
INSTALL_TIMEOUT_SECONDS = 300
REPO_SUBDIR = "repo"


@dataclass(frozen=True)
class TemplateStep:
    """Materialise every template source into the workspace: the clones, then the copies.

    A repo source clones into ``<workspace>/repo`` through the environment, because a checkout
    is a command and not a copy. Directory and starter-file sources accumulate in one host
    staging tree and upload once, so the last source wins file by file. The copies are placed
    after every clone, whatever the declaration order, so a copy over ``repo/`` wins over the
    clone.
    """

    sources: Sequence[TemplateSource]
    ignore_overrides: Sequence[str] = ()

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        copies = [source for source in self.sources if not isinstance(source, RepoSource)]
        for source in self.sources:
            if isinstance(source, RepoSource):
                await _clone_repo(env, source, build)
        if not copies:
            return
        patterns = effective_ignore_patterns(self.ignore_overrides)
        with staging_dir("coder_eval_template_") as staging:
            for source in copies:
                if isinstance(source, TemplateDirSource):
                    _stage_template_dir(staging, source, patterns)
                else:
                    _stage_starter_files(staging, source)
        await stage_tree(env, staging, str(build.root), replace=False)


@dataclass(frozen=True)
class PythonEnvStep:
    """Create ``<workspace>/.venv`` with system site packages, and install what the task asked for.

    ``--system-site-packages`` is load-bearing: an isolated venv on a criterion's PATH shadows
    the image's interpreter while providing nothing, so a task image that provisions packages
    globally would stop being able to import what `pip` reports present.
    """

    config: PythonEnvConfig | None

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        if self.config is None:
            return
        venv = f"{build.root}/{VENV_DIRNAME}"
        created = await env.exec(
            ["uv", "venv", "--system-site-packages", venv], timeout_seconds=INSTALL_TIMEOUT_SECONDS
        )
        if _is_missing_tool(created):
            created = await env.exec(
                ["python3", "-m", "venv", "--system-site-packages", venv], timeout_seconds=INSTALL_TIMEOUT_SECONDS
            )
        require_ok(created, f"create the virtual environment at {venv}", error=BuildError)
        build.venv_bin = await _venv_bin(env, venv)
        if self.config.env_packages:
            await self._install(env, venv, build.venv_bin)

    async def _install(self, env: Environment, venv: str, venv_bin: str) -> None:
        packages = list(self.config.env_packages) if self.config is not None else []
        result = await _retried_install(
            env, ["uv", "pip", "install", *packages], overlay={"VIRTUAL_ENV": venv}, path_prepend=[venv_bin]
        )
        if _is_missing_tool(result):
            result = await _retried_install(env, [f"{venv_bin}/pip", "install", *packages])
        require_ok(result, f"install {packages}", error=BuildError)


@dataclass(frozen=True)
class ImageVersionsStep:
    """Record the versions that the image declares at `IMAGE_VERSIONS_PATH` (ADR 0028#image-declares-its-baked).

    Read only under container isolation, so no host file is recorded. It never raises for the
    file's content: a missing or unreadable file, or the empty object, records nothing, and a path that is a
    directory or a file that is not a flat object of string to string records nothing with a
    warning.

    Raises:
        EnvError: the read itself failed.
    """

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        if env.capabilities.isolation != "container":
            return
        try:
            text = await env.read(IMAGE_VERSIONS_PATH)
        except FileNotFoundError:
            return
        except IsADirectoryError:
            logger.warning("%s is not recorded as the image's versions: it is a directory", IMAGE_VERSIONS_PATH)
            return
        try:
            declared = json.loads(text)
        except ValueError:
            logger.warning("%s is not recorded as the image's versions: it is not JSON", IMAGE_VERSIONS_PATH)
            return
        if not isinstance(declared, dict) or not all(
            isinstance(name, str) and isinstance(version, str) for name, version in declared.items()
        ):
            logger.warning(
                "%s is not recorded as the image's versions: it is not a JSON object of string to string",
                IMAGE_VERSIONS_PATH,
            )
            return
        build.image_versions = declared or None


@dataclass(frozen=True)
class NodeEnvStep:
    """Install the task's npm packages into the workspace, and record what landed."""

    config: NodeEnvConfig | None

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        if self.config is None or not self.config.env_packages:
            return
        packages = list(self.config.env_packages)
        result = await _retried_install(env, ["bun", "add", *packages])
        if _is_missing_tool(result):
            result = await _retried_install(env, ["npm", "install", *packages])
        require_ok(result, f"install the node packages {packages}", error=BuildError)
        build.installed_tools.update(await _node_versions(env, build.root, packages))


@dataclass(frozen=True)
class MockPathStep:
    """Put the task's own mock directories on the PATH of the agent and of the criteria.

    A ``pre_run`` or ``post_run`` command does not get them on its PATH
    (ADR 0011#commands-run-on-environment-path). Under docker, one that starts a login or interactive
    shell itself (``bash -lc``) reads the HOME profiles, which hold the prepend, and so sees them.

    Each plain file in them gets the execute bit, which a copy or an NTFS checkout drops. An
    entry that is not a directory is skipped, as in 0.12.7: the task may declare a
    directory a template is expected to provide and does not. An entry that a link takes out of
    the workspace is skipped too, so a link cannot make the grade change a host file's mode: a
    detached grade runs this step over a ``mocks/`` the agent controls. On a local Windows
    environment no file gets a bit: NTFS has none, and ``cmd.exe`` cannot run the loop that sets it.
    """

    mock_path_dirs: Sequence[str] = ()

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        for entry in self.mock_path_dirs:
            try:
                resolved = contain(build.root, entry)
            except WorkspaceEscapeError as exc:
                raise BuildError(
                    f"mock_path_dirs entry {entry!r} escapes the workspace: {exc}", boundary=FailureBoundary.TASK
                ) from exc
            if not await env.exists(str(resolved)) or not await _resolves_inside(env, build.root, resolved):
                continue
            if env.capabilities.isolation != "none" or host.POSIX:
                await self._make_executable(env, str(resolved))
            build.path_prepend.append(str(resolved))

    @staticmethod
    async def _make_executable(env: Environment, directory: str) -> None:
        """``chmod +x`` every plain file directly in ``directory``, dotfiles included, never a link.

        ``chmod`` follows a link, so a link in an agent-written ``mocks/`` could change a host
        file. A directory fails ``[ -f ]``, so ``.`` and ``..`` need no special case.
        """
        quoted = shlex.quote(directory)
        result = await env.exec(
            f"for f in {quoted}/* {quoted}/.*; do "
            + 'if [ -f "$f" ] && [ ! -L "$f" ]; then chmod +x "$f" || exit 1; fi; done'
        )
        require_ok(result, f"make the mock_path_dirs entry {directory!r} executable", error=BuildError)


async def _resolves_inside(env: Environment, root: PurePosixPath, path: PurePosixPath) -> bool:
    """Whether ``path``, with every link resolved, is ``root`` or inside it (also resolved). A
    ``path`` that nothing resolved is not inside.

    Raises:
        EnvError: nothing resolved ``root``.
    """
    try:
        real = await env.realpath(str(path))
    except FileNotFoundError:
        return False
    try:
        real_root = await env.realpath(str(root))
    except FileNotFoundError as exc:
        raise EnvError(f"cannot resolve the workspace root {root}") from exc
    return is_within(real, real_root)


async def _clone_repo(env: Environment, source: RepoSource, build: WorkspaceBuild) -> None:
    """``git clone`` into ``<workspace>/repo``, then check out the pinned commit.

    The ``--`` before the URL is load-bearing: without it a task-authored value beginning with
    ``-`` parses as an option, and ``--upload-pack=`` runs a command of the author's choosing.
    ``--config`` writes ``core.autocrlf=false`` into the new repository before its checkout, so a
    host's own setting does not change the commit's bytes. A gitattributes rule that asks for
    ``eol=crlf`` still applies.
    """
    target = f"{build.root}/{REPO_SUBDIR}"
    try:
        cloned = await retry_command(
            lambda: env.exec(
                ["git", "clone", "--config", "core.autocrlf=false", "--", source.url, target],
                timeout_seconds=CLONE_TIMEOUT_SECONDS,
            ),
            policy=CLONE_RETRY,
            what=f"git clone {source.url!r}",
            before_retry=lambda: env.remove(target),
        )
    except EnvError as exc:
        raise BuildError(f"could not remove the partial clone at {target} before a retry: {exc}") from exc
    require_ok(cloned, f"clone {source.url!r}", error=BuildError)
    if source.commit:
        checked = await env.exec(["git", "checkout", source.commit], cwd=target, timeout_seconds=CLONE_TIMEOUT_SECONDS)
        require_ok(checked, f"check out {source.commit!r}", error=BuildError)


def _stage_template_dir(staging: Path, source: TemplateDirSource, patterns: frozenset[str]) -> None:
    """Copy one template directory into the staging tree, links preserved and overwrites replaced."""
    template = Path(source.path)
    if not template.exists():
        raise BuildError(f"template directory not found: {template}", boundary=FailureBoundary.TASK)
    if not template.is_dir():
        raise BuildError(f"template path is not a directory: {template}", boundary=FailureBoundary.TASK)
    root = _staging_target(staging, source.mount_point, field="template mount_point")
    if root != staging:
        _unlinked(root, staging=staging)
    root.mkdir(parents=True, exist_ok=True)
    for item in sorted(template.rglob("*")):
        relative = PurePosixPath(item.relative_to(template).as_posix())
        if should_ignore_path(relative, patterns) and not _re_included(relative, source.include_patterns):
            continue
        _place(item, root / relative, staging=staging)


def _stage_starter_files(staging: Path, source: StarterFilesSource) -> None:
    """Write the inline starter files into the staging tree, refusing any that leave it."""
    for starter in source.files:
        target = _staging_target(staging, starter.path, field="starter_files path")
        if target == staging:
            raise BuildError(f"starter_files path names no file: {starter.path!r}", boundary=FailureBoundary.TASK)
        _unlinked(target, staging=staging)
        if target.is_dir():
            _clear(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(starter.content, encoding="utf-8")


def _staging_target(staging: Path, relative: str, *, field: str) -> Path:
    """Where ``relative`` lands in the staging tree, with the containment rule applied.

    An absolute path is refused rather than quietly joined. A criterion *reads* an absolute path
    as workspace-relative, because reading outside is impossible anyway; a template *writes*, and
    writing ``<workspace>/etc/passwd`` when the author asked for ``/etc/passwd`` does something
    other than what they asked for, silently.
    """
    if relative.startswith(("/", "\\")) or DRIVE_PREFIX.match(relative):
        raise BuildError(
            f"{field} escapes the workspace: {relative!r} is an absolute path", boundary=FailureBoundary.TASK
        )
    try:
        contained = contain(PurePosixPath("/root"), relative)
    except WorkspaceEscapeError as exc:
        raise BuildError(f"{field} escapes the workspace: {relative!r}", boundary=FailureBoundary.TASK) from exc
    return staging.joinpath(*contained.relative_to("/root").parts)


def _place(item: Path, destination: Path, *, staging: Path) -> None:
    """Put one template entry at ``destination``, replacing whatever is already there: an entry of
    another type (a file where a directory comes, a directory where a file comes) is removed first,
    so the last source wins."""
    _unlinked(destination, staging=staging)
    if item.is_symlink():
        _clear(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(item.readlink(), target_is_directory=item.is_dir())
    elif item.is_dir():
        if destination.exists() and not destination.is_dir():
            _clear(destination)
        destination.mkdir(parents=True, exist_ok=True)
    elif item.is_file():
        if destination.is_dir():
            _clear(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, destination)


def _unlinked(destination: Path, *, staging: Path) -> None:
    """Make ``destination`` safe to write: no link at it, and no link on its way out of ``staging``.

    A link an earlier source placed is preserved as a link, so a later write to the same name,
    or under a linked directory, would otherwise follow it onto the host.

    Raises:
        BuildError: a parent of ``destination`` resolves outside the staging tree.
    """
    if not host.host_inside(destination.parent, staging):
        raise BuildError(
            f"{destination.relative_to(staging)} would be written through a link out of the workspace",
            boundary=FailureBoundary.TASK,
        )
    if destination.is_symlink():
        destination.unlink()


def _clear(destination: Path) -> None:
    if not destination.is_symlink() and not destination.exists():
        return
    if destination.is_dir() and not destination.is_symlink():
        shutil.rmtree(destination)
    else:
        destination.unlink()


def _re_included(relative: PurePosixPath, include_patterns: Sequence[str]) -> bool:
    """Whether an ignored template path is explicitly re-included.

    ``*`` does not stop at ``/`` here, unlike gitignore: an include pattern can only widen what
    the ignore list rejected, so being permissive cannot hide a file the author wanted.
    """
    text = relative.as_posix()
    return any(fnmatchcase(text, pattern.replace("\\", "/").removeprefix("./")) for pattern in include_patterns)


async def adopted_build(env: Environment, *, ignore: frozenset[str] = frozenset()) -> WorkspaceBuild:
    """The build of a workspace that already exists: the environment's roots, nothing installed.

    What a detached grade and an agent judge work over. A ``.venv`` a previous build left in the
    workspace is adopted as the toolchain, so a criterion command runs on the interpreter it ran
    on during the run. It is adopted only when its ``python`` resolves here: a container's venv
    graded on the host links to an interpreter only the image has. In a container the HOME is
    `CONTAINER_HOME`, as the run's `HomeStep` made it; on the host the build has none.
    """
    home = CONTAINER_HOME if env.capabilities.isolation == "container" else None
    build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=ignore, home=home)
    build.venv_bin = await _adopted_venv_bin(env, f"{build.root}/{VENV_DIRNAME}")
    return build


def declared_trees(sandbox: SandboxConfig) -> dict[str, list[str]]:
    """The workspace-root tree each non-empty ``env_packages`` list installs, mapped to that list."""
    trees: dict[str, list[str]] = {}
    if sandbox.python is not None and sandbox.python.env_packages:
        trees[VENV_DIRNAME] = list(sandbox.python.env_packages)
    if sandbox.node is not None and sandbox.node.env_packages:
        trees[NODE_MODULES_DIRNAME] = list(sandbox.node.env_packages)
    return trees


@dataclass(frozen=True)
class ReinstallStep:
    """Keep every `declared_trees` tree the workspace has, and install again each one it lost.

    A kept ``.venv`` becomes the toolchain by `adopted_build`'s rule. A lost tree is installed
    by the step that built it during the run. A failed or cancelled install removes that tree,
    so a later grade does not adopt half a toolchain.
    """

    sandbox: SandboxConfig

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        steps: dict[str, BuilderStep] = {
            VENV_DIRNAME: PythonEnvStep(self.sandbox.python),
            NODE_MODULES_DIRNAME: NodeEnvStep(self.sandbox.node),
        }
        for tree in declared_trees(self.sandbox):
            path = f"{build.root}/{tree}"
            if await env.exists(path):
                if tree == VENV_DIRNAME and build.venv_bin is None:
                    build.venv_bin = await _adopted_venv_bin(env, path)
                continue
            try:
                await steps[tree].apply(env, build)
            except (EnvError, asyncio.CancelledError):
                await finished(remove_after_failure(env, path))
                raise


async def _adopted_venv_bin(env: Environment, venv: str) -> str | None:
    """The venv's executables directory when its ``python`` resolves in this environment, else ``None``."""
    for bin_dir, python in (("bin", "python"), ("Scripts", "python.exe")):
        if await env.exists(f"{venv}/{bin_dir}/{python}"):
            return f"{venv}/{bin_dir}"
    return None


async def _venv_bin(env: Environment, venv: str) -> str:
    """Where the venv put its executables: ``bin`` everywhere but Windows, which uses ``Scripts``."""
    return f"{venv}/bin" if await env.exists(f"{venv}/bin") else f"{venv}/Scripts"


async def _node_versions(env: Environment, root: PurePosixPath, packages: Sequence[str]) -> dict[str, str]:
    """The installed version of each package the task asked for, read from its own manifest."""
    versions: dict[str, str] = {}
    for name in sorted({_package_name(spec) for spec in packages}):
        manifest = f"{root}/{NODE_MODULES_DIRNAME}/{name}/package.json"
        if not await env.exists(manifest):
            continue
        try:
            data = json.loads((await env.read(manifest)).decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, OSError):
            continue
        versions[name] = str(data.get("version", "unknown")) if isinstance(data, dict) else "unknown"
    return versions


def _package_name(spec: str) -> str:
    """``@scope/pkg@1.2.3`` and ``pkg@1.2.3`` both answer with the name alone."""
    if spec.startswith("@"):
        return "@" + spec[1:].split("@", 1)[0]
    return spec.split("@", 1)[0]


def _is_missing_tool(result: CommandResult) -> bool:
    """Whether a command failed because its binary is not on this environment's PATH: a shell
    reports 127, or a direct spawn could not start. No tool's own text is read.
    """
    return result.exit_code == 127 or (result.error is not None and result.error.startswith(SPAWN_FAILED))


def _failed_with_the_tool(result: CommandResult) -> bool:
    """A failure to retry: the tool ran and failed. A missing tool is not retried."""
    return result.exit_code != 0 and not _is_missing_tool(result)


async def _retried_install(
    env: Environment, argv: list[str], *, overlay: dict[str, str] | None = None, path_prepend: Sequence[str] = ()
) -> CommandResult:
    """Run one install command under `INSTALL_RETRY`; a missing tool returns at once, for the fallback."""
    return await retry_command(
        lambda: env.exec(argv, env=overlay, path_prepend=path_prepend, timeout_seconds=INSTALL_TIMEOUT_SECONDS),
        policy=INSTALL_RETRY,
        what=shlex.join(argv),
        retryable=_failed_with_the_tool,
    )
