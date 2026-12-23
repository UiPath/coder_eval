"""The workspace: how it is built, what a criterion may see of it, and what survives the run.

`build_workspace` runs `build_steps` against an environment and returns the facts the phases
above need; `grade_workspace` runs `regrade_steps`, defined beside them. `EnvWorkspace` is the
`kernel.ports.Workspace` a criterion is handed — the only view of the agent's files that exists
above this layer. `preserve` decides what is still there when the run is over.

Rationale: docs/adr/0011-material-home-and-the-workspace.md#every-grade-installs-lost
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncGenerator, Mapping, Sequence
from pathlib import Path, PurePosixPath

from coder_eval.env import host
from coder_eval.env.build import RESERVED_OVERLAY_NAMES, BuilderStep, WorkspaceBuild
from coder_eval.env.commands import CommandsStep
from coder_eval.env.home import HomeStep
from coder_eval.env.host import copy_tree, extended_length, host_inside, open_to_owner, remove_tree, still_there
from coder_eval.env.ignore import (
    DEPENDENCY_TREES,
    NODE_MODULES_DIRNAME,
    NPM_PREFIX_SUBDIR,
    VENV_DIRNAME,
    effective_ignore_patterns,
    should_ignore_path,
)
from coder_eval.env.paths import WorkspaceEscapeError, contain, format_matches, is_within, resolve_files
from coder_eval.env.plugins import PluginStep
from coder_eval.env.protocol import BuildError, EnvError, Environment
from coder_eval.env.recorder import RecorderStep
from coder_eval.env.registry import builder_steps
from coder_eval.env.steps import (
    ImageVersionsStep,
    MockPathStep,
    NodeEnvStep,
    PythonEnvStep,
    ReinstallStep,
    TemplateStep,
    adopted_build,
    declared_trees,
)
from coder_eval.kernel.cancel import finished
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.inputs.templates import TemplateDirSource
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.execution import CommandResult
from coder_eval.schema.records.plan import TaskPlan


logger = logging.getLogger(__name__)

NODE_BIN_SUBDIR = f"{NODE_MODULES_DIRNAME}/.bin"


def build_steps(
    task_plan: TaskPlan, *, host_home: Path | None = None, home_files: tuple[str, ...] = ()
) -> list[BuilderStep]:
    """The steps that build a run's workspace, in 0.12.7's order, each for `apply_step`.

    First the image's declared versions, before anything in the environment can change them; then
    files, PATH, toolchains, HOME, plugins, the registered workspace steps (`env.registry`), then
    ``pre_run``. The recorder comes before the mock directories so its shims sit first on the
    prepend, and `HomeStep` after both so its profiles export the whole PATH. ``host_home``
    (default: this user's HOME) and ``home_files`` are what an isolated HOME copies. The run's
    `post_run` is not here: it runs after the grade (`grade_env.post_run_after_grade`).
    """
    task = require_task(task_plan)
    sandbox = task.sandbox
    plugins = [PluginStep(task_plan.staged_plugins)] if task_plan.staged_plugins is not None else []
    return [
        ImageVersionsStep(),
        TemplateStep(sandbox.template_sources or (), sandbox.ignore_patterns),
        RecorderStep(sandbox.record_cli or (), sandbox.mock_path_dirs or ()),
        MockPathStep(sandbox.mock_path_dirs or ()),
        PythonEnvStep(sandbox.python),
        NodeEnvStep(sandbox.node),
        HomeStep(host_home if host_home is not None else Path.home(), copies=home_files),
        *plugins,
        *(step_cls() for step_cls in builder_steps()),
        CommandsStep("pre_run", task.pre_run or ()),
    ]


def regrade_steps(task_plan: TaskPlan, *, copy_from: Path | None) -> list[BuilderStep]:
    """The steps a detached grade runs over an `adopted_build`, each for `apply_step`.

    A copy of ``copy_from`` when given, the mock directories, the lost dependency trees, then the
    registered steps. A registered step follows the reinstall, which can bring back the tool it
    looks for.
    """
    sandbox = require_task(task_plan).sandbox
    copied = (
        [TemplateStep([TemplateDirSource(path=str(copy_from))], sandbox.ignore_patterns or ())]
        if copy_from is not None
        else []
    )
    return [
        *copied,
        MockPathStep(sandbox.mock_path_dirs or ()),
        ReinstallStep(sandbox),
        *(step_cls() for step_cls in builder_steps()),
    ]


def post_run_step(task_plan: TaskPlan) -> CommandsStep:
    """The `post_run` step, built apart because it runs in a different phase."""
    return CommandsStep("post_run", require_task(task_plan).post_run or ())


async def build_workspace(
    env: Environment,
    task_plan: TaskPlan,
    *,
    host_home: Path | None = None,
    home_files: tuple[str, ...] = (),
) -> WorkspaceBuild:
    """Apply every step in order and return what they produced.

    Nothing is cleaned up here on failure: the environment's `stop()` owns everything it
    created, so a half-built workspace is released exactly once and by the thing that made it.

    ``host_home`` is the agent's HOME on a local environment and where it is copied from under
    docker; the caller passes it so a test can point at a `tmp_path` rather than the real one.
    ``home_files`` is what an isolated HOME copies from it (`build_steps`).

    Raises:
        BuildError: a step failed. Every failure arrives as one — an `OSError` from a copy is as
            much a failed build as a non-zero command — and carries whatever `pre_run` produced
            before it stopped.
    """
    task = require_task(task_plan)
    build = WorkspaceBuild(
        root=env.workspace_root,
        scratch=env.scratch_root,
        ignore=effective_ignore_patterns(task.sandbox.ignore_patterns),
    )
    for step in build_steps(task_plan, host_home=host_home, home_files=home_files):
        await apply_step(env, build, step)
    return build


async def grade_workspace(env: Environment, task_plan: TaskPlan, *, copy_from: Path | None) -> WorkspaceBuild:
    """The workspace a detached grade reads: the environment's own, or a filtered copy of ``copy_from``.

    The `regrade_steps` over an `adopted_build`, so a criterion sees the PATH and
    the overlay that it saw in the run.

    Raises:
        BuildError: the copy, a mock directory, an ``env_packages`` install or a registered step
            failed.
    """
    build = await adopted_build(env, ignore=effective_ignore_patterns(require_task(task_plan).sandbox.ignore_patterns))
    for step in regrade_steps(task_plan, copy_from=copy_from):
        await apply_step(env, build, step)
    return build


async def apply_step(env: Environment, build: WorkspaceBuild, step: BuilderStep) -> None:
    """Apply one step, and refuse an overlay name that the build owns.

    Raises:
        BuildError: the step failed, with whatever `pre_run` produced so far (any exception of
            the step arrives as one, at the framework boundary unless it already was a
            `BuildError`), or the overlay now holds a name of `RESERVED_OVERLAY_NAMES`.
    """
    try:
        await step.apply(env, build)
    except BuildError as exc:
        raise BuildError(str(exc), exc.results or build.pre_run, boundary=exc.boundary) from exc
    except Exception as exc:
        raise BuildError(
            f"{type(step).__name__} failed: {exc}", build.pre_run, boundary=FailureBoundary.FRAMEWORK
        ) from exc
    reserved = sorted(RESERVED_OVERLAY_NAMES & build.env_overlay.keys())
    if reserved:
        raise BuildError(
            f"{type(step).__name__} put {reserved} on the overlay; those names are the build's",
            build.pre_run,
            boundary=FailureBoundary.FRAMEWORK,
        )


class EnvWorkspace:
    """What a grading criterion may do to the files the agent left (`kernel.ports.Workspace`).

    Every read is contained: a path is workspace-relative, a match whose real path leaves the
    root is dropped, and an absent file and an escaped one are indistinguishable — which is the
    point, because an escape is a task-authoring defect and not a verdict about the agent.

    The listing and each resolved path are kept until a command runs: after the sweep only `run`
    writes the workspace during a grade, and `check_all` runs the criteria one at a time.
    """

    def __init__(
        self, env: Environment, build: WorkspaceBuild, *, commands_after: asyncio.Task[list[str] | None] | None = None
    ) -> None:
        self._env = env
        self._build = build
        self._commands_after = commands_after
        self._real_root: str | None = None
        self._listing: list[str] | None = None
        self._resolved: dict[str, str] = {}

    @property
    def root(self) -> PurePosixPath:
        return self._build.root

    async def read_text(self, path: str) -> str:
        matches = await self._matches(path)
        if not matches:
            raise FileNotFoundError(f"no file matches {path!r} in the workspace")
        if len(matches) > 1:
            raise ValueError(
                f"pattern {path!r} matches {len(matches)} files — refusing to guess which to grade: "
                + format_matches(matches)
            )
        return (await self._env.read(f"{self.root}/{matches[0]}")).decode("utf-8", errors="replace")

    async def exists(self, path: str) -> bool:
        """Whether anything is there, a directory included.

        `read_text` and `label` see files only, because a directory is never a thing to grade the
        content of. Existence is the one question a directory can answer, and a task that asserts
        ``build/`` was created is asking it.
        """
        if await self._matches(path):
            return True
        try:
            literal = contain(self.root, path)
        except WorkspaceEscapeError:
            return False
        return await self._env.exists(str(literal)) and await self._contained_absolute(str(literal))

    async def label(self, path: str) -> str:
        matches = await self._matches(path)
        return matches[0] if len(matches) == 1 else path

    async def run(
        self, cmd: str, *, timeout_seconds: float, env: Mapping[str, str], path_prepend: Sequence[str] = ()
    ) -> CommandResult:
        """Run a criterion's command against the workspace, as the agent's user, on the toolchain
        the build installed.

        The command can run code the agent wrote, so it gets the agent's uid and, when the build
        has one, the agent's HOME (ADR 0012#grade-commands-run-as-agent); a HOME in ``env`` wins.
        The three keys this adds are the ones a workspace-local Node and Python resolution needs
        and no caller can know: without them a concurrent task's ``node_modules`` up the tree
        resolves first. The build's own overlay sits under ``env``, so a command sees what a
        workspace step learned (``PLUGIN_TOOLS_DIR``); everything else comes from ``env``,
        explicitly (R06). A command waits for ``commands_after`` (the grade's integrity diff), so
        what it writes is not in the record. A command leaves no process behind (`Environment.exec`).
        """
        if self._commands_after is not None:
            await asyncio.wait({self._commands_after})
        home = {"HOME": self._build.home} if self._build.home is not None else {}
        overlay = {
            **home,
            **self._build.env_overlay,
            **env,
            "NODE_PATH": "",
            "NPM_CONFIG_PREFIX": f"{self.root}/{NPM_PREFIX_SUBDIR}",
        }
        if self._build.venv_bin is not None:
            overlay["VIRTUAL_ENV"] = str(PurePosixPath(self._build.venv_bin).parent)
        try:
            return await self._env.exec(
                cmd,
                cwd=str(self.root),
                env=overlay,
                path_prepend=self._path_prepend(path_prepend),
                timeout_seconds=timeout_seconds,
                as_agent=True,
                raise_unstarted=True,
            )
        finally:
            self._listing = None
            self._resolved.clear()

    def _path_prepend(self, extra: Sequence[str]) -> list[str]:
        """The criterion's PATH: the caller's, then the build's, then the environment's own.

        The grader layer is not on it: the shell is the grader's, and the tools that the command
        names are the workspace's (ADR 0012#grade-runs-own-tools).
        """
        venv = [self._build.venv_bin] if self._build.venv_bin is not None else []
        return [*extra, *self._build.path_prepend, *venv, f"{self.root}/{NODE_BIN_SUBDIR}"]

    async def _matches(self, path: str) -> list[str]:
        matches = resolve_files(await self._listed(), path, ignore=self._build.ignore)
        return [match for match in matches if await self._contained(match)]

    async def _listed(self) -> list[str]:
        if self._listing is None:
            self._listing = await self._env.walk(str(self.root))
        return self._listing

    async def _contained(self, relative: str) -> bool:
        """Whether the match is really inside the root, once every link on the way is resolved."""
        return await self._contained_absolute(f"{self.root}/{relative}")

    async def _contained_absolute(self, absolute: str) -> bool:
        """Both sides are resolved before they are compared; a candidate that nothing resolved is
        not inside.

        The root is resolved too, and not only the candidate: on a host whose temporary
        directory is reached through a symlink (macOS reaches ``/var`` through ``/private/var``)
        every match would otherwise look like an escape, and the workspace would read as empty.

        Raises:
            EnvError: nothing resolved the root.
        """
        if self._real_root is None:
            try:
                self._real_root = await self._env.realpath(str(self.root))
            except FileNotFoundError as exc:
                raise EnvError(f"cannot resolve the workspace root {self.root}") from exc
        if absolute not in self._resolved:
            try:
                self._resolved[absolute] = await self._env.realpath(absolute)
            except FileNotFoundError:
                return False
        return is_within(self._resolved[absolute], self._real_root)


async def preserve(
    env: Environment, *, mode: PreservationMode, artifacts: Path, keep: frozenset[str] | None
) -> Path | None:
    """Put the workspace where the run directory expects it, and make it readable.

    With ``keep`` set, dependency and cache trees are dropped first, except the root trees it
    names (from `declared_dependency_trees`). ``None`` prunes no dependency tree: no grade has seen
    this workspace yet, and a later one may need a tree the agent made. Whatever ``keep`` is, every
    symlink that resolves outside the kept tree is dropped, except inside a dependency tree, so a
    later reader cannot follow one out of it. The in-run grade runs before the drop, so it still
    follows such a link.

    ``MOVE_ON_WRITE`` moves the tree into ``artifacts``; ``DIRECT_WRITE`` is already there;
    ``NONE`` keeps nothing. It moves ``env.host_workspace`` and not ``env.workspace_root``: under
    docker the second is a path inside the container, and only the first is on this filesystem.

    The read/traverse grant is not cosmetic. A root agent (``sandbox.docker.user: root``) leaves
    root-owned files on a bind mount under a 0700 root, and the host user would otherwise see an
    empty directory. The environment first gives the workspace back to the host user
    (`Environment.give_back`), because the host can neither move nor ``chmod`` a tree that it
    does not own (ADR 0010#preserve-gives-workspace-back).

    On Windows a tree that cannot be moved within a few seconds is copied, and a source with a file
    the copy missed stays where it is (ADR 0027#windows-preserve-copies-when).
    """
    if mode is PreservationMode.NONE:
        return None
    if keep is not None:
        await _prune_dependency_trees(env, keep)
    source = env.host_workspace
    if source is None:
        because = f": {env.capture_error}" if env.capture_error else ""
        raise BuildError(f"the environment kept no host-side workspace, so there is nothing to preserve{because}")
    await env.give_back()
    await asyncio.to_thread(_move_and_grant, source, artifacts)
    return artifacts


def declared_dependency_trees(task: TaskDefinition) -> frozenset[str]:
    """The workspace-root trees `preserve` keeps: the ones the framework built for the task.

    The `declared_trees` of its ``env_packages``, plus the root ``.venv`` whenever the task
    declares ``sandbox.python``, with or without packages, because the criteria run on it.
    """
    sandbox = task.sandbox
    venv = {VENV_DIRNAME} if sandbox.python is not None else set()
    return frozenset(declared_trees(sandbox).keys() | venv)


def dependency_trees(root: Path, keep: frozenset[str]) -> list[Path]:
    """Every `DEPENDENCY_TREES` directory under ``root``, outermost first, in walk order.

    A root-level name in ``keep`` is neither returned nor entered. No returned tree is entered,
    and no symlink is followed: a link named like a tree is returned as the link itself. A
    directory the host cannot list is skipped, with a warning that names it.
    """
    found: list[Path] = []
    for directory, dirnames, _ in os.walk(root, onerror=_warn_unlisted):
        here = Path(directory)
        kept = keep if here == root else frozenset()
        trees = [name for name in dirnames if name in DEPENDENCY_TREES and name not in kept]
        found.extend(here / name for name in trees)
        dirnames[:] = [name for name in dirnames if name not in DEPENDENCY_TREES]
    return found


def _warn_unlisted(error: OSError) -> None:
    logger.warning("%s could not be listed; the preserved workspace keeps it as is", error.filename)


async def _prune_dependency_trees(env: Environment, keep: frozenset[str]) -> None:
    """Drop the trees from the host copy, and through ``env`` what the host could not delete.

    Never raises, so the move that follows always runs: a tree still there at the end is kept,
    with a warning that names it. No host copy yet prunes nothing. A docker ``working_dir`` copy is
    pruned after `stop()` captured it, and that capture already dropped the same names.
    """
    root = env.host_workspace
    if root is None:
        return
    left = await asyncio.to_thread(_remove_on_host, root, keep)
    for tree in left:
        with contextlib.suppress(OSError, EnvError):
            await env.remove(f"{env.workspace_root}/{tree.relative_to(root).as_posix()}")
    _warn_kept(await asyncio.to_thread(_present, left))


def prune_on_host(root: Path, keep: frozenset[str]) -> None:
    """`preserve`'s prune of a tree on this host, with no environment to fall back on. Never raises."""
    _warn_kept(_remove_on_host(root, keep))


def _warn_kept(trees: Sequence[Path]) -> None:
    for tree in trees:
        logger.warning("%s could not be removed from the preserved workspace; it is kept", tree)


def _remove_on_host(root: Path, keep: frozenset[str]) -> list[Path]:
    """Remove each tree (`remove_tree`: a link is unlinked, never followed; a read-only tree is opened
    to its owner and tried again) and return those still there."""
    trees = dependency_trees(root, keep)
    for tree in trees:
        remove_tree(tree, warn=False)
    return _present(trees)


def _present(paths: Sequence[Path]) -> list[Path]:
    """The paths still there, a dangling link and a path the host cannot inspect included."""
    return [path for path in paths if still_there(path)]


def _move_and_grant(source: Path, artifacts: Path) -> None:
    """Move ``source`` to ``artifacts`` and grant read: a link at ``artifacts`` is unlinked first,
    never followed, so the move cannot land in, or empty, its target."""
    if artifacts.is_symlink():
        artifacts.unlink()
    root = _long(artifacts)
    if source.resolve() != artifacts.resolve():
        artifacts.parent.mkdir(parents=True, exist_ok=True)
        if artifacts.exists():
            shutil.rmtree(root, ignore_errors=True)
        if host.POSIX:
            shutil.move(str(source), str(artifacts))
        else:
            _move_held(_long(source), root)
    dropped = _drop_escaping_links(root)
    _grant_read_traverse(root)
    if dropped:
        logger.warning(
            "the preserved workspace %s dropped %d symlink(s) that point outside it: %s",
            artifacts,
            len(dropped),
            ", ".join(dropped[:5]),
        )


def _long(path: Path) -> Path:
    """The path the move and the walks use: ``path`` on POSIX, and on Windows its extended-length
    form, so a path past 260 characters works."""
    return path if host.POSIX else Path(extended_length(os.path.abspath(path)))  # noqa: PTH100 — Windows does not normalize a prefixed path; `resolve()` would follow links


def _move_held(source: Path, artifacts: Path) -> None:
    """Windows' move of a tree that ended processes may still hold (ADR 0027#windows-preserve-copies-when).

    The rename is tried `host.RELEASE_TRIES` times, `host.RELEASE_PAUSE_SECONDS` apart, while it
    raises `PermissionError`; any other `OSError` goes to the copy at once. A copy that misses a
    file, or that cannot start, leaves ``source`` whole and says so in a WARNING; a complete copy
    removes ``source`` (`remove_tree` names what stays). An `OSError` never leaves it.
    """
    try:
        host.past_sharing(
            lambda: source.rename(artifacts),
            tries=host.RELEASE_TRIES,
            pause_seconds=host.RELEASE_PAUSE_SECONDS,
        )
        return
    except OSError as error:
        logger.warning("the workspace %s could not be moved (%s); it is copied", source, error)
    try:
        copy_tree(source, artifacts)
    except shutil.Error as error:
        missed = [str(entry[0]) for entry in error.args[0]]
        logger.warning(
            "the preserved workspace %s is a partial copy that lacks %d file(s); the whole workspace stays at %s: %s",
            artifacts,
            len(missed),
            source,
            ", ".join(missed[:5]),
        )
        return
    except OSError as error:
        logger.warning(
            "the workspace %s could not be copied to %s (%s); it stays where it is", source, artifacts, error
        )
        return
    remove_tree(source)


def _grant_read_traverse(root: Path) -> None:
    """``chmod a+rX`` over the tree: read everywhere, execute only where the owner already has it.

    Symlinks are skipped — their mode is ignored on Linux, and `chmod` would alter the target.
    """
    for path in (root, *root.rglob("*")):
        with contextlib.suppress(OSError):
            if path.is_symlink():
                continue
            mode = path.stat().st_mode
            path.chmod(mode | 0o044 | (0o011 if mode & 0o100 else 0))  # noqa: R15 reason: a root docker agent's files must be readable by the host user and a re-grade container docs/adr/0010-the-environments.md#preserve-gives-workspace-back


def _drop_escaping_links(root: Path) -> list[str]:
    """Remove every symlink that resolves outside ``root``, except inside a dependency tree; a link
    is never followed. Every directory outside a dependency tree first gains ``u+rwx`` on top of its
    mode, so a mode the agent set cannot hide a link from the walk; a link the host still cannot
    inspect or unlink stays. Under docker an absolute link to the container's own workspace path
    is such a link; a relative one is kept. Returns the dropped links, relative and POSIX."""
    dropped: list[str] = []
    open_to_owner(root)
    for top, directories, files in os.walk(root):
        parent = PurePosixPath(Path(top).relative_to(root).as_posix())
        if should_ignore_path(parent, DEPENDENCY_TREES):
            directories.clear()
            continue
        for name in directories:
            if not should_ignore_path(parent / name, DEPENDENCY_TREES):
                open_to_owner(Path(top, name))
        for name in (*directories, *files):
            path = Path(top, name)
            with contextlib.suppress(OSError):
                if path.is_symlink() and not host_inside(path, root):
                    path.unlink()
                    dropped.append((parent / name).as_posix())
    return dropped


def require_task(task_plan: TaskPlan) -> TaskDefinition:
    """The entry's resolved task.

    Raises:
        BuildError: the entry did not resolve, so there is nothing to build or grade.
    """
    if task_plan.task is None:
        raise BuildError(
            f"the plan entry for {task_plan.key} did not resolve: {task_plan.load_error}", boundary=FailureBoundary.TASK
        )
    return task_plan.task


def require_contract(task_plan: TaskPlan) -> HarnessContract:
    """The contract the entry was planned with (ADR 0003#entry-without-contract-not-run).

    Raises:
        BuildError: the entry records no contract, so it cannot run or replay under the one it was planned with.
    """
    if task_plan.harness.contract is None:
        raise BuildError(
            f"the plan entry for {task_plan.key} records no harness contract, so it cannot run under the contract "
            + "it was planned with; plan the run again",
            boundary=FailureBoundary.TASK,
        )
    return task_plan.harness.contract


REGRADE_DIR_PREFIX = "coder_eval_regrade_"
"""The prefix of the host temp directory that holds a detached grade's copy of ``artifacts/``."""


@contextlib.asynccontextmanager
async def regrade_copy(source: Path) -> AsyncGenerator[Path]:
    """An unfiltered host copy of ``source`` to grade, removed when the block ends.

    Links stay links; a link that resolves into ``source`` (absolute, relative or, on Windows, root- or
    drive-relative) is re-pointed by an absolute link to the same path in the copy, so a grade cannot
    write through it. A link that stays inside the copy, or that the host cannot resolve (on Windows, a
    target that climbs past the drive root), is left as it is. A socket, a FIFO or a device
    is left out, with a warning.
    The copy also takes what the grade installs, so a lost declared tree is installed again at each
    detached grade. The first detached grade of an ungraded row can read an undeclared dependency
    tree that the prune after it removes.
    A cancel waits for the copy and for the removal (`finished`): a thread does not stop with its task.

    Raises:
        EnvError: ``source`` could not be copied.
    """
    scratch = Path(tempfile.mkdtemp(prefix=REGRADE_DIR_PREFIX))
    try:
        copy = scratch / "workspace"
        try:
            await finished(asyncio.to_thread(_copy_for_regrade, source, copy))
        except (OSError, shutil.Error) as exc:
            raise EnvError(f"could not copy {source} to grade it: {exc}") from exc
        yield copy
    finally:
        await finished(asyncio.to_thread(remove_tree, scratch))


def _copy_for_regrade(source: Path, copy: Path) -> None:
    left_out: list[str] = []

    def special(directory: str, names: list[str]) -> list[str]:
        found = [name for name in names if not _copyable(Path(directory) / name)]
        left_out.extend(str(Path(directory) / name) for name in found)
        return found

    copy_tree(source, copy, ignore=special)
    if left_out:
        logger.warning("the grade copy leaves out %d special file(s): %s", len(left_out), left_out)
    _repoint_links(source, copy)


def _copyable(path: Path) -> bool:
    mode = path.lstat().st_mode
    return stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)


def _repoint_links(source: Path, copy: Path) -> None:
    root = source.resolve()
    for directory, dirnames, filenames in os.walk(copy):
        for name in [*dirnames, *filenames]:
            link = Path(directory) / name
            if not link.is_symlink():
                continue
            try:
                resolved = Path(os.path.realpath(link))
            except OSError:
                continue
            if resolved.is_relative_to(root):
                link.unlink()
                link.symlink_to(copy / resolved.relative_to(root))
