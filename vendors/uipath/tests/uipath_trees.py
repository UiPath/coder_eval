"""The fake ``uip`` and the manifest trees the vendor suites plant under ``tmp_path``, a command recorder,
a directory locked for a block, and the marks of the cases that need a POSIX host."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from coder_eval.spi import CommandResult, Environment
from coder_eval.testing.conformance import write_program


POSIX_SHELL_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="the container arm asks a POSIX sh, and here that sh would be this Windows host's"
)

WHICH_SEARCHES_CWD = pytest.mark.skipif(
    os.name == "nt",
    reason="on Windows shutil.which looks in this process's directory first (ADR 0010#windows-program-found-on)",
)

CHMOD_LOCKS = pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0,
    reason="needs a mode 0o000 that locks a directory: root passes through it, and a Windows ACL ignores it",
)


@contextmanager
def locked(directory: Path) -> Iterator[None]:
    """``directory`` at mode 0o000 for the block, then its own mode again, so ``tmp_path`` can be removed."""
    mode = directory.stat().st_mode
    directory.chmod(0)
    try:
        yield
    finally:
        directory.chmod(mode)


def make_tool_plugin(tools_dir: Path, dir_name: str, *, name: str, version: str | None) -> None:
    """A ``<tools_dir>/<dir_name>/package.json`` naming ``name`` at ``version``."""
    pkg_dir = tools_dir / dir_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"name": name} if version is None else {"name": name, "version": version}
    (pkg_dir / "package.json").write_text(json.dumps(manifest), encoding="utf-8")


def make_fake_uip(bin_dir: Path, lines: Sequence[str]) -> Path:
    """A ``uip`` program under ``bin_dir`` that this host runs by name and that prints ``lines`` in order."""
    return write_program(bin_dir, "uip", "".join(f"print({line!r})\n" for line in lines))


def record_commands(env: Environment, monkeypatch: pytest.MonkeyPatch) -> list[str | Sequence[str]]:
    """Every command ``env`` is sent from now on, in order; each one still runs."""
    commands: list[str | Sequence[str]] = []
    real_exec = env.exec

    async def recorded(cmd: str | Sequence[str], **kwargs: Any) -> CommandResult:
        commands.append(cmd)
        return await real_exec(cmd, **kwargs)

    monkeypatch.setattr(env, "exec", recorded)
    return commands
