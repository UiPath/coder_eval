"""The three lists of rule ids agree: the rows of the ladder README, the ruff ``external`` ids and the
rules that the repository implements.

The ladder README stays the one list of the rules: ``tests/lint/README.md``. This module restates none of it.
"""

import ast
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.lint.runner import ALL_RULES, PARSE_FAILURE_ID
from tools.workspace import REPO


pytestmark = pytest.mark.lint

_ID = re.compile(r"(R\d\d)\b")


def ladder_ids(readme: str) -> set[str]:
    """The id of each row of the ladder table."""
    return set(re.findall(r"^\| (R\d\d) \|", readme, re.MULTILINE))


def external_ids(pyproject: Mapping[str, Any]) -> set[str]:
    """The ids that ruff accepts in a ``noqa``, without the runner's parse-failure id."""
    return set(pyproject["tool"]["ruff"]["lint"]["external"]) - {PARSE_FAILURE_ID}


def rule_module_ids(repo: Path) -> set[str]:
    """The id of each ``tests/lint/rules/rNN_*.py`` module."""
    return {"R" + path.name[1:3] for path in (repo / "tests" / "lint" / "rules").glob("r[0-9][0-9]_*.py")}


def implemented_ids(repo: Path) -> set[str]:
    """The id of each rule module, and of each ``tests/test_*.py`` module whose docstring starts with one."""
    tests = {
        match.group(1)
        for path in (repo / "tests").glob("test_*.py")
        if (match := _ID.match(ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""))
    }
    return rule_module_ids(repo) | tests


def test_the_ladder_the_ruff_ids_and_the_rules_name_one_set() -> None:
    sets = {
        "tests/lint/README.md": ladder_ids((REPO / "tests" / "lint" / "README.md").read_text(encoding="utf-8")),
        "pyproject.toml external": external_ids(tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))),
        "the rule modules": implemented_ids(REPO),
    }
    common = set.intersection(*sets.values())
    extra = {name: sorted(ids - common) for name, ids in sets.items() if ids - common}
    assert not extra, "the lists of rule ids differ; ids that not every list holds: " + "; ".join(
        f"{name}: {', '.join(ids)}" for name, ids in extra.items()
    )


def test_every_rule_module_runs() -> None:
    outside = rule_module_ids(REPO) - {rule.id for rule in ALL_RULES}
    assert outside == {"R12", "R14", "R19"}, (
        "a rule module outside ALL_RULES must run through its own tree test, as R12, R14 and R19 do; "
        f"outside ALL_RULES now: {', '.join(sorted(outside))}"
    )


def test_ladder_ids_reads_the_table_rows() -> None:
    readme = "# Ladder\n\n| Id | Rule |\n|---|---|\n| R05 | no timing literal |\nR06 in prose\n"
    assert ladder_ids(readme) == {"R05"}


def test_external_ids_drops_the_parse_failure_id() -> None:
    assert external_ids({"tool": {"ruff": {"lint": {"external": ["R00", "R05"]}}}}) == {"R05"}


def test_implemented_ids_reads_the_rule_modules_and_the_test_docstrings(tmp_path: Path) -> None:
    (tmp_path / "tests" / "lint" / "rules").mkdir(parents=True)
    (tmp_path / "tests" / "lint" / "rules" / "r42_x.py").write_text('"""R42: x."""\n', encoding="utf-8")
    (tmp_path / "tests" / "test_y.py").write_text('"""R43: y."""\n', encoding="utf-8")
    (tmp_path / "tests" / "test_z.py").write_text('"""A test that is no rule; R44 in prose."""\n', encoding="utf-8")
    assert implemented_ids(tmp_path) == {"R42", "R43"}
