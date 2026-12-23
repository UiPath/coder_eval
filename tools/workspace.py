"""The uv workspace's plugin trees and the plugin packages in them, read from the root ``pyproject.toml``.

A tree is a top-level directory that ``[tool.uv.workspace].members`` names as ``<tree>/*``. A plugin
package is a ``coder_eval_*`` directory with an ``__init__.py`` one level below a member. A package
is released when its member's manifest is one of `tools.set_version.manifests`.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from pathlib import Path

from tools.set_version import manifests


REPO = Path(__file__).resolve().parents[1]
_MEMBER_SUFFIX = "/*"


def extension_trees(repo: Path = REPO) -> tuple[str, ...]:
    """Each tree of workspace members, in the order ``members`` lists them.

    Raises:
        ValueError: a member is not written ``<tree>/*`` with a one-segment tree.
    """
    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    members: list[str] = pyproject["tool"]["uv"]["workspace"]["members"]
    trees = [member.removesuffix(_MEMBER_SUFFIX) for member in members]
    malformed = [m for m, tree in zip(members, trees, strict=True) if m == tree or not tree or "/" in tree]
    if malformed:
        raise ValueError(f"a workspace member is not <tree>/*: {malformed}")
    return tuple(trees)


EXTENSION_TREES: tuple[str, ...] = extension_trees()
"""The trees of this repository's workspace members."""


def extension_packages(repo: Path = REPO) -> list[Path]:
    """Every plugin package directory under ``repo``: the trees in workspace order, each sorted by path."""
    return [
        init.parent
        for tree in extension_trees(repo)
        for init in sorted(repo.glob(f"{tree}/*/coder_eval_*/__init__.py"))
    ]


def unreleased_manifests(repo: Path = REPO) -> list[Path]:
    """Each workspace member's manifest, relative to ``repo``, that `manifests` does not name, sorted by path."""
    released = set(manifests(repo))
    found = [path.relative_to(repo) for tree in extension_trees(repo) for path in repo.glob(f"{tree}/*/pyproject.toml")]
    return sorted(path for path in found if path not in released)


def unreleased_packages(repo: Path = REPO) -> frozenset[str]:
    """The name of each plugin package whose member has no manifest the release builds."""
    unreleased = set(unreleased_manifests(repo))
    return frozenset(
        package.name
        for package in extension_packages(repo)
        if (package.parent / "pyproject.toml").relative_to(repo) in unreleased
    )


def released_kinds[C: type](kinds: Mapping[str, C], repo: Path = REPO) -> dict[str, C]:
    """``kinds`` without each kind whose class lives in an unreleased package, which the public pages never name."""
    unreleased = unreleased_packages(repo)
    return {kind: cls for kind, cls in kinds.items() if cls.__module__.split(".")[0] not in unreleased}
