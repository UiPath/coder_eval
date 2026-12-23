"""The adapter launcher: ``python -I run.py <adapter file> --kit <site-packages>``.

`main` makes the process non-dumpable before it does anything else (Linux only;
ADR 0021#launcher-undumpable-first). Then it moves the protocol to a private descriptor, points fd 1
at stderr and fd 0 at the null device, so a library that prints or reads cannot touch the protocol. It appends the
directory that holds this package, and the kit, to `sys.path` (`search_path`): `-I` adds no
script directory. Then it loads the adapter file by path and serves its ``ADAPTER`` class until
shutdown.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from coder_eval_adapter.base import Adapter


PR_SET_DUMPABLE = 4
MODULE_NAME = "coder_eval_adapter_main"
"""The name the adapter file is loaded under; a plugin's adapter module is never imported by its own name."""
USAGE = "usage: python -I run.py <adapter file> --kit <site-packages>"

type Prctl = Callable[[int, int, int, int, int], int]


def refuse_unless_undumpable(prctl: Prctl) -> None:
    """Return when ``prctl(PR_SET_DUMPABLE, 0)`` succeeds.

    Raises:
        SystemExit: code 1, after one stderr line, when the call fails.
    """
    if prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        os.write(2, b"coder-eval-adapter: prctl(PR_SET_DUMPABLE, 0) failed; refusing to run\n")
        raise SystemExit(1)


def parse(argv: Sequence[str]) -> tuple[Path, str]:
    """The adapter file and the kit directory, from ``argv`` without the program name.

    Raises:
        SystemExit: the usage line, when ``argv`` is not ``<file> --kit <dir>``.
    """
    if len(argv) != 3 or argv[1] != "--kit":
        raise SystemExit(USAGE)
    return Path(argv[0]), argv[2]


def search_path(path: Sequence[str], kit: str) -> list[str]:
    """``path``, then the directory that holds this package, then ``kit``: no kit module shadows the stdlib."""
    return [*path, str(Path(__file__).resolve().parents[1]), kit]


def load_adapter(path: Path) -> type[Adapter]:
    """The ``ADAPTER`` class of the adapter file at ``path``.

    Raises:
        ImportError: the file cannot be loaded.
        TypeError: it has no ``ADAPTER`` that is an `Adapter` subclass.
    """
    from coder_eval_adapter.base import Adapter

    spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the adapter file {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    adapter = getattr(module, "ADAPTER", None)
    if not (isinstance(adapter, type) and issubclass(adapter, Adapter)):
        raise TypeError(f"{path} has no ADAPTER that is an Adapter subclass")
    return adapter


def main() -> None:  # pragma: no cover - it moves this process's descriptors; test_base.py runs it in a child
    if sys.platform == "linux":
        import ctypes

        refuse_unless_undumpable(ctypes.CDLL(None, use_errno=True).prctl)
    protocol, requests = os.dup(1), os.dup(0)
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    sys.stdout = os.fdopen(1, "w", buffering=1, encoding="utf-8", closefd=False)
    module, kit = parse(sys.argv[1:])
    sys.path[:] = search_path(sys.path, kit)
    from coder_eval_adapter import base

    pump = base.LinePump()
    adapter = load_adapter(module)(pump.writer(protocol), pump.writer(2))
    try:
        code = base.run(adapter, requests)
    finally:
        pump.flush()
    os._exit(code)


if __name__ == "__main__":  # pragma: no cover
    main()
