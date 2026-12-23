"""``authored_path``: one ``$VAR`` path a task or an experiment authored, expanded and made absolute.

The template sources, the Dockerfile and the plugin roots resolve through it, so the three share
one message per failure. A message never names a value a variable expanded to: an expanded value
may be a credential, and the message is printed, logged and persisted. When nothing expanded, the
authored spelling is all there is, so it is shown as written.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from coder_eval.schema.inputs.credentials import WITHHELD, withheld_hint
from coder_eval.schema.inputs.env_expand import env_names, expand_env_vars, undefined_env_names


type PathKind = Literal["file", "directory"]


class AuthoredPathError(ValueError):
    """An authored path that names an undefined variable, or is not the kind of path it must be."""


def authored_path(
    raw: str,
    *,
    base: Path | None,
    environ: Mapping[str, str],
    field: str,
    must_be: PathKind | None,
) -> Path:
    """``raw`` with its ``$VAR`` expanded from ``environ`` and made absolute.

    A relative result resolves against ``base`` (an absolute one is kept as it is), or against the
    working directory, resolved, when ``base`` is ``None``. A ``${row.X}`` is a dataset reference,
    not a variable, and is left alone. ``field`` is the subject a message starts with.

    Raises:
        AuthoredPathError: with ``must_be`` unset, a variable is undefined; with ``must_be`` set, the
            expanded path still holds a ``$`` or is not that kind of path.
    """
    expanded = expand_env_vars(raw, environ).value
    path = Path(expanded)
    if base is None:
        path = path.resolve()
    elif not path.is_absolute():
        path = (base / path).resolve()
    if must_be is None:
        undefined = undefined_env_names(raw, environ)
        if undefined:
            names = ", ".join(f"${name}" for name in undefined)
            raise AuthoredPathError(
                f"{field} {raw!r} references undefined environment variable(s): {names}. "
                + "Set them before loading the task (e.g. in .env)."
                + withheld_hint(undefined)
            )
        return path
    if "$" not in expanded and _is_kind(path, must_be):
        return path
    if expanded == raw:
        shown = raw if "$" in raw else str(path)
        hint = "env var likely unset" if "$" in raw else "path does not exist"
        raise AuthoredPathError(
            f"{field} {raw!r} resolved to {shown!r}, which is not a {must_be} ({hint})" + withheld_hint(env_names(raw))
        )
    names = ", ".join(f"${name}" for name in env_names(raw))
    raise AuthoredPathError(f"{field} {raw!r} is not a {must_be} after expanding {names} {WITHHELD}")


def _is_kind(path: Path, kind: PathKind) -> bool:
    """Whether ``path`` is a ``kind``; a path the host cannot inspect is not, and its error, which
    names the expanded path, is not raised."""
    try:
        return path.is_file() if kind == "file" else path.is_dir()
    except OSError:
        return False
