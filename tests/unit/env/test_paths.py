"""Containment and glob resolution: the one rule both drivers resolve a criterion path with."""

from __future__ import annotations

from pathlib import PurePosixPath

import pytest

from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.paths import (
    DRIVE_PREFIX,
    MAX_LISTED_MATCHES,
    WorkspaceEscapeError,
    contain,
    format_matches,
    is_glob,
    is_within,
    resolve_files,
)


ROOT = PurePosixPath("/work")
LISTING = [
    "README.md",
    "dist/bundle.js",
    "node_modules/left-pad/index.js",
    "src/a/deep.py",
    "src/app.py",
    "weird[1].txt",
]


def _ignore(*overrides: str) -> frozenset[str]:
    return effective_ignore_patterns(overrides)


@pytest.mark.parametrize(
    ("path", "root", "inside"),
    [
        ("/work", "/work", True),
        ("/work/mocks", "/work", True),
        ("/workshop", "/work", False),
        ("/host/mocks", "/work", False),
        ("/anything", "/", True),
    ],
)
def test_is_within_compares_whole_segments(path: str, root: str, inside: bool) -> None:
    assert is_within(path, root) is inside


@pytest.mark.parametrize(
    ("path", "matched"), [("C:\\x", True), ("C:/x", True), ("c:/x", True), ("C:", False), ("C:x", False), ("/x", False)]
)
def test_the_drive_prefix_is_a_letter_a_colon_and_a_separator(path: str, matched: bool) -> None:
    assert bool(DRIVE_PREFIX.match(path)) is matched


class TestContain:
    @pytest.mark.parametrize(
        "path",
        ["../evil.txt", "../../../../../../etc/passwd", "a/../../b", ".."],
        ids=["one-level", "nested-traversal", "mid-path", "bare"],
    )
    def test_a_traversal_is_refused(self, path: str) -> None:
        with pytest.raises(WorkspaceEscapeError, match="escapes the workspace"):
            contain(ROOT, path)

    def test_an_absolute_path_is_joined_with_its_prefix_discarded(self) -> None:
        """No host file can be reached."""
        assert contain(ROOT, "/etc/passwd") == PurePosixPath("/work/etc/passwd")

    def test_a_safe_relative_path_is_joined(self) -> None:
        assert contain(ROOT, "src/main.py") == PurePosixPath("/work/src/main.py")

    def test_a_backslash_path_is_read_as_a_separator(self) -> None:
        assert contain(ROOT, "src\\main.py") == PurePosixPath("/work/src/main.py")

    @pytest.mark.parametrize("path", ["", "/", ".", "./"], ids=["empty", "slash", "dot", "dot-slash"])
    def test_a_path_that_names_nothing_answers_with_the_root(self, path: str) -> None:
        """A template's default ``mount_point`` is ``"."``; containment has nothing to object to."""
        assert contain(ROOT, path) == ROOT


class TestIsGlob:
    @pytest.mark.parametrize("path", ["*.py", "a?b", "log[0-9]"], ids=["star", "question", "class"])
    def test_a_metacharacter_makes_it_a_pattern(self, path: str) -> None:
        assert is_glob(path)

    def test_a_plain_path_is_not_a_pattern(self) -> None:
        assert not is_glob("src/app.py")


class TestResolveFiles:
    def test_a_literal_resolves_to_itself(self) -> None:
        assert resolve_files(LISTING, "src/app.py", ignore=_ignore()) == ["src/app.py"]

    def test_a_literal_wins_over_the_pattern_it_looks_like(self) -> None:
        """An existing path is never reinterpreted: `weird[1].txt` is a file, not a class."""
        assert resolve_files(LISTING, "weird[1].txt", ignore=_ignore()) == ["weird[1].txt"]

    def test_an_absent_literal_resolves_to_nothing(self) -> None:
        assert resolve_files(LISTING, "nope.py", ignore=_ignore()) == []

    def test_a_pattern_crosses_directories_only_with_a_double_star(self) -> None:
        assert resolve_files(LISTING, "**/*.py", ignore=_ignore()) == ["src/a/deep.py", "src/app.py"]
        assert resolve_files(LISTING, "*.md", ignore=_ignore()) == ["README.md"]

    def test_a_discovered_ignored_segment_is_dropped(self) -> None:
        assert resolve_files(LISTING, "**/*.js", ignore=_ignore()) == []

    def test_a_pinned_ignored_segment_is_an_opt_in_that_survives(self) -> None:
        """``dist/**/*.js`` names `dist`, so the ignore list does not get to veto it."""
        assert resolve_files(LISTING, "dist/**/*.js", ignore=_ignore()) == ["dist/bundle.js"]

    def test_a_negated_ignore_lets_the_tree_through(self) -> None:
        assert resolve_files(LISTING, "**/*.js", ignore=_ignore("!dist", "!node_modules")) == [
            "dist/bundle.js",
            "node_modules/left-pad/index.js",
        ]

    def test_matches_are_sorted(self) -> None:
        shuffled = list(reversed(LISTING))
        assert resolve_files(shuffled, "**/*.py", ignore=_ignore()) == ["src/a/deep.py", "src/app.py"]

    def test_an_escaping_path_resolves_to_nothing_rather_than_raising(self) -> None:
        """An out-of-workspace path is indistinguishable from an absent one, by design."""
        assert resolve_files(LISTING, "../../etc/passwd", ignore=_ignore()) == []

    def test_an_absolute_path_is_joined_onto_the_root(self) -> None:
        assert resolve_files(["etc/passwd"], "/etc/passwd", ignore=_ignore()) == ["etc/passwd"]

    def test_a_directory_is_not_a_match(self) -> None:
        """`walk` lists files and links only, so a directory cannot reach the matcher at all."""
        assert resolve_files(LISTING, "src", ignore=_ignore()) == []


class TestFormatMatches:
    def test_a_short_list_is_rendered_whole(self) -> None:
        assert format_matches(["a.py", "b.py"]) == "a.py, b.py"

    def test_a_long_list_is_capped_and_counts_the_rest(self) -> None:
        """The message reaches a judge prompt, so an unbounded listing is a payload."""
        rendered = format_matches([f"f{i}.py" for i in range(25)])
        assert rendered.endswith(f"+{25 - MAX_LISTED_MATCHES} more")
        assert rendered.count(",") == MAX_LISTED_MATCHES

    def test_an_empty_list_renders_empty(self) -> None:
        assert format_matches([]) == ""
