"""The workspace's plugin trees and packages, read from a ``pyproject.toml`` written for each test."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tools.workspace import (
    extension_packages,
    extension_trees,
    released_kinds,
    unreleased_manifests,
    unreleased_packages,
)


def _repo(tmp_path: Path, members: list[str]) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        f"[tool.uv.workspace]\nmembers = {json.dumps(members)}\n", encoding="utf-8"
    )
    return tmp_path


def test_the_trees_are_the_members_in_order(tmp_path: Path) -> None:
    assert extension_trees(_repo(tmp_path, ["b/*", "a/*"])) == ("b", "a")


@pytest.mark.parametrize("member", ["a", "a/x", "a/b/*", "/*"])
def test_a_member_without_the_glob_is_refused(tmp_path: Path, member: str) -> None:
    with pytest.raises(ValueError, match=re.escape(repr(member))):
        extension_trees(_repo(tmp_path, ["t/*", member]))


def test_the_packages_are_the_coder_eval_dirs_with_an_init(tmp_path: Path) -> None:
    repo = _repo(tmp_path, ["t/*"])
    for init in ("t/p/coder_eval_p/__init__.py", "t/p/tests/__init__.py", "t/p/other/__init__.py"):
        (repo / init).parent.mkdir(parents=True)
        (repo / init).touch()
    (repo / "t/p/coder_eval_q").mkdir()
    assert extension_packages(repo) == [repo / "t/p/coder_eval_p"]


def _two_trees(tmp_path: Path) -> Path:
    """A repository with one released member under ``harnesses/`` and one unreleased under ``internal/``."""
    repo = _repo(tmp_path, ["harnesses/*", "internal/*"])
    for member, package in (("harnesses/a", "coder_eval_a"), ("internal/b", "coder_eval_b")):
        (repo / member / package).mkdir(parents=True)
        (repo / member / package / "__init__.py").touch()
        (repo / member / "pyproject.toml").touch()
    return repo


def test_the_unreleased_manifests_are_the_members_the_release_does_not_build(tmp_path: Path) -> None:
    assert unreleased_manifests(_two_trees(tmp_path)) == [Path("internal/b/pyproject.toml")]


def test_a_package_whose_member_the_release_does_not_build_is_unreleased(tmp_path: Path) -> None:
    assert unreleased_packages(_two_trees(tmp_path)) == {"coder_eval_b"}


def test_the_released_kinds_leave_out_a_class_of_an_unreleased_package(tmp_path: Path) -> None:
    released = type("Released", (), {"__module__": "coder_eval_a.harness"})
    unreleased = type("Unreleased", (), {"__module__": "coder_eval_b.studio.harness"})
    kinds = {"a": released, "b": unreleased}
    assert released_kinds(kinds, _two_trees(tmp_path)) == {"a": released}
