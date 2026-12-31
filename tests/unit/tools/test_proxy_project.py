"""The LiteLLM proxy's own uv project (``tools/litellm_proxy``) keeps the floors and the updates of the main one.

The proxy has its own lock (ADR 0008#proxy-join-core), so two pyprojects name litellm.
A CVE floor raised in one of them only is a floor the other one does not have. Dependabot also
updates the pre-commit hook repositories, and the commit hook runs the ruff of `uv.lock`.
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


def test_dependabot_updates_the_pre_commit_hook_repositories() -> None:
    config = yaml.safe_load((REPO / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    directories = [update["directory"] for update in config["updates"] if update["package-ecosystem"] == "pre-commit"]
    assert directories == ["/"]


def test_the_commit_hook_runs_the_ruff_of_the_lock() -> None:
    """A ruff hook repository is a second ruff pin, which can drift from the one in `uv.lock`."""
    config = yaml.safe_load((REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    assert [repo["repo"] for repo in config["repos"] if "ruff" in repo["repo"]] == []
    hooks = {hook["id"]: (repo["repo"], hook) for repo in config["repos"] for hook in repo["hooks"]}
    for name in ("ruff-format", "ruff"):
        repo, hook = hooks[name]
        assert repo == "local", name
        assert hook["entry"].startswith("uv run --frozen ruff "), name


def _proxy_models() -> dict[str, dict[str, object]]:
    config = yaml.safe_load((PROXY / "litellm-config.yaml").read_text(encoding="utf-8"))
    return {entry["model_name"]: entry["litellm_params"] for entry in config["model_list"]}


def test_the_atlascloud_model_routes_to_the_openai_compatible_gateway() -> None:
    params = _proxy_models()["atlascloud/qwen/qwen3.5-flash"]
    assert params["model"] == "openai/qwen/qwen3.5-flash"
    assert params["api_base"] == "https://api.atlascloud.ai/v1"
    assert params["api_key"] == "os.environ/ATLASCLOUD_API_KEY"
    # The gateway returns no usage.cost, and it has no OpenRouter provider routing.
    assert "extra_body" not in params


def test_the_start_script_exports_the_atlascloud_key() -> None:
    script = (PROXY / "start-litellm.sh").read_text(encoding="utf-8")
    assert 'export ATLASCLOUD_API_KEY="${ATLASCLOUD_API_KEY:-$(read_env ATLASCLOUD_API_KEY)}"' in script
