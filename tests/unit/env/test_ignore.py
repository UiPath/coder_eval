"""The three ignore lists, and how a task widens the first one."""

from __future__ import annotations

from pathlib import PurePosixPath

import pytest

from coder_eval.env.ignore import (
    DEFAULT_IGNORE_PATTERNS,
    DEPENDENCY_TREES,
    NODE_MODULES_DIRNAME,
    VENV_DIRNAME,
    WORKSPACE_CAPTURE_IGNORE,
    effective_ignore_patterns,
    should_ignore_path,
)


def test_the_default_set_is_the_baseline_resource_flattened() -> None:
    """Eight YAML categories, 36 entries; a Python constant is the one declaration.

    Plus `.agents`, which is the framework's own: Codex discovers a
    skill by scanning `.agents/skills/` upward from the working directory, so the launch copies
    the staged skills there — inside the workspace (arch#codex)."""
    assert len(DEFAULT_IGNORE_PATTERNS) == 37
    assert {".venv", ".git", "__pycache__", "node_modules", "dist", "*.pyc"} <= DEFAULT_IGNORE_PATTERNS


def test_the_staged_codex_skills_are_not_the_agents_own_work() -> None:
    """A file criterion, a template copy and a workspace listing all read this set."""
    assert ".agents" in DEFAULT_IGNORE_PATTERNS
    assert should_ignore_path(PurePosixPath(".agents/skills/greeting/SKILL.md"), DEFAULT_IGNORE_PATTERNS)


def test_a_negation_removes_a_default() -> None:
    assert "dist" not in effective_ignore_patterns(["!dist"])
    assert "node_modules" in effective_ignore_patterns(["!dist"])


def test_a_plain_entry_adds() -> None:
    assert "*.bak" in effective_ignore_patterns(["*.bak"])


def test_an_override_does_not_mutate_the_default_set() -> None:
    effective_ignore_patterns(["!dist", "*.bak"])
    assert "dist" in DEFAULT_IGNORE_PATTERNS
    assert "*.bak" not in DEFAULT_IGNORE_PATTERNS


@pytest.mark.parametrize("entry", ["", "   ", "!"], ids=["empty", "whitespace", "bare-negation"])
def test_a_shapeless_entry_is_refused(entry: str) -> None:
    with pytest.raises(ValueError, match="ignore pattern entry"):
        effective_ignore_patterns([entry])


@pytest.mark.parametrize(
    ("path", "ignored"),
    [
        ("node_modules", True),
        ("a/node_modules/b.js", True),
        ("a/b.pyc", True),
        ("src/app.py", False),
        ("docs/readme.md", False),
    ],
    ids=["a-part", "a-part-deep", "a-suffix-pattern", "a-source-file", "a-doc"],
)
def test_should_ignore_path_matches_a_part(path: str, ignored: bool) -> None:
    assert should_ignore_path(PurePosixPath(path), DEFAULT_IGNORE_PATTERNS) is ignored


def test_should_ignore_path_matches_the_whole_path() -> None:
    """The whole-path arm is what lets a task write ``docs/*.md``; no part equals that pattern."""
    patterns = effective_ignore_patterns(["docs/*.md"])
    assert should_ignore_path(PurePosixPath("docs/readme.md"), patterns)
    assert not should_ignore_path(PurePosixPath("src/readme.md"), patterns)


def test_should_ignore_path_reads_a_character_class() -> None:
    patterns = effective_ignore_patterns(["log[0-9].txt"])
    assert should_ignore_path(PurePosixPath("a/log3.txt"), patterns)
    assert not should_ignore_path(PurePosixPath("a/logx.txt"), patterns)


def test_the_capture_list_names_the_generic_credential_stores_and_the_noise() -> None:
    assert len(WORKSPACE_CAPTURE_IGNORE) == len(set(WORKSPACE_CAPTURE_IGNORE))
    assert set(WORKSPACE_CAPTURE_IGNORE) >= DEPENDENCY_TREES
    generic = {".aws", ".ssh", ".gnupg", ".docker", ".azure", ".netrc", ".gitconfig"}
    assert generic | {".bashrc", ".config", ".local"} <= set(WORKSPACE_CAPTURE_IGNORE)


def test_the_capture_list_names_no_harness_folder() -> None:
    """A harness's own HOME folders come from its contract (`EnvSpec.capture_ignore`), not from core."""
    assert ".claude" not in WORKSPACE_CAPTURE_IGNORE


def test_the_tree_names_are_in_both_ignore_lists() -> None:
    """A template copy skips the trees a build makes, and a capture never carries them out."""
    trees = {VENV_DIRNAME, NODE_MODULES_DIRNAME}
    assert trees <= DEFAULT_IGNORE_PATTERNS
    assert trees <= set(WORKSPACE_CAPTURE_IGNORE)


def test_the_dependency_trees_are_the_approved_names() -> None:
    """Exactly these thirteen, and never `.git`."""
    assert {
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        ".npm",
        ".npm-prefix",
        ".cache",
        ".agents",
    } == DEPENDENCY_TREES
    assert ".git" not in DEPENDENCY_TREES
