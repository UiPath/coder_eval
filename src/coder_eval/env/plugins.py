"""Offering the skills a run names: built once and mounted read-only under docker, referenced on
tempdir.

Under an isolated driver the authored plugin root is never visible inside the environment (ADR
0011), which is what makes a tmpfs mask unnecessary: the environment sees only a tree
the framework built and checked. Only the skill directories travel; a `README.md` at the plugin
root does not. tempdir has no isolation, so its CLI reads the authored source folders as they are.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import shutil
import tempfile
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.host import remove_tree
from coder_eval.env.protocol import BuildError, Environment
from coder_eval.kernel.cancel import finished
from coder_eval.kernel.digests import digest_tree
from coder_eval.schema.inputs.plugin_layout import (
    DEFAULT_SKILLS_SUBDIR,
    MANIFEST_RELPATH,
    is_path_segment,
    plugin_name,
    plugin_skill_dirs,
    read_manifest,
    skill_dirs,
    skill_name,
    skill_roots,
)
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.plan import StagedPlugins


PLUGINS_SUBDIR = "plugins"

PLUGIN_LINKS_SUBDIR = "plugin-links"
"""Where a bare source gets its one-link wrapper on tempdir: Claude loads no skill from a bare
folder passed as a plugin dir, and loads it through a dir whose one entry ``skills`` links to it."""

TREE_KEY_LENGTH = 16

_TREE_LOCKS: dict[str, asyncio.Lock] = {}


def tree_key(staged: StagedPlugins) -> str:
    """The name of the tree that offers ``staged``: its content, so equal plugins share one tree."""
    return hashlib.sha256(staged.model_dump_json().encode()).hexdigest()[:TREE_KEY_LENGTH]


@contextlib.contextmanager
def skill_trees() -> Generator[Path]:
    """A run's host directory of skill trees, ``0755`` so a uid agent can read it through a Linux
    bind mount, removed with every tree in it when the block ends."""
    root = Path(tempfile.mkdtemp(prefix="coder_eval_skills_"))
    try:
        root.chmod(0o755)
        yield root
    finally:
        remove_tree(root)
        for held in [path for path in _TREE_LOCKS if Path(path).parent == root]:
            del _TREE_LOCKS[held]


@dataclass(frozen=True)
class PluginStep:
    """Offer every skill: under isolation, through the run's read-only tree in Claude's two layouts.

    The roots come from `StagedPlugins.sources`, which `plan` already resolved and expanded:
    this step never sees a raw `LocalPluginConfig.path` and never resolves one.

    A tree is named by its content (`tree_key`) and built once for each run, never merged into:
    a skill an earlier plan offered cannot stand beside the ones this plan offers.

    Under no isolation nothing is copied and no digest is read: the plugin dirs are the
    sources (a bare one through a one-link wrapper) and the skill roots their skill folders.

    Raises:
        BuildError: an isolated environment has no skill trees or cannot see them (boundary
            framework), or a skill changed since `plan` (boundary task).
    """

    staged: StagedPlugins

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        if not self.staged.sources:
            return
        if env.capabilities.isolation == "none":
            links = Path(f"{build.scratch}/{PLUGIN_LINKS_SUBDIR}")
            build.plugin_dirs, build.skill_roots = await asyncio.to_thread(_reference, self.staged, links)
            return
        trees, visible = env.spec.skill_trees, env.skill_trees_root
        if trees is None or visible is None:
            raise BuildError(
                "an isolated environment offers skills only through the run's skill trees",
                boundary=FailureBoundary.FRAMEWORK,
            )
        root = f"{visible}/{await _ensure_tree(self.staged, trees)}"
        if not await env.exists(f"{root}/{DEFAULT_SKILLS_SUBDIR}"):
            raise BuildError(
                f"the environment cannot see the run's skill tree at {root}: is {trees} shared with the docker daemon?",
                boundary=FailureBoundary.FRAMEWORK,
            )
        build.plugin_root = root
        build.plugin_dirs = tuple(f"{root}/{PLUGINS_SUBDIR}/{plugin_name(Path(s))}" for s in self.staged.sources)
        build.skill_roots = (f"{root}/{DEFAULT_SKILLS_SUBDIR}",)


def _reference(staged: StagedPlugins, links: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The plugin dirs and the skill roots of the sources as they are, in declaration order.

    Raises:
        BuildError: a bare source's plugin name is not one path segment. `plan` checked it; a
            manifest edited since would put the wrapper outside the scratch directory.
    """
    plugin_dirs: list[str] = []
    for source in staged.sources:
        root = Path(source)
        if plugin_skill_dirs(root) or not skill_dirs(root):
            plugin_dirs.append(source)
            continue
        name = _segment(plugin_name(root), "plugin", source)
        wrapper = links / name
        wrapper.mkdir(parents=True, exist_ok=True)
        (wrapper / DEFAULT_SKILLS_SUBDIR).symlink_to(root)
        plugin_dirs.append(str(wrapper))
    roots = dict.fromkeys(str(found) for source in staged.sources for found in skill_roots(Path(source)))
    return tuple(plugin_dirs), tuple(roots)


async def _ensure_tree(staged: StagedPlugins, root: Path) -> str:
    """The key of ``staged``'s tree under ``root``, built on first use; a failed build is not kept.

    Every cancel of the caller still waits for its build thread (`finished`), so no thread writes
    under ``root`` after the run has removed it.
    """
    key = tree_key(staged)
    tree = root / key
    async with _TREE_LOCKS.setdefault(str(tree), asyncio.Lock()):
        if not await asyncio.to_thread(tree.is_dir):
            await finished(asyncio.to_thread(_build_tree, staged, tree))
    return key


def _build_tree(staged: StagedPlugins, tree: Path) -> None:
    """Build the docker skill tree at ``tree``, verifying each skill against the digest `plan` recorded.

    The tree is built beside ``tree`` and renamed into place whole, so a tree under its key is
    always a finished one. Every directory and manifest the build makes is readable by any uid,
    whatever the umask; a copied skill keeps its source modes.

    Raises:
        BuildError: a skill's tree changed since `plan`. The run offered a specific tree and the
            agent must get that tree, not whatever the directory holds now. Nothing is left.
    """
    partial = tree.with_name(f".{tree.name}.partial")
    remove_tree(partial)
    try:
        _make_dir(partial)
        skills_view = _make_dir(partial / DEFAULT_SKILLS_SUBDIR)
        plugins_dir = _make_dir(partial / PLUGINS_SUBDIR)
        for source in staged.sources:
            root = Path(source)
            name = _segment(plugin_name(root), "plugin", source)
            plugin_dir = _make_dir(plugins_dir / name)
            _make_dir(plugin_dir / DEFAULT_SKILLS_SUBDIR)
            _write_manifest(root, plugin_dir, name)
            for skill_dir in skill_dirs(root):
                offered = _segment(skill_name(skill_dir), "skill", str(skill_dir))
                copied = plugin_dir / DEFAULT_SKILLS_SUBDIR / offered
                _copy_skill(skill_dir, copied)
                _require_unchanged(offered, copied, staged)
                _copy_skill(copied, skills_view / offered)
        partial.rename(tree)
    except BaseException:
        remove_tree(partial)
        raise


def _segment(name: str, kind: str, source: str) -> str:
    """``name``, refused when it is not one path segment.

    Raises:
        BuildError: `plan` checked the name; a manifest or a frontmatter edited since would put a
            write outside the tree.
    """
    if not is_path_segment(name):
        raise BuildError(f"{kind} name {name!r} of {source} is not one path segment", boundary=FailureBoundary.TASK)
    return name


def _make_dir(path: Path) -> Path:
    """A directory of the tree the framework makes: ``0755``, whatever the umask."""
    path.mkdir(exist_ok=True)
    path.chmod(0o755)
    return path


def _write_manifest(root: Path, plugin_dir: Path, name: str) -> None:
    """The docker copy's manifest: the plugin's own, or a name-only one for a bare skills directory."""
    manifest = _make_dir(plugin_dir / MANIFEST_RELPATH[0]) / MANIFEST_RELPATH[1]
    declared = read_manifest(root) or {"name": name}
    manifest.write_text(json.dumps(declared), encoding="utf-8")
    manifest.chmod(0o644)


def _copy_skill(source: Path, target: Path) -> None:
    """Copy one skill directory for the docker skill tree, links kept as links.

    A link out of the skill dangles inside the environment, and `digest_tree` does not see it:
    a skill must be self-contained. Following links instead would copy arbitrary host paths in,
    which is the thing copy-in exists to prevent.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)


def _require_unchanged(offered: str, copied: Path, staged: StagedPlugins) -> None:
    """Refuse a skill whose docker skill tree is not the one `plan` recorded.

    The COPY is digested, not the source. Digesting the source answers "did the author change it
    since plan"; digesting the copy answers that and "did the copy deliver it", which is the
    question the agent's outcome actually depends on.
    """
    recorded = staged.digests.get(offered)
    if recorded is None:
        return
    current = digest_tree(copied)
    if current != recorded:
        raise BuildError(
            f"plugin skill {offered!r} changed since plan: {recorded} != {current}. The run offered "
            + "a specific tree and the agent must get that tree.",
            boundary=FailureBoundary.TASK,
        )
