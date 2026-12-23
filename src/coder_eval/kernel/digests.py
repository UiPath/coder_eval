"""A content digest over a directory tree, defined once.

`resolve` digests a template source and a staged skill at plan time; `env` digests the same
skill again after copying it in, and the reference before and after a grade. One declaration, so
"the tree changed" cannot mean two things.
"""

from __future__ import annotations

import hashlib
from pathlib import Path


def digest_tree(root: Path) -> str:
    """sha256 over every file under ``root``, by relative path and content.

    A symlink is skipped, and an unreadable file folds in as a sentinel, so a permission change
    is a digest change rather than a crash.
    """
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError as e:
            digest.update(f"<unreadable: {e.errno}>".encode())
        digest.update(b"\0")
    return digest.hexdigest()
