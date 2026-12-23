"""One version for every package, the action, the plugin and ``__version__``.

``python -m tools.set_version <version>`` (``make set-version V=<version>``) rewrites every literal of
`versioned_files` and every ``coder-eval*==`` pin in the package manifests. `check` lists each one
that disagrees with the root ``pyproject.toml``, and a test runs it on every commit.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path


VERSION_PATTERN = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
"""A release version: a final ``X.Y.Z``, each part without a leading zero."""

REPO = Path(__file__).resolve().parents[1]
ROOT_MANIFEST = Path("pyproject.toml")
PACKAGE_PREFIX = "coder-eval"

MANIFEST_VERSION = re.compile(r'^version = "(?P<version>[^"]+)"$', re.MULTILINE)

LITERAL_FILES: tuple[tuple[Path, re.Pattern[str]], ...] = (
    (Path("src/coder_eval/__init__.py"), re.compile(r'^__version__ = "(?P<version>[^"]+)"$', re.MULTILINE)),
    (
        Path("plugins/coder-eval/.claude-plugin/plugin.json"),
        re.compile(r'^[ \t]*"version": "(?P<version>[^"]+)",[ \t]*$', re.MULTILINE),
    ),
    (Path("action.yml"), re.compile(r'^[ \t]*default: "(?P<version>[^"]+)"[ \t]+# <-- kept in sync', re.MULTILINE)),
)
"""The files outside the package manifests that hold the version, with the pattern that finds it."""

_PINNED = re.compile(rf'"(?P<name>{PACKAGE_PREFIX}(?:-[a-z]+)?)==(?P<version>[^"]+)"')
_REQUIREMENT_NAME = re.compile(r"^[A-Za-z0-9._-]+")


def manifests(repo: Path = REPO) -> list[Path]:
    """The package manifests, relative to ``repo``: the root, each harness package and each vendor."""
    found = [*sorted(repo.glob("harnesses/*/pyproject.toml")), *sorted(repo.glob("vendors/*/pyproject.toml"))]
    return [ROOT_MANIFEST, *(path.relative_to(repo) for path in found)]


def versioned_files(repo: Path = REPO) -> list[tuple[Path, re.Pattern[str]]]:
    """Every file that holds the version as a literal: each manifest and `LITERAL_FILES`."""
    return [*((manifest, MANIFEST_VERSION) for manifest in manifests(repo)), *LITERAL_FILES]


def project_version(repo: Path = REPO) -> str:
    return tomllib.loads((repo / ROOT_MANIFEST).read_text(encoding="utf-8"))["project"]["version"]


def sibling_requirements(manifest: Path) -> list[str]:
    """Every requirement of the manifest, extras included, on one of the sibling packages."""
    project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
    requirements = [
        *project.get("dependencies", []),
        *(r for extra in project.get("optional-dependencies", {}).values() for r in extra),
    ]
    return [r for r in requirements if (m := _REQUIREMENT_NAME.match(r)) and m.group(0).startswith(PACKAGE_PREFIX)]


def _not_final(version: str) -> str:
    return f"{version!r} is not a final X.Y.Z, with no leading zero"


def check(repo: Path = REPO) -> list[str]:
    """A root version that is not final, and every literal or sibling requirement that disagrees with the
    root manifest, one line each, by its ``/`` path."""
    expected = project_version(repo)
    problems: list[str] = []
    if not re.fullmatch(VERSION_PATTERN, expected):
        problems.append(f"{ROOT_MANIFEST.as_posix()}: {_not_final(expected)}")
    for path, pattern in versioned_files(repo):
        found = [match["version"] for match in pattern.finditer((repo / path).read_text(encoding="utf-8"))]
        if found != [expected]:
            problems.append(f"{path.as_posix()}: {found or 'no version literal'} != {expected}")
    for manifest in manifests(repo):
        for requirement in sibling_requirements(repo / manifest):
            if not requirement.endswith(f"=={expected}"):
                problems.append(f"{manifest.as_posix()}: {requirement!r} is not pinned to =={expected}")
    return problems


def write(repo: Path, version: str) -> None:
    """Set every literal and every ``==`` sibling pin to ``version``; a version outside `VERSION_PATTERN` is refused."""
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError(_not_final(version))
    for path, pattern in versioned_files(repo):
        target = repo / path
        target.write_text(swap_version(pattern, target.read_text(encoding="utf-8"), version), encoding="utf-8")
    for manifest in manifests(repo):
        target = repo / manifest
        text = target.read_text(encoding="utf-8")
        target.write_text(_PINNED.sub(lambda m: f'"{m["name"]}=={version}"', text), encoding="utf-8")


def swap_version(pattern: re.Pattern[str], text: str, version: str) -> str:
    """Replace the ``version`` group of the first match and keep the rest of the line."""

    def swap(match: re.Match[str]) -> str:
        start, end = (index - match.start() for index in match.span("version"))
        return match.group(0)[:start] + version + match.group(0)[end:]

    return pattern.sub(swap, text, count=1)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m tools.set_version <version>", file=sys.stderr)
        return 2
    try:
        write(REPO, argv[0])
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    problems = check(REPO)
    print("\n".join(problems) or f"every versioned file is {argv[0]}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
