"""How a plugin directory is read: where its skills are, and what each one is called.

Moved from ``tests/unit/resolve/test_plugins.py::TestLayouts`` with the readers themselves. The
three cases that stayed behind are `resolve`'s and not the reader's: two roots merging, a
relative path resolving against the process working directory, and `$VAR` expansion.

`env` asks these same functions at build time and cannot import `resolve`, so a second reading
of a plugin directory would let the staged tree and the recorded offer disagree
(arch#records).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.schema.inputs.plugin_layout import (
    declared_skill_paths,
    is_path_segment,
    plugin_name,
    plugin_skill_dirs,
    read_manifest,
    skill_dirs,
    skill_name,
    skill_roots,
)


def _skill(parent: Path, name: str, *, frontmatter_name: str | None = None) -> Path:
    skill_dir = parent / name
    skill_dir.mkdir(parents=True)
    declared = frontmatter_name if frontmatter_name is not None else name
    (skill_dir / "SKILL.md").write_text(f"---\nname: {declared}\ndescription: d\n---\nbody\n", encoding="utf-8")
    return skill_dir


def _manifest(root: Path, payload: object) -> None:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(payload), encoding="utf-8")


def _scan(root: Path) -> dict[str, Path]:
    """Skill name -> directory, the way `scan_plugin_skills` composes the two readers."""
    return {skill_name(skill_dir): skill_dir for skill_dir in skill_dirs(root)}


class TestLayouts:
    def test_a_plugin_root_with_the_default_skills_dir(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        assert set(_scan(tmp_path / "plugin")) == {"alpha"}

    @pytest.mark.parametrize("declared", [["./custom"], "./custom"], ids=["a-list", "a-string"])
    def test_manifest_paths_add_to_the_default_skills_dir(self, tmp_path: Path, declared: object) -> None:
        root = tmp_path / "plugin"
        _skill(root / "custom", "beta")
        _skill(root / "skills", "alpha")
        _manifest(root, {"name": "p", "skills": declared})
        assert set(_scan(root)) == {"alpha", "beta"}

    def test_a_declared_path_may_name_one_skill(self, tmp_path: Path) -> None:
        root = tmp_path / "plugin"
        _skill(root / "skills", "alpha")
        _skill(root / "custom", "beta")
        _skill(root / "custom", "not-declared")
        _manifest(root, {"name": "p", "skills": ["./custom/beta"]})
        assert set(_scan(root)) == {"alpha", "beta"}

    def test_a_root_holding_skill_md_is_a_single_skill_plugin(self, tmp_path: Path) -> None:
        root = tmp_path / "solo"
        root.mkdir()
        (root / "SKILL.md").write_text("---\nname: solo-skill\ndescription: d\n---\n", encoding="utf-8")
        _skill(root, "nested-helper")
        assert set(_scan(root)) == {"solo-skill"}

    def test_the_frontmatter_name_names_the_skill(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "dir-name", frontmatter_name="invoked-name")
        assert set(_scan(tmp_path / "plugin")) == {"invoked-name"}

    def test_the_directory_name_is_the_fallback(self, tmp_path: Path) -> None:
        skill_dir = tmp_path / "plugin" / "skills" / "dir-name"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("no frontmatter here\n", encoding="utf-8")
        assert set(_scan(tmp_path / "plugin")) == {"dir-name"}

    def test_a_bare_skills_directory(self, tmp_path: Path) -> None:
        _skill(tmp_path / "bare", "alpha")
        assert set(_scan(tmp_path / "bare")) == {"alpha"}

    def test_a_declared_dir_wins_over_skills_directly_under_the_root(self, tmp_path: Path) -> None:
        root = tmp_path / "plugin"
        _skill(root / "skills", "alpha")
        _skill(root, "stray")
        assert set(_scan(root)) == {"alpha"}


class TestWhatMakesARootAPlugin:
    """`scan_plugin_roots` calls a root *wrapped* when it offers skills but not as a plugin."""

    def test_a_bare_skills_directory_reads_as_no_plugin(self, tmp_path: Path) -> None:
        _skill(tmp_path / "bare", "alpha")
        assert plugin_skill_dirs(tmp_path / "bare") == []
        assert skill_dirs(tmp_path / "bare") != []

    def test_a_manifest_plugin_reads_as_a_plugin(self, tmp_path: Path) -> None:
        _skill(tmp_path / "plugin" / "skills", "alpha")
        assert plugin_skill_dirs(tmp_path / "plugin") != []


class TestTheManifest:
    def test_an_absent_manifest_is_not_a_failure(self, tmp_path: Path) -> None:
        """The documented "this is a bare skills directory" case."""
        tmp_path.joinpath("bare").mkdir()
        assert read_manifest(tmp_path / "bare") == {}

    @pytest.mark.parametrize("payload", ["not json at all", '["a", "list"]', '"a string"'], ids=["bad", "list", "str"])
    def test_a_manifest_that_is_not_an_object_reads_as_absent(self, tmp_path: Path, payload: str) -> None:
        root = tmp_path / "plugin"
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin" / "plugin.json").write_text(payload, encoding="utf-8")
        assert read_manifest(root) == {}

    def test_the_manifest_name_names_the_plugin(self, tmp_path: Path) -> None:
        root = tmp_path / "directory-name"
        root.mkdir()
        _manifest(root, {"name": "manifest-name"})
        assert plugin_name(root) == "manifest-name"

    @pytest.mark.parametrize("payload", [{}, {"name": ""}, {"name": 7}], ids=["absent", "empty", "not-a-string"])
    def test_the_directory_name_is_the_fallback(self, tmp_path: Path, payload: object) -> None:
        root = tmp_path / "directory-name"
        root.mkdir()
        _manifest(root, payload)
        assert plugin_name(root) == "directory-name"

    @pytest.mark.parametrize("skills", [7, {"a": 1}, None], ids=["a-number", "an-object", "null"])
    def test_a_skills_key_of_the_wrong_shape_declares_nothing(self, tmp_path: Path, skills: object) -> None:
        root = tmp_path / "plugin"
        root.mkdir()
        _manifest(root, {"name": "p", "skills": skills})
        assert declared_skill_paths(root) == []

    def test_a_non_string_entry_in_the_list_is_dropped(self, tmp_path: Path) -> None:
        root = tmp_path / "plugin"
        _skill(root / "custom", "beta")
        _manifest(root, {"name": "p", "skills": ["./custom", 7, None]})
        assert declared_skill_paths(root) == [(root / "custom").resolve()]

    def test_a_declared_path_leaving_the_root_is_refused(self, tmp_path: Path) -> None:
        """A plain `ValueError` here: the caller that owns the YAML field names the field.

        `resolve` re-raises it as `PluginStagingError`, which
        `tests/unit/resolve/test_plugins.py` still pins.
        """
        root = tmp_path / "plugin"
        root.mkdir()
        _manifest(root, {"name": "p", "skills": ["../shared"]})
        with pytest.raises(ValueError, match=r"manifest skills path '\.\./shared' leaves the plugin root"):
            declared_skill_paths(root)


class TestTheSkillRoots:
    """The folders pi, opencode and antigravity load a source's skills from on tempdir."""

    def test_a_plugin_root_gives_its_skills_folder(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "plugin"
        _skill(root / "skills", "alpha")
        _skill(root / "skills", "beta")
        assert skill_roots(root) == [root / "skills"]

    def test_a_bare_folder_gives_itself(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "bare"
        _skill(root, "alpha")
        assert skill_roots(root) == [root]

    def test_a_single_skill_root_gives_itself(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "solo"
        root.mkdir()
        (root / "SKILL.md").write_text("---\nname: solo\ndescription: d\n---\n", encoding="utf-8")
        assert skill_roots(root) == [root]

    def test_two_declared_folders_come_in_manifest_order(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "plugin"
        _skill(root / "second", "beta")
        _skill(root / "first", "alpha")
        _manifest(root, {"name": "p", "skills": ["./second", "./first"]})
        assert skill_roots(root) == [root / "second", root / "first"]

    def test_a_declared_path_that_is_a_skill_gives_its_parent(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "plugin"
        _skill(root / "extra", "one")
        _manifest(root, {"name": "p", "skills": ["./extra/one"]})
        assert skill_roots(root) == [root / "extra"]

    def test_duplicates_are_removed(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "plugin"
        _skill(root / "skills", "alpha")
        _manifest(root, {"name": "p", "skills": ["./skills"]})
        assert skill_roots(root) == [root / "skills"]

    def test_a_missing_root_gives_nothing(self, tmp_path: Path) -> None:
        assert skill_roots(tmp_path / "gone") == []


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "a\x00b", "../escaped"])
def test_a_name_that_is_not_one_directory_entry_is_no_path_segment(name: str) -> None:
    assert not is_path_segment(name)


def test_an_ordinary_name_is_a_path_segment() -> None:
    assert is_path_segment("probe-skill")
