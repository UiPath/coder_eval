"""The workspace-step registry: what a vendor package adds to every build (arch#extension-spi, arch#uipath).

A package registers a `BuilderStep` class under the ``coder_eval.workspace`` entry-point group;
`build_steps` appends one instance of each after the plugins are staged and before the
task's ``pre_run``, in entry-point name order. A class without `apply`, one whose
``spi_version`` is missing or is not `SPI_VERSION`, and one that cannot be constructed with no
arguments are refused at load.

A detached grade also runs each step, over an adopted workspace where ``build.home`` is
``None``. There a step must not make files. It may run a program on the build's PATH, so the
recorded-commands gate lists it when a stored plan puts mock directories on that PATH.
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Sequence

from coder_eval.env.build import BuilderStep
from coder_eval.kernel.entry_points import (
    EntryPointError,
    EntryPoints,
    check_constructible,
    check_spi_version,
    load_group,
)


WORKSPACE_GROUP = "coder_eval.workspace"
"""The entry-point group a workspace step registers in."""

_STEPS: list[type[BuilderStep]] = []
_loaded = False


class WorkspaceRegistryError(EntryPointError):
    """A workspace-step package the registry cannot trust: it does not load, it is not a step, it
    names another SPI, or it cannot be constructed."""


def load_builder_steps(*, entry_points: EntryPoints = importlib.metadata.entry_points) -> Sequence[type[BuilderStep]]:
    """Discover and validate every registered step, in entry-point name order.

    Raises:
        WorkspaceRegistryError: an entry point will not load, two claim one name, or one names
            something that is not a class with an ``apply`` method, a class whose ``spi_version``
            is missing or is not `SPI_VERSION`, or a class that cannot be constructed with no
            arguments.
    """
    global _loaded
    loaded = load_group(WORKSPACE_GROUP, entry_points=entry_points, error=WorkspaceRegistryError)
    steps: list[type[BuilderStep]] = []
    for name in sorted(loaded):
        candidate = loaded[name]
        if not isinstance(candidate, type) or not callable(getattr(candidate, "apply", None)):
            raise WorkspaceRegistryError(
                f"{WORKSPACE_GROUP}: {name!r} names {candidate!r}, which is not a BuilderStep class with `apply`."
            )
        subject = f"workspace step {name!r}: {candidate.__qualname__}"
        check_spi_version(
            getattr(candidate, "spi_version", None), subject=subject, package="workspace", error=WorkspaceRegistryError
        )
        check_constructible(
            candidate,
            subject=subject,
            error=WorkspaceRegistryError,
            hint=" Define `__init__(self)`.",
        )
        steps.append(candidate)
    _STEPS[:] = steps
    _loaded = True
    return tuple(steps)


def builder_steps() -> Sequence[type[BuilderStep]]:
    """Every registered step class, loading the entry points on the first call."""
    if not _loaded:
        load_builder_steps()
    return tuple(_STEPS)


def _reset_for_tests() -> None:  # pyright: ignore[reportUnusedFunction] - the test suite is its caller
    """Forget every step so the next `builder_steps()` loads again. Tests only."""
    global _loaded
    _STEPS.clear()
    _loaded = False
