"""The PATH a hermetic test hands an environment: nothing of the host's own but the interpreter
(on Windows, its whole directory) and, when the host has one, ``uv``; and the string commands the
host's shell runs: one that both shells run, or the one of a pair."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]

_SHELL_ACTS_ON = frozenset('"$`\\%!')


def hermetic_path(*, uv: bool = True) -> str:
    """A directory that holds only an interpreter and ``uv``, then ``os.defpath``.

    ``PythonEnvStep`` builds with ``uv venv`` when ``uv`` is on the PATH and falls back to
    ``python3 -m venv`` otherwise; the fallback's ensurepip is the slow, flaky half under load, and
    a Debian ``/usr/bin/python3`` without ``python3-venv`` cannot build one. ``uv=False`` (or a host
    with no ``uv``) leaves it out, for the case that proves the fallback. The directory is under the
    repository's ``tmp/``, one per interpreter and choice, and is safe to create from two xdist
    workers at once. On POSIX it holds ``python3 → sys.executable`` and a ``uv`` link. On Windows it
    holds a copy of ``uv.exe`` and comes after the interpreter's directory, the one host directory on
    the PATH: a venv's ``python.exe`` cannot be moved, so that directory also brings the venv's
    console scripts. Windows has no ``python3.exe``, so a Windows test names the interpreter
    ``sys.executable``.
    """
    host_uv = uv_program() if uv else None
    digest = hashlib.sha256(f"{sys.executable}\0{host_uv}".encode()).hexdigest()[:12]
    tools = REPO / "tmp" / "hermetic" / digest
    tools.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        if host_uv is None:
            return os.pathsep.join([str(Path(sys.executable).parent), os.defpath])
        place_copy(Path(host_uv), tools)
        return os.pathsep.join([str(Path(sys.executable).parent), str(tools), os.defpath])
    links = {"python3": sys.executable, **({"uv": host_uv} if host_uv else {})}
    for name, target in links.items():
        with contextlib.suppress(FileExistsError):
            (tools / name).symlink_to(target)
    return os.pathsep.join([str(tools), os.defpath])


def uv_program() -> str | None:
    """The host's ``uv`` program, or ``None``: on Windows the first ``uv.exe`` on the PATH.

    A ``uv.cmd`` that comes first on a Windows PATH is a wrapper (a CI pool's safe-chain shim): it
    finds the real ``uv`` on the PATH it starts with, so a copy of it on a hermetic PATH finds none.
    """
    return shutil.which("uv.exe" if os.name == "nt" else "uv")


def place_copy(source: Path, directory: Path) -> None:
    """Copy ``source`` into ``directory`` under its own name, unless a file of that name is there.

    Safe from two xdist workers at once: each copies to its own name and renames it into place. A
    Windows rename onto a ``uv.exe`` that another worker runs raises ``PermissionError``; that copy
    stands, and this one is removed.
    """
    target = directory / source.name
    if target.exists():
        return
    partial = directory / f"{source.name}.{os.getpid()}"
    shutil.copy2(source, partial)
    try:
        partial.replace(target)
    except PermissionError:
        partial.unlink()


def host_shell(posix: str, nt: str) -> str:
    """The command of a pair that this host's shell runs: ``posix`` for ``sh``, ``nt`` for ``cmd.exe``.

    A container runs ``posix`` in its own ``sh``; docker needs a POSIX host, so it never meets ``nt``.
    """
    return nt if os.name == "nt" else posix


def shell_python(code: str, *, interpreter: str = sys.executable) -> str:
    """A string command that ``sh`` and ``cmd.exe`` both run: ``interpreter`` (this one by default) on ``code``.

    Raises:
        ValueError: ``code`` holds a character either shell acts on inside double quotes.
    """
    refused = sorted(_SHELL_ACTS_ON.intersection(code))
    if refused:
        raise ValueError(f"{code!r} holds {refused}, which a shell acts on inside double quotes")
    return f'"{interpreter}" -c "{code}"'
