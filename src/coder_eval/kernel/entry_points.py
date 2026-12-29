"""The one loop over an entry-point group, shared by every registry (arch#extension-spi).

Three registries discover packages this way — harnesses, criteria and workspace builder steps —
and each would otherwise repeat the same refusals. A name claimed twice and an entry that
will not import are errors here, never a silently missing kind. `check_spi_version` and
`check_constructible` are the checks the registries apply to the classes they loaded.
"""

from __future__ import annotations

import importlib.metadata
import inspect
import logging
from collections.abc import Callable, Iterable


logger = logging.getLogger(__name__)

SPI_VERSION = 1
"""The SPI major version. A package that declares another one is refused at load; `coder_eval.spi`
re-exports it, and the registry checks read it here so the SPI module can import them."""

type EntryPoints = Callable[..., Iterable[importlib.metadata.EntryPoint]]
"""The discovery function, so a test can install a fake entry point."""

LEGACY_PLUGIN_GROUP = "coder_eval.plugins"
"""The 0.12 plugin group. Nothing loads from it; `warn_legacy_plugin_group` names what is installed in it."""

_LEGACY_WARNING = (
    "%s entry point(s) %s are not read: coder_eval 0.20 reads coder_eval.harnesses, coder_eval.criteria and "
    + 'coder_eval.workspace (docs/EXTENDING.md, "Moving a 0.12 plugin").'
)


class EntryPointError(TypeError):
    """An entry point the registry cannot trust: it does not import, or its name is claimed twice."""


def load_group(
    group: str,
    *,
    entry_points: EntryPoints = importlib.metadata.entry_points,
    error: type[EntryPointError] = EntryPointError,
    on_broken: Callable[[str, EntryPointError], None] | None = None,
) -> dict[str, object]:
    """Every object the ``group`` entry points name, keyed by entry-point name.

    ``error`` is the class the caller's own refusals carry, so one loop serves three registries
    without a caller having to translate an exception it did not raise. With ``on_broken``, an entry
    point that will not load is left out and given to it, and the caller must report it.

    Raises:
        EntryPointError: two entry points claim one name, or one will not load and there is no
            ``on_broken``. The message names the group, the name and both entry-point values, because the
            fix is to uninstall one of the two packages and only their values say which.
    """
    loaded: dict[str, object] = {}
    sources: dict[str, str] = {}
    for entry_point in entry_points(group=group):
        name = entry_point.name
        if name in sources:
            raise error(
                f"{group}: {name!r} is claimed by two entry points ({sources[name]} and "
                + f"{entry_point.value}); two packages must not register the same name."
            )
        sources[name] = entry_point.value
        try:
            loaded[name] = _load_one(group, name, entry_point, error)
        except EntryPointError as broken:
            if on_broken is None:
                raise
            on_broken(name, broken)
    return loaded


def check_spi_version(
    declared: object, *, subject: str, package: str, error: type[EntryPointError], hint: str = ""
) -> None:
    """Refuse a package that names no SPI, or another one than `SPI_VERSION`.

    ``declared`` is the package's ``spi_version``, ``None`` when it declares none: silence cannot
    be told apart from the wrong SPI, so it is refused as a mismatch is. A ``bool`` is refused as
    a mismatch, because ``True == 1``. ``subject`` opens each message (it names the registration),
    ``package`` names the kind of package, and ``hint`` follows the mismatch message.

    Raises:
        EntryPointError: as ``error``, when ``declared`` is ``None``, a ``bool``, or not `SPI_VERSION`.
    """
    if declared is None:
        raise error(
            f"{subject} declares no `spi_version`; a {package} package names the coder_eval SPI it was "
            + f"written against, such as `spi_version = {SPI_VERSION}`."
        )
    if isinstance(declared, bool) or declared != SPI_VERSION:
        raise error(
            f"{subject} was written against coder_eval SPI {declared!r}, but this coder_eval provides "
            + f"SPI {SPI_VERSION}.{hint}"
        )


def check_constructible(cls: type, *, subject: str, error: type[EntryPointError], hint: str) -> None:
    """Refuse a class that cannot be called with no arguments, as its registry constructs it.

    Only the signature is bound; the class is never instantiated, so no side effect runs.
    ``subject`` opens the message and ``hint`` ends it.

    Raises:
        EntryPointError: as ``error``, chained from the binding's `TypeError`.
    """
    try:
        inspect.signature(cls).bind()
    except TypeError as cause:
        raise error(
            f"{subject} cannot be constructed with no arguments ({cause}), but the runner constructs "
            + f"every one that way.{hint}"
        ) from cause


def package_names(
    groups: Iterable[str], *, entry_points: EntryPoints = importlib.metadata.entry_points
) -> frozenset[str]:
    """The top-level package of every entry point in ``groups``, read from the metadata without importing it."""
    return frozenset(point.module.partition(".")[0] for group in groups for point in entry_points(group=group))


def warn_legacy_plugin_group(*, entry_points: EntryPoints = importlib.metadata.entry_points) -> None:
    """Log one WARNING that names each entry point in `LEGACY_PLUGIN_GROUP`; log nothing when there is none.

    Reads the metadata only and never loads an entry point: a 0.12 plugin imports modules that this
    coder_eval does not have.
    """
    found = [f"{point.name} = {point.value}" for point in entry_points(group=LEGACY_PLUGIN_GROUP)]
    if found:
        logger.warning(_LEGACY_WARNING, LEGACY_PLUGIN_GROUP, ", ".join(found))


def _load_one(
    group: str, name: str, entry_point: importlib.metadata.EntryPoint, error: type[EntryPointError]
) -> object:
    try:
        return entry_point.load()
    except Exception as cause:
        raise error(
            f"{group}: the {name!r} entry point {entry_point.value} could not be loaded; "
            + "a broken package is an error, never a silently missing registration."
        ) from cause
