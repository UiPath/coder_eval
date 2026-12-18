"""The unit-test paths that ``make quick`` runs for a change.

``python -m tools.changed_tests PATH...`` prints, one per line, the existing test paths that
belong to the changed repository paths: a package layer maps to its ``tests/unit`` and
``tests/contract`` directories, the session adapter to ``tests/unit/adapter``, a package of a
workspace tree to its own ``tests``, ``tools/`` to ``tests/unit/tools``, and a changed test file to itself.
A path with no mapping adds nothing. ``make verify`` stays the gate; this is the inner loop only.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from tools.workspace import EXTENSION_TREES


REPO = Path(__file__).resolve().parents[1]
PACKAGE = PurePosixPath("src/coder_eval")
ADAPTER = PurePosixPath("src/coder_eval_adapter")


def _candidates(changed: PurePosixPath) -> list[PurePosixPath]:
    top, *rest = changed.parts or ("",)
    if changed.is_relative_to(PACKAGE) and len(rest) > len(PACKAGE.parts):
        layer = rest[len(PACKAGE.parts) - 1]
        return [PurePosixPath("tests/unit", layer), PurePosixPath("tests/contract", layer)]
    if changed.is_relative_to(ADAPTER):
        return [PurePosixPath("tests/unit/adapter")]
    if top in EXTENSION_TREES and len(rest) > 1:
        return [PurePosixPath(top, rest[0], "tests")]
    if top == "tools":
        return [PurePosixPath("tests/unit", top)]
    if top == "tests" and changed.suffix == ".py":
        return [changed if changed.name.startswith("test_") else changed.parent]
    return []


def quick_paths(changed: Iterable[str], repo: Path = REPO) -> list[str]:
    """The sorted existing test paths for ``changed``, without a path that a listed directory holds."""
    found = {
        candidate for path in changed for candidate in _candidates(PurePosixPath(path)) if (repo / candidate).exists()
    }
    kept = [path for path in found if not any(path != other and path.is_relative_to(other) for other in found)]
    return sorted(str(path) for path in kept)


def main(argv: list[str]) -> int:
    for path in quick_paths(argv):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
