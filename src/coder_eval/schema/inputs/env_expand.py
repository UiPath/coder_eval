"""``$VAR`` expansion, and the value it produces.

A leaf of `schema/inputs/`: the environment layer expands an ``extra_mounts`` entry and the
resolve layer expands every path a YAML names, and neither may own the rule. The credential
*policy* stays in `resolve/load.py`, because it reads `Settings` and `env` never applies it —
the CLI has already filtered the mapping by the time an `EnvSpec` is built.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass


_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
"""``$VAR`` and ``${VAR}``. The name may not hold a dot, so ``${row.field}`` never matches."""


@dataclass(frozen=True, slots=True)
class Expanded:
    """One expansion of one authored string: what it became, and how it was written.

    Every way of turning this into text redacts. ``value`` is the deliberate opt-in, so a leak is a
    line somebody wrote rather than a line somebody forgot, and ``Path(expanded)`` is a pyright
    error. Equality against a bare ``str`` is not defined either: a comparison that quietly
    succeeded against the redaction would be the same defect one layer down.
    """

    value: str
    raw: str

    def __str__(self) -> str:
        return f"<redacted {self.raw}>"

    def __repr__(self) -> str:
        return f"<redacted {self.raw}>"

    def __format__(self, format_spec: str) -> str:
        """The spec is ignored on purpose: ``f"{expanded:>40}"`` must redact, not pad the value."""
        return str(self)


def expand_env_vars(text: str, environ: Mapping[str, str]) -> Expanded:
    """Expand ``$VAR`` and ``${VAR}`` from ``environ``, leaving an undefined reference as written.

    Leaving it untouched matches ``os.path.expandvars``, so a caller can detect it afterwards.

    Returns:
        The expansion, which redacts itself unless ``.value`` is read.
    """
    return Expanded(_ENV_VAR_PATTERN.sub(lambda m: environ.get(m.group(1) or m.group(2), m.group(0)), text), text)


def env_names(text: str) -> list[str]:
    """Every ``$VAR`` / ``${VAR}`` name ``text`` references, in order, without duplicates."""
    seen: dict[str, None] = {}
    for match in _ENV_VAR_PATTERN.finditer(text):
        seen.setdefault(match.group(1) or match.group(2), None)
    return list(seen)


def undefined_env_names(text: str, environ: Mapping[str, str]) -> list[str]:
    """The names of :func:`env_names` that ``environ`` does not define."""
    return [name for name in env_names(text) if name not in environ]
