"""The release build: one ``uv build --package`` per released manifest, and the root sdist's excludes."""

from __future__ import annotations

import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.unit.tools.conftest import Calls
from tools.build_release import build_command, build_commands, distribution_name, main, released_names
from tools.set_version import REPO, ROOT_MANIFEST, manifests
from tools.workspace import EXTENSION_TREES


def _root() -> dict[str, Any]:
    return tomllib.loads((REPO / ROOT_MANIFEST).read_text(encoding="utf-8"))


def test_the_released_names_are_the_versioned_manifests() -> None:
    names = released_names(REPO)
    assert len(names) == len(manifests(REPO))
    assert names[0] == _root()["project"]["name"]
    assert len(set(names)) == len(names)


def test_each_name_gets_one_build_into_the_out_dir(tmp_path: Path) -> None:
    out = tmp_path / "d i"
    commands = build_commands(out)
    assert [command[1:] for command in commands] == [
        ["build", "--package", name, "-o", str(out)] for name in released_names(REPO)
    ]


def test_one_build_command_builds_the_named_package_into_the_out_dir(tmp_path: Path) -> None:
    assert build_command("n", tmp_path)[1:] == ["build", "--package", "n", "-o", str(tmp_path)]


def test_the_distribution_name_is_the_project_name() -> None:
    assert distribution_name(REPO, Path("pyproject.toml")) == "coder-eval"


def test_main_runs_each_build_and_returns_zero(tmp_path: Path, spawn_spy: Callable[[str], Calls]) -> None:
    spawned = spawn_spy("tools.build_release")
    assert main([str(tmp_path)]) == 0
    assert [command for command, _ in spawned] == build_commands(tmp_path)
    assert all(kwargs["check"] is True and kwargs["stdin"] is subprocess.DEVNULL for _, kwargs in spawned)


def test_a_failed_build_stops_the_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fail(command: list[str], **_: object) -> None:
        calls.append(command)
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr("tools.build_release.subprocess.run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        main([str(tmp_path)])
    assert calls == build_commands(tmp_path)[:1]


@pytest.mark.parametrize("argv", [[], ["a", "b"]])
def test_main_without_one_argument_is_a_usage_error(argv: list[str], spawn_spy: Callable[[str], Calls]) -> None:
    spawned = spawn_spy("tools.build_release")
    assert main(argv) == 2
    assert spawned == []


def test_the_root_sdist_leaves_out_every_unreleased_tree() -> None:
    exclude = _root()["tool"]["hatch"]["build"]["targets"]["sdist"]["exclude"]
    released_trees = {manifest.parts[0] for manifest in manifests(REPO) if len(manifest.parts) > 1}
    shipped = [tree for tree in EXTENSION_TREES if tree not in released_trees and f"/{tree}" not in exclude]
    assert shipped == []
