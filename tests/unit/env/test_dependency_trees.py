"""Which trees a preserved workspace drops, and which root trees it keeps for the task (ADR 0011)."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.workspace import declared_dependency_trees, dependency_trees
from coder_eval.schema.inputs.task import TaskDefinition
from tests import factories


def _symlink(link: Path, target: Path) -> None:
    link.symlink_to(target, target_is_directory=True)


def _tree(root: Path, outside: Path, link: Callable[[Path, Path], None] = _symlink) -> None:
    for directory in (".venv/bin", "a/b/__pycache__", "x/node_modules/y/node_modules", ".cache", "src"):
        (root / directory).mkdir(parents=True)
    (root / "venv").write_text("a file named like a tree", encoding="utf-8")
    link(root / "node_modules", outside)


EVERY_TREE = [".cache", ".venv", "a/b/__pycache__", "node_modules", "x/node_modules"]
"""What `_tree` holds, its ``node_modules`` link counted once and its target's ``.venv`` never."""


@pytest.mark.skipif(os.name == "nt", reason="a directory symlink needs privileges on Windows")
class TestDependencyTrees:
    def test_every_tree_is_found_once_and_never_entered(self, tmp_path: Path) -> None:
        root, outside = tmp_path / "ws", tmp_path / "outside"
        outside.mkdir()
        (outside / ".venv").mkdir()
        _tree(root, outside)
        found = dependency_trees(root, frozenset())
        assert sorted(path.relative_to(root).as_posix() for path in found) == EVERY_TREE

    def test_a_kept_name_is_kept_at_the_root_only(self, tmp_path: Path) -> None:
        root, outside = tmp_path / "ws", tmp_path / "outside"
        outside.mkdir()
        _tree(root, outside)
        (root / "sub" / ".venv").mkdir(parents=True)
        (root / ".venv" / "lib" / "__pycache__").mkdir(parents=True)
        found = dependency_trees(root, frozenset({".venv"}))
        assert sorted(path.relative_to(root).as_posix() for path in found) == [
            ".cache",
            "a/b/__pycache__",
            "node_modules",
            "sub/.venv",
            "x/node_modules",
        ]


def test_the_codex_skill_copies_are_dropped_whatever_the_task_keeps(tmp_path: Path) -> None:
    """The adapter's copies in ``.agents/skills`` are framework output, like a cache: never kept."""
    (tmp_path / ".agents" / "skills" / "a").mkdir(parents=True)
    kept = declared_dependency_trees(_task({"python": None, "node": {"env_packages": ["left-pad"]}}))
    assert dependency_trees(tmp_path, kept) == [tmp_path / ".agents"]


@pytest.mark.skipif(os.name != "nt", reason="a directory junction exists on Windows only")
def test_a_junction_named_like_a_tree_is_found_once_and_never_entered(tmp_path: Path) -> None:
    import _winapi

    root, outside = tmp_path / "ws", tmp_path / "outside"
    (outside / ".venv").mkdir(parents=True)
    _tree(root, outside, link=lambda link, target: _winapi.CreateJunction(str(target), str(link)))
    assert (root / "node_modules").is_junction()
    found = dependency_trees(root, frozenset())
    assert sorted(path.relative_to(root).as_posix() for path in found) == EVERY_TREE


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX modes that bind a non-root user")
def test_a_directory_the_host_cannot_list_is_named_in_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "locked" / "node_modules").mkdir(parents=True)
    (tmp_path / "locked").chmod(0o000)
    try:
        with caplog.at_level(logging.WARNING, logger="coder_eval.env.workspace"):
            assert dependency_trees(tmp_path, frozenset()) == []
    finally:
        (tmp_path / "locked").chmod(0o700)
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(tmp_path / "locked") in warnings[0]


def test_an_empty_workspace_has_no_trees(tmp_path: Path) -> None:
    assert dependency_trees(tmp_path, frozenset()) == []


def test_the_criterion_npm_prefix_at_the_root_is_dropped_beside_a_kept_node_modules(tmp_path: Path) -> None:
    """No `post_run` removes `.npm-prefix` now, so the prune does, and no task keeps it."""
    (tmp_path / ".npm-prefix" / "lib").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    kept = declared_dependency_trees(_task({"python": None, "node": {"env_packages": ["left-pad"]}}))
    assert dependency_trees(tmp_path, kept) == [tmp_path / ".npm-prefix"]


def _task(sandbox: dict[str, Any]) -> TaskDefinition:
    return factories.task(sandbox=sandbox)


@pytest.mark.parametrize(
    ("sandbox", "expected"),
    [
        ({"python": None}, frozenset()),
        ({}, frozenset({".venv"})),
        ({"python": {"env_packages": []}}, frozenset({".venv"})),
        ({"python": None, "node": {"env_packages": []}}, frozenset()),
        ({"python": {"env_packages": ["requests"]}}, frozenset({".venv"})),
        ({"python": None, "node": {"env_packages": ["left-pad"]}}, frozenset({"node_modules"})),
        (
            {"python": {"env_packages": ["requests"]}, "node": {"env_packages": ["left-pad"]}},
            frozenset({".venv", "node_modules"}),
        ),
    ],
    ids=["no-python", "default-python", "python-no-packages", "node-no-packages", "python", "node", "both"],
)
def test_a_task_keeps_the_root_trees_the_framework_built_for_it(
    sandbox: dict[str, Any], expected: frozenset[str]
) -> None:
    assert declared_dependency_trees(_task(sandbox)) == expected
