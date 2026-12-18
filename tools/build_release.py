"""Build every released distribution into one directory, one ``uv build --package`` per name.

``python -m tools.build_release <out-dir>`` builds the wheel and sdist of each manifest that
`tools.set_version.manifests` names: the root, each harness package and each vendor package. A
workspace member outside that list is never built here (ADR 0002#internal-packages-never-released).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from tools.set_version import REPO, manifests


UV = shutil.which("uv") or "uv"


def distribution_name(repo: Path, manifest: Path) -> str:
    """The ``[project].name`` of ``manifest``, a path relative to ``repo``."""
    return tomllib.loads((repo / manifest).read_text(encoding="utf-8"))["project"]["name"]


def released_names(repo: Path = REPO) -> list[str]:
    """The distribution name of each released manifest, in `manifests` order."""
    return [distribution_name(repo, m) for m in manifests(repo)]


def build_command(name: str, out_dir: Path) -> list[str]:
    """The ``uv build`` argument vector of one distribution."""
    return [UV, "build", "--package", name, "-o", str(out_dir)]


def build_commands(out_dir: Path, repo: Path = REPO) -> list[list[str]]:
    """One ``uv build`` argument vector per released name."""
    return [build_command(name, out_dir) for name in released_names(repo)]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m tools.build_release <out-dir>", file=sys.stderr)
        return 2
    for command in build_commands(Path(argv[0])):
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL, cwd=REPO)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
