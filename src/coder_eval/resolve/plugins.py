"""What ``agent.plugins`` offers: the skills each root holds, and a digest of each.

A plugin root is read the way Claude Code reads it — the default ``skills/`` plus every
manifest-declared path inside the root, where a path may parent skills or be one skill, and a
root holding ``SKILL.md`` is a single-skill plugin. A bare skills directory is accepted too. A
skill's name is its ``SKILL.md`` frontmatter ``name``, else its directory name.

Staging the tree is `env/plugins.py`'s; this validates and digests only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from coder_eval.kernel.digests import digest_tree
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.resolve.paths import AuthoredPathError, authored_path
from coder_eval.schema.inputs.agent_config import LocalPluginConfig
from coder_eval.schema.inputs.criteria import SkillTriggeredCriterion
from coder_eval.schema.inputs.plugin_layout import (
    is_path_segment,
    plugin_name,
    plugin_skill_dirs,
    skill_dirs,
    skill_name,
)
from coder_eval.schema.inputs.task import TaskDefinition


class PluginStagingError(TaskResolutionError):
    """A ``plugins:`` entry yielding no skill, a duplicate name, or an unresolvable path."""


def resolve_plugin_path(raw: str, *, environ: Mapping[str, str]) -> Path:
    """``raw`` with ``$VAR`` expanded, resolved against the process working directory.

    Raises:
        PluginStagingError: the path still names an undefined variable, or is not a directory.
    """
    try:
        return authored_path(raw, base=None, environ=environ, field="agent.plugins path", must_be="directory")
    except AuthoredPathError as e:
        raise PluginStagingError(str(e), path="agent.plugins") from e


def _layout(read: Callable[[Path], list[Path]], root: Path) -> list[Path]:
    """A `plugin_layout` reader on ``root``, with a refusal re-raised as this layer's error type."""
    try:
        return read(root)
    except ValueError as exc:
        raise PluginStagingError(str(exc), path="agent.plugins") from exc


def _claim_name(kind: str, name: str, source: Path, taken: Mapping[str, Path], hint: str) -> None:
    """Refuse a name that is not one path segment, or that another source already took.

    Case is folded because the staged names become directory entries on a filesystem that may
    fold case itself.
    """
    if not is_path_segment(name):
        raise PluginStagingError(
            f"agent.plugins {source}: {kind} name {name!r} is not one path segment; {hint}", path="agent.plugins"
        )
    for other, previous in taken.items():
        if other.casefold() == name.casefold() and previous != source:
            raise PluginStagingError(
                f"ambiguous {kind} name {name!r}: agent.plugins offers it from both {previous} and {source}; {hint}",
                path="agent.plugins",
            )


def scan_plugin_skills(plugins: Sequence[LocalPluginConfig], *, environ: Mapping[str, str]) -> dict[str, Path]:
    """Skill name -> its directory, over every entry and every accepted layout.

    Raises:
        PluginStagingError: an unresolvable path, a name that is not one path segment, one name
            from two sources, or no skill at all.
    """
    skills: dict[str, Path] = {}
    for plugin in plugins:
        for skill_dir in _layout(skill_dirs, resolve_plugin_path(plugin["path"], environ=environ)):
            name, source = skill_name(skill_dir), skill_dir.resolve()
            _claim_name("skill", name, source, skills, "rename it in its SKILL.md frontmatter")
            skills[name] = source
    if not skills:
        paths = [plugin["path"] for plugin in plugins]
        raise PluginStagingError(
            f"agent.plugins {paths} offers no skill: point each path at a plugin root holding "
            + "skills/<name>/SKILL.md or at a bare skills directory holding <name>/SKILL.md",
            path="agent.plugins",
        )
    return skills


def scan_plugin_roots(
    plugins: Sequence[LocalPluginConfig], *, environ: Mapping[str, str]
) -> dict[str, tuple[Path, bool]]:
    """Plugin name -> (resolved root, wrapped), where a wrapped root is a bare skills directory.

    A root is wrapped when Claude Code would load no skill from it as a plugin but it holds
    ``<name>/SKILL.md`` skills.

    Raises:
        PluginStagingError: an unresolvable path, a name that is not one path segment, or one
            plugin name from two roots.
    """
    roots: dict[str, tuple[Path, bool]] = {}
    for plugin in plugins:
        root = resolve_plugin_path(plugin["path"], environ=environ)
        name = plugin_name(root)
        taken = {other: previous for other, (previous, _wrapped) in roots.items()}
        _claim_name("plugin", name, root, taken, "set a distinct name in its .claude-plugin/plugin.json")
        roots[name] = (root, not _layout(plugin_skill_dirs, root) and bool(_layout(skill_dirs, root)))
    return roots


def plugin_sources(plugins: Sequence[LocalPluginConfig], *, environ: Mapping[str, str]) -> list[str]:
    """The resolved authored roots, in declaration order — what the plan records."""
    return [str(resolve_plugin_path(plugin["path"], environ=environ)) for plugin in plugins]


def _roots_key(plugins: Sequence[LocalPluginConfig], environ: Mapping[str, str]) -> tuple[Path, ...]:
    return tuple(resolve_plugin_path(plugin["path"], environ=environ) for plugin in plugins)


@dataclass
class PluginReads:
    """The plugin readers, each tree read once for one compile.

    One compile creates one; a later compile starts empty, so an edit between two plans is
    seen. A scan that raised is not kept. Each result is a copy, so a caller cannot change it.
    """

    _skills: dict[tuple[Path, ...], dict[str, Path]] = field(default_factory=dict)
    _roots: dict[tuple[Path, ...], dict[str, tuple[Path, bool]]] = field(default_factory=dict)
    _digests: dict[Path, str] = field(default_factory=dict)

    def skills(self, plugins: Sequence[LocalPluginConfig], *, environ: Mapping[str, str]) -> dict[str, Path]:
        """``scan_plugin_skills`` for these plugins, scanned once per set of resolved roots."""
        key = _roots_key(plugins, environ)
        if key not in self._skills:
            self._skills[key] = scan_plugin_skills(plugins, environ=environ)
        return dict(self._skills[key])

    def roots(
        self, plugins: Sequence[LocalPluginConfig], *, environ: Mapping[str, str]
    ) -> dict[str, tuple[Path, bool]]:
        """``scan_plugin_roots`` for these plugins, scanned once per set of resolved roots."""
        key = _roots_key(plugins, environ)
        if key not in self._roots:
            self._roots[key] = scan_plugin_roots(plugins, environ=environ)
        return dict(self._roots[key])

    def digests(self, skills: Mapping[str, Path]) -> dict[str, str]:
        """Skill name -> `digest_tree` of its directory, each directory digested once."""
        for directory in skills.values():
            if directory not in self._digests:
                self._digests[directory] = digest_tree(directory)
        return {name: self._digests[directory] for name, directory in sorted(skills.items())}


def validate_plugins(task: TaskDefinition, *, environ: Mapping[str, str], reads: PluginReads) -> None:
    """Refuse a plugin set the run cannot honour; a no-op when ``plugins`` is unset or empty.

    It also refuses a ``skill_triggered`` criterion naming a skill the plugins do not offer,
    before the run is paid for. A name still holding a ``${row...}`` placeholder is checked on
    its expanded row instead.

    ``reads`` is the compile's memo of the two scans.

    Raises:
        PluginStagingError: see the two scans, or a ``skill_triggered`` target not offered.
    """
    plugins = task.agent.plugins if task.agent is not None else None
    if not plugins:
        return
    offered = reads.skills(plugins, environ=environ)
    reads.roots(plugins, environ=environ)
    targets = {c.skill_name for c in task.success_criteria if isinstance(c, SkillTriggeredCriterion)}
    missing = sorted(name for name in targets if "${" not in name and name not in offered)
    if missing:
        raise PluginStagingError(
            f"skill_triggered names skill(s) {missing} but agent.plugins offers only {sorted(offered)}: "
            + "the positive control cannot run. With agent.plugins set, the skill under test must come "
            + "from a plugin path (a skill from a template or setting_sources is not offered).",
            path="agent.plugins",
        )
