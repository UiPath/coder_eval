"""The fixtures the tool tests share: a copy of the versioned files, and a spy on ``subprocess.run``."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tools.set_version import REPO, versioned_files


type Calls = list[tuple[list[str], dict[str, Any]]]
"""Each spawn a spy saw: its argument vector and its keyword arguments."""


@pytest.fixture
def versioned_copy(tmp_path: Path) -> Path:
    """``tmp_path`` with a copy of every versioned file."""
    for path, _ in versioned_files(REPO):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / path, target)
    return tmp_path


@pytest.fixture
def spawn_spy(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Calls]:
    """``spawn_spy("tools.x")`` records each ``subprocess.run`` of module ``tools.x`` instead of running it."""

    def spy(module: str) -> Calls:
        calls: Calls = []
        monkeypatch.setattr(f"{module}.subprocess.run", lambda command, **kwargs: calls.append((command, kwargs)))
        return calls

    return spy
