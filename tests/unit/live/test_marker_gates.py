"""Which make target may spend money, pinned where it cannot be argued about.

`tests/live` costs a real model call per case, so exactly one entry point selects it. The docker
half of the `driver` fixture carries ``pytest.mark.docker``, a fixture-param mark propagates to
the item, and `make test-docker` therefore used to collect twelve live turns for anyone with a
token in `.env`. The marker expression is read out of the `Makefile` here rather than spelled
again, so a target that changes its mind about this is what fails.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.live.gates import GROUP_VARIABLE, REQUIRE_VARIABLE


REPO = Path(__file__).resolve().parents[3]
MAKEFILE = REPO / "Makefile"
LIVE = REPO / "tests" / "live"


def _marker_expression(target: str) -> str:
    """The one ``-m`` expression a make target runs, with its ``$(NAME)`` variables resolved."""
    text = MAKEFILE.read_text(encoding="utf-8")
    body = re.split(rf"^{re.escape(target)}:.*$", text, flags=re.MULTILINE)[1].split("\n\n")[0]
    found = re.findall(r'-m\s+"?([^"\n]+?)"?\s', body)
    assert len(found) == 1, f"{target} must run exactly one marker expression, found {found}"
    variable = re.fullmatch(r"\$\((\w+)\)", found[0])
    if variable is None:
        return found[0]
    return re.split(rf"^{variable.group(1)}\s*:?=\s*", text, flags=re.MULTILINE)[1].split("\n")[0].strip()


def _collected(expression: str, where: Path) -> int:
    """How many cases under ``where`` a marker expression selects, asked of pytest itself.

    A fixture-param mark reaches an item only at collection, so no static read of the tree can
    answer this. The child runs with ``-n 0`` so it collects rather than forking workers.
    """
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(where),
            "--collect-only",
            "-q",
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
            "-m",
            expression,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=REPO,
        env={name: value for name, value in os.environ.items() if name not in (GROUP_VARIABLE, REQUIRE_VARIABLE)},
        check=False,
    )
    found = re.search(r"(\d+)/?\d* tests? collected", result.stdout)
    if found is None:
        assert "no tests collected" in result.stdout, result.stdout[-2000:]
        return 0
    return int(found.group(1))


def test_the_docker_target_collects_no_live_turn() -> None:
    assert _collected(_marker_expression("test-docker"), LIVE) == 0


def test_the_live_target_is_the_one_that_collects_them() -> None:
    """Without this, emptying the docker expression of everything would also pass the case above."""
    assert _collected(_marker_expression("test-live"), LIVE) > 0


def _modules() -> list[Path]:
    return sorted(LIVE.rglob("test_*.py"))


def _marks(value: ast.expr) -> list[str]:
    elements = value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
    return [ast.unparse(element) for element in elements]


@pytest.mark.parametrize("module", _modules(), ids=[path.stem for path in _modules()])
def test_every_live_module_carries_the_marker_its_package_claims(module: Path) -> None:
    """``tests/live/__init__.py`` says every module here is marked; nothing checked that it was."""
    tree = ast.parse(module.read_text(encoding="utf-8"))
    marked = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets)
        and "pytest.mark.live" in _marks(node.value)
    ]
    assert marked, f"{module.relative_to(REPO)} must set pytestmark = pytest.mark.live"


def test_there_are_live_modules_to_check() -> None:
    assert _modules(), "an empty tree would make the marker check vacuous"
