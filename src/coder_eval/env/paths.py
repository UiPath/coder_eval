"""How a criterion's `path` becomes the workspace files it addresses, for every driver.

The rule is subtle enough to have its own tests, so it exists once and runs over a listing
rather than over a filesystem: `Environment.walk` produces the listing, and local and docker
therefore resolve a pattern identically. Nothing here touches a disk.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import PurePosixPath

from coder_eval.env.ignore import should_ignore_path


DRIVE_PREFIX = re.compile(r"^[A-Za-z]:[\\/]")
"""A leading Windows drive letter: an absolute path in the other spelling. Bare ``C:`` is not matched."""

GLOB_METACHARACTERS = "*?["
"""The fnmatch metacharacters. A criterion `path` that holds one is eligible for expansion. Eligible,
not automatic: :func:`resolve_files` tries the literal first."""

MAX_LISTED_MATCHES = 10
"""How many matches an error message names.

The message is persisted to the record and injected into judge prompts, so an unbounded listing
over a wide pattern is a real payload.
"""


class WorkspaceEscapeError(ValueError):
    """A path that would leave the workspace, where leaving it cannot be an accident."""


def is_glob(path: str) -> bool:
    """Whether ``path`` holds a glob metacharacter."""
    return any(char in path for char in GLOB_METACHARACTERS)


def contain(root: PurePosixPath, path: str) -> PurePosixPath:
    """Join a task-authored ``path`` onto ``root``, refusing anything that would leave it.

    An absolute path has its leading ``/`` dropped and is joined — the prefix is discarded, not
    honoured, because a task addresses the workspace and nothing else. A ``..`` segment is
    refused outright: unlike an absolute path it has no reading under which the author meant a
    workspace file.

    ``""``, ``"."`` and ``"/"`` all answer with ``root`` itself, which is what a template's
    default ``mount_point`` means. A caller that needs a *file* compares the result against
    ``root``: "inside the workspace" and "names something" are two rules, and only the first is
    about containment.

    Raises:
        WorkspaceEscapeError: ``path`` contains a ``..`` segment.
    """
    cleaned = path.replace("\\", "/").lstrip("/")
    parts = [part for part in cleaned.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise WorkspaceEscapeError(
            f"path {path!r} escapes the workspace. Task-authored paths are workspace-relative; "
            + "a '..' segment has no reading that stays inside it."
        )
    return root.joinpath(*parts)


def is_within(path: str, root: str) -> bool:
    """Whether ``path`` is ``root`` or under it. Resolve the links in both before the call."""
    return path == root or path.startswith(f"{root.rstrip('/')}/")


def _relative(path: str) -> str:
    """``path`` as a workspace-relative POSIX path, with the containment rule applied."""
    contained = contain(PurePosixPath("/root"), path)
    return contained.relative_to("/root").as_posix()


def resolve_files(listing: Sequence[str], path: str, *, ignore: frozenset[str]) -> list[str]:
    """The workspace-relative files a criterion ``path`` addresses, sorted.

    A path that names an existing entry resolves to itself, **even when it holds a glob
    metacharacter**: a literal is never reinterpreted as a pattern. Only when the literal is
    absent is it expanded against the listing, and only the segments the glob *discovered* are
    filtered through the ignore set — so ``dist/**/*.js`` is an opt-in that survives while an
    incidental ``dist`` under a wide pattern does not.

    ``listing`` is what `Environment.walk` returned: files and symlinks, never directories, so
    the old "drop the directory matches" pass is unrepresentable here.
    """
    try:
        wanted = _relative(path)
    except WorkspaceEscapeError:
        return []
    if wanted in listing:
        return [wanted]
    if not is_glob(path):
        return []

    pinned = {segment for segment in wanted.split("/") if segment and not is_glob(segment)}
    matches = [entry for entry in listing if PurePosixPath(entry).full_match(wanted)]
    return sorted(entry for entry in matches if not _discovered_is_ignored(entry, pinned, ignore))


def format_matches(matches: Sequence[str]) -> str:
    """Render matches for an error message, capped so a wide pattern cannot become a payload."""
    listed = ", ".join(matches[:MAX_LISTED_MATCHES])
    remaining = len(matches) - MAX_LISTED_MATCHES
    return f"{listed}, +{remaining} more" if remaining > 0 else listed


def _discovered_is_ignored(entry: str, pinned: set[str], ignore: frozenset[str]) -> bool:
    """Whether the parts the glob discovered — not the ones the author pinned — are ignored."""
    discovered = [part for part in PurePosixPath(entry).parts if part not in pinned]
    return bool(discovered) and should_ignore_path(PurePosixPath(*discovered), ignore)
