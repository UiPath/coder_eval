"""The LiteLLM proxy's own uv project (``tools/litellm_proxy``) keeps the floors and the updates of the main one.

The proxy cannot share the main lock (ADR 0008#proxy-join-core), so two pyprojects name litellm.
A CVE floor raised in one of them only is a floor the other one does not have.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet


REPO = Path(__file__).resolve().parents[3]
PROXY = REPO / "tools" / "litellm_proxy"


def _litellm_specifier(requirements: list[str]) -> SpecifierSet:
    found = [Requirement(line).specifier for line in requirements if Requirement(line).name == "litellm"]
    assert len(found) == 1, requirements
    return found[0]


def _project(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_the_proxy_names_the_litellm_range_of_the_main_project() -> None:
    main = _project(REPO / "pyproject.toml")["project"]
    proxy = _project(PROXY / "pyproject.toml")["project"]
    assert isinstance(main, dict)
    assert isinstance(proxy, dict)
    extra = _litellm_specifier(main["optional-dependencies"]["litellm"])
    assert _litellm_specifier(main["optional-dependencies"]["dev"]) == extra
    assert _litellm_specifier(proxy["dependencies"]) == extra


def test_the_proxy_has_a_lock() -> None:
    assert (PROXY / "uv.lock").is_file()


def test_dependabot_updates_the_proxy_lock() -> None:
    config = yaml.safe_load((REPO / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    directories = {update["directory"] for update in config["updates"] if update["package-ecosystem"] == "uv"}
    assert directories == {"/", "/tools/litellm_proxy"}
