"""Every module of every shipped package imports on this host (ADR 0027#shipped-modules-import-everywhere).

On a POSIX host this passes whatever the code reads at import; the Windows job is where a
POSIX-only name read at import fails it. A read at call time is checked only where the Windows job's
suite or the one Claude turn of ``windows-smoke`` reaches it.
"""

from __future__ import annotations

import importlib

import pytest

from tests.lint.runner import PACKAGES


def _module_names() -> list[str]:
    """Each module's dotted name, from the files alone: collection imports nothing."""
    names: list[str] = []
    for root in PACKAGES:
        for path in sorted(root.rglob("*.py")):
            parts = path.relative_to(root.parent).with_suffix("").parts
            names.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return names


@pytest.mark.parametrize("module", _module_names())
def test_the_module_imports(module: str) -> None:
    importlib.import_module(module)
