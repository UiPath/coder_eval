"""``digest_tree``: what changes a digest, and what does not."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coder_eval.kernel.digests import digest_tree


def _tree(root: Path, **files: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = root / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


class TestDigestTree:
    def test_it_is_stable_across_two_calls(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "a", one="1", two="2")
        assert digest_tree(root) == digest_tree(root)

    def test_two_identical_trees_digest_alike(self, tmp_path: Path) -> None:
        one = _tree(tmp_path / "one", f="same")
        two = _tree(tmp_path / "two", f="same")
        assert digest_tree(one) == digest_tree(two)

    def test_a_content_change_changes_it(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "a", f="before")
        before = digest_tree(root)
        (root / "f").write_text("after", encoding="utf-8")
        assert digest_tree(root) != before

    def test_a_rename_changes_it(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "a", f="same")
        before = digest_tree(root)
        (root / "f").rename(root / "g")
        assert digest_tree(root) != before

    def test_a_new_file_changes_it(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "a", f="x")
        before = digest_tree(root)
        (root / "g").write_text("y", encoding="utf-8")
        assert digest_tree(root) != before

    def test_a_nested_file_is_included(self, tmp_path: Path) -> None:
        flat = _tree(tmp_path / "flat", f="x")
        nested = _tree(tmp_path / "nested", sub__f="x")
        assert digest_tree(flat) != digest_tree(nested)

    def test_the_order_files_were_written_in_does_not_matter(self, tmp_path: Path) -> None:
        one = _tree(tmp_path / "one", a="1", b="2")
        two = tmp_path / "two"
        two.mkdir()
        (two / "b").write_text("2", encoding="utf-8")
        (two / "a").write_text("1", encoding="utf-8")
        assert digest_tree(one) == digest_tree(two)

    def test_an_empty_tree_has_a_digest(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        assert len(digest_tree(empty)) == 64

    def test_a_missing_root_digests_as_the_empty_tree(self, tmp_path: Path) -> None:
        """A path that is not there yet is 4.1's error; the plan records what it can see."""
        empty = tmp_path / "empty"
        empty.mkdir()
        assert digest_tree(tmp_path / "absent") == digest_tree(empty)

    @pytest.mark.skipif(os.name == "nt", reason="symlink creation needs a privilege on Windows")
    def test_a_symlink_is_skipped(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "a", f="x")
        before = digest_tree(root)
        (root / "link").symlink_to(root / "f")
        assert digest_tree(root) == before

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    def test_an_unreadable_file_folds_in_as_a_sentinel(self, tmp_path: Path) -> None:
        """A permission change is a digest change, not a crash."""
        root = _tree(tmp_path / "a", f="x")
        before = digest_tree(root)
        (root / "f").chmod(0o000)
        try:
            after = digest_tree(root)
        finally:
            (root / "f").chmod(0o644)
        if os.getuid() == 0:
            pytest.skip("root reads every file regardless of the mode")
        assert after != before
