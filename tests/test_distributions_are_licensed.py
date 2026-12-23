"""Every workspace member declares the Apache-2.0 license and ships the root license files.

The members come from the root ``[tool.uv.workspace] members`` globs, so a new package is
checked with no edit here. Each member's sdist force-includes ``../../LICENSE`` and
``../../NOTICE``: one license text for every distribution, and no copies. Hatchling puts the
root files in the core wheel by itself, so the core ``pyproject.toml`` needs no such key.
"""

import tomllib
from pathlib import Path
from typing import Any

import pytest


REPO = Path(__file__).resolve().parents[1]
LICENSE = "Apache-2.0"
FORCE_INCLUDE = {"../../LICENSE": "LICENSE", "../../NOTICE": "NOTICE"}


def _load(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _member_pyprojects() -> list[Path]:
    globs = _load(REPO / "pyproject.toml")["tool"]["uv"]["workspace"]["members"]
    return sorted(p / "pyproject.toml" for g in globs for p in REPO.glob(g) if (p / "pyproject.toml").is_file())


def license_problems(pyproject: dict[str, Any]) -> list[str]:
    problems = []
    if pyproject.get("project", {}).get("license") != LICENSE:
        problems.append(f"project.license is not {LICENSE!r}")
    sdist = pyproject.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {}).get("sdist", {})
    included = sdist.get("force-include", {})
    for source, target in FORCE_INCLUDE.items():
        if included.get(source) != target:
            problems.append(f"sdist force-include does not map {source!r} to {target!r}")
    return problems


def test_the_workspace_has_members():
    assert _member_pyprojects()


@pytest.mark.parametrize("pyproject", _member_pyprojects(), ids=lambda p: p.parent.relative_to(REPO).as_posix())
def test_a_member_is_licensed(pyproject: Path):
    assert license_problems(_load(pyproject)) == []


def test_a_member_with_no_license_is_refused():
    member = {"project": {"name": "x"}, "tool": {"hatch": {"build": {"targets": {"sdist": {"force-include": {}}}}}}}
    assert license_problems(member) == [
        "project.license is not 'Apache-2.0'",
        "sdist force-include does not map '../../LICENSE' to 'LICENSE'",
        "sdist force-include does not map '../../NOTICE' to 'NOTICE'",
    ]


def test_a_licensed_member_passes():
    member = {
        "project": {"license": LICENSE},
        "tool": {"hatch": {"build": {"targets": {"sdist": {"force-include": dict(FORCE_INCLUDE)}}}}},
    }
    assert license_problems(member) == []
