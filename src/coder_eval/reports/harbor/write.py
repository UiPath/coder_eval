"""The one writer of a Harbor export: an `ExportTree`, put on disk under its output directory.

Every target is checked to resolve inside the output directory, so no rendered name can write
outside it. What an earlier export generated is replaced whole, and a symlink in a copied source
is not copied.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from coder_eval.env.ignore import should_ignore_path
from coder_eval.reports.harbor.packager import EXPORT_MARKER, GENERATED, ExportTree, TreeCopy


class UnsafeExportPathError(Exception):
    """A rendered path resolves outside the output directory."""


def write_tree(tree: ExportTree, out_dir: Path) -> None:
    """Write every file and copy of ``tree`` under ``out_dir``. What an earlier export generated is
    replaced whole; the wheels directory is kept.

    Raises:
        UnsafeExportPathError: ``out_dir`` holds files but is not an earlier export, a path in the
            tree resolves outside it, or it overlaps a copied source.
        OSError: a file or a copy could not be written.
    """
    if out_dir.is_dir() and any(out_dir.iterdir()) and not (out_dir / EXPORT_MARKER).is_file():
        raise UnsafeExportPathError(f"{out_dir} is not empty and holds no {EXPORT_MARKER}: it is not an earlier export")
    targets = {rel: _inside(out_dir, rel) for rel in (*tree.files, *tree.copies, *GENERATED)}
    root = out_dir.resolve()
    for copy in tree.copies.values():
        source = copy.source.resolve()
        if source.is_relative_to(root) or root.is_relative_to(source):
            raise UnsafeExportPathError(f"{out_dir} overlaps {copy.source}, which the export copies")
    for rel in GENERATED:
        _remove(targets[rel])
    for rel, text in tree.files.items():
        target = targets[rel]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        if rel in tree.executable:
            target.chmod(0o755)
    for rel, copy in tree.copies.items():
        target = targets[rel]
        _remove(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(copy.source, target, ignore=_ignoring(copy))


def _remove(target: Path) -> None:
    """Remove a file, a link or a tree; a link is removed, never followed."""
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    elif target.exists() or target.is_symlink():
        target.unlink()


def _inside(out_dir: Path, rel: PurePosixPath) -> Path:
    target = out_dir / rel
    if not target.resolve().is_relative_to(out_dir.resolve()):
        raise UnsafeExportPathError(f"{rel} resolves outside {out_dir}")
    return target


def _ignoring(copy: TreeCopy) -> Callable[[str, list[str]], set[str]]:
    """Skip every symlink and every name the copy's patterns match, relative to its source."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        here = Path(directory)
        base = PurePosixPath(here.relative_to(copy.source).as_posix())
        return {name for name in names if (here / name).is_symlink() or should_ignore_path(base / name, copy.ignore)}

    return ignore
