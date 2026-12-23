"""How Claude Code reads a plugin directory: where its skills are, and what they are called.

Pure path logic over an already-resolved root. `resolve` asks it at plan time to decide what a
run offers; `env` asks it again at build time to decide what to copy in, and cannot import
`resolve`. One reading, so the staged tree and the recorded offer cannot disagree.

Nothing here raises a `resolve` error type: a refusal is a plain `ValueError`, and the caller
that owns the YAML field re-raises it with the field named.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml


MANIFEST_RELPATH = (".claude-plugin", "plugin.json")
DEFAULT_SKILLS_SUBDIR = "skills"
SKILL_FILE = "SKILL.md"


def read_manifest(root: Path) -> dict[str, Any]:
    """The parsed manifest, or ``{}`` when it is absent, unreadable or not an object.

    An absent manifest is the documented "this is a bare skills directory" case, not a failure.
    """
    manifest = root.joinpath(*MANIFEST_RELPATH)
    if not manifest.is_file():
        return {}
    try:
        data: Any = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def declared_skill_paths(root: Path) -> list[Path]:
    """The manifest's own ``skills`` paths, resolved, in declaration order.

    ``root`` must already be resolved -- both callers resolve it before they ask. Comparing a
    resolved candidate against an unresolved root refuses every valid path wherever a link is in
    the way, which on macOS is any path under ``/var``.

    A ``skills`` value that is neither a string nor a list is no declaration, not an error:
    Claude Code ignores it and still reads the default ``skills/``.

    Raises:
        ValueError: a declared path leaves the plugin root.
    """
    value = read_manifest(root).get("skills")
    if isinstance(value, str):
        declared = [value]
    elif isinstance(value, list):
        declared = [entry for entry in value if isinstance(entry, str)]
    else:
        declared = []
    paths: list[Path] = []
    for relative in declared:
        path = (root / relative).resolve()
        if not path.is_relative_to(root):
            raise ValueError(
                f"agent.plugins {root}: manifest skills path {relative!r} leaves the plugin root; "
                + "Claude Code loads no skill from it"
            )
        paths.append(path)
    return paths


def is_path_segment(name: str) -> bool:
    """Whether ``name`` is one directory entry: not empty, not ``.`` or ``..``, no separator or NUL."""
    return name not in {"", ".", ".."} and not any(char in name for char in "/\\\x00")


def plugin_name(root: Path) -> str:
    """The manifest ``name`` when it is a non-empty string, else the directory name."""
    name = read_manifest(root).get("name")
    return name if isinstance(name, str) and name else root.name


def skill_name(skill_dir: Path) -> str:
    """The frontmatter ``name`` of the skill's ``SKILL.md``, else its directory name."""
    text = (skill_dir / SKILL_FILE).read_text(encoding="utf-8", errors="replace")
    if text.startswith("---"):
        front, _, _rest = text[3:].partition("\n---")
        try:
            data: Any = yaml.safe_load(front)
        except yaml.YAMLError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"].strip():
            return str(data["name"]).strip()
    return skill_dir.name


def plugin_skill_dirs(root: Path) -> list[Path]:
    """The skill directories Claude Code loads from ``root`` as a plugin, in its reading order."""
    candidates = [root / DEFAULT_SKILLS_SUBDIR, *declared_skill_paths(root)]
    found: list[Path] = []
    for candidate in candidates:
        if (candidate / SKILL_FILE).is_file():
            found.append(candidate)
        elif candidate.is_dir():
            found += [skill_file.parent for skill_file in sorted(candidate.glob(f"*/{SKILL_FILE}"))]
    if found:
        return found
    return [root] if (root / SKILL_FILE).is_file() else []


def skill_dirs(root: Path) -> list[Path]:
    """Every skill directory one root offers: the plugin reading, else a bare skills directory."""
    return plugin_skill_dirs(root) or [skill_file.parent for skill_file in sorted(root.glob(f"*/{SKILL_FILE}"))]


def skill_roots(root: Path) -> list[Path]:
    """The folders a skills-folder CLI loads ``root``'s skills from, in order, without duplicates.

    The parent of each skill directory, or the skill directory itself when it is ``root``. It reads
    `skill_dirs`, so it offers what `plan` recorded and what the docker copy stages.
    """
    found: list[Path] = []
    for skill_dir in skill_dirs(root):
        candidate = root if skill_dir == root else skill_dir.parent
        if candidate not in found:
            found.append(candidate)
    return found
