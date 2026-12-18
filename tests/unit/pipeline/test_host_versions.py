"""The host facts a run records: the coder-eval and skills commits and the package versions (arch#execution-json)."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from importlib.metadata import PackageNotFoundError, entry_points, version
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar

import pytest

import coder_eval
from coder_eval.env.host import HostCli
from coder_eval.harness.registry import HARNESS_GROUP, registry
from coder_eval.pipeline import host_versions
from coder_eval.pipeline.host_versions import (
    coder_eval_commit,
    git_short_head,
    harness_packages,
    host_packages,
    judge_packages,
    skills_commit,
)
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import StagedPlugins
from coder_eval.testing.conformance import write_program
from tests.unit.harness.fake_harness import DemoHarness


GIT = shutil.which("git") or "git"


def _clear() -> None:
    git_short_head.cache_clear()
    host_packages.cache_clear()
    host_versions._harness_packages.cache_clear()


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    _clear()
    yield
    _clear()


def test_a_source_checkout_reports_its_commit() -> None:
    commit = coder_eval_commit()
    assert commit is not None
    assert re.fullmatch(r"[0-9a-f]{8}", commit)


def test_a_package_outside_a_checkout_reports_no_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A wheel inside some other repository must not report that repository's commit."""
    installed = tmp_path / "site-packages" / "coder_eval" / "__init__.py"
    installed.parent.mkdir(parents=True)
    installed.touch()
    (tmp_path / "site-packages" / ".git").mkdir()
    monkeypatch.setattr(coder_eval, "__file__", str(installed))
    assert coder_eval_commit() is None


def test_no_git_reports_no_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_versions.shutil, "which", lambda _name: None)
    assert coder_eval_commit() is None


def test_a_git_that_prints_bytes_outside_utf8_reports_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = write_program(
        tmp_path, "git", "import sys\nsys.stderr.buffer.write(bytes([255, 254]))\nraise SystemExit(1)\n"
    )
    monkeypatch.setattr(host_versions.shutil, "which", lambda _name: str(git))
    assert coder_eval_commit() is None


def git_checkout(root: Path) -> Path:
    """A git checkout at ``root`` with one empty commit."""
    root.mkdir(parents=True)
    identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    for argv in (
        [GIT, "-C", str(root), "init", "-q"],
        [GIT, "-C", str(root), *identity, "commit", "-q", "--allow-empty", "-m", root.name],
    ):
        subprocess.run(argv, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
    return root


def test_git_short_head_reads_a_checkout(tmp_path: Path) -> None:
    commit = git_short_head(git_checkout(tmp_path / "repo"))
    assert commit is not None
    assert re.fullmatch(r"[0-9a-f]{8}", commit)


def test_git_short_head_of_a_folder_outside_a_checkout_is_none(tmp_path: Path) -> None:
    """A ``.git`` file that names no checkout stops git's walk up to any checkout around ``tmp_path``."""
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / ".git").write_text("not a checkout", encoding="utf-8")
    assert git_short_head(folder) is None


def test_skills_commit_is_none_with_no_staged_plugin() -> None:
    assert skills_commit(None) is None
    assert skills_commit(StagedPlugins()) is None


def test_skills_commit_reads_the_first_source(tmp_path: Path) -> None:
    first = git_checkout(tmp_path / "first")
    second = git_checkout(tmp_path / "second")
    (first / "plugin").mkdir()
    commit = skills_commit(StagedPlugins(sources=[str(first / "plugin"), str(second)]))
    assert commit is not None
    assert commit == git_short_head(first)
    assert commit != git_short_head(second)


def test_the_packages_hold_pydantic() -> None:
    assert "pydantic" in host_packages()


def test_the_claude_sdk_is_recorded_by_the_claude_pin_not_by_the_host() -> None:
    assert "claude-agent-sdk" not in host_packages()
    assert harness_packages(registry()["claude-code"]())["claude-agent-sdk"] == version("claude-agent-sdk")


def test_a_harness_records_its_plugin_and_every_pin() -> None:
    codex = registry()["codex"]
    plugin = next(point.dist for point in entry_points(group=HARNESS_GROUP) if point.name == "codex")
    assert plugin is not None
    expected = {plugin.name: plugin.version} | {name: version(name) for name in codex.pinned}
    assert harness_packages(codex()) == expected


def test_antigravity_records_its_sdk() -> None:
    antigravity = registry()["antigravity"]
    assert antigravity.contract.sdk_package in harness_packages(antigravity())


def test_every_sdk_a_contract_names_is_pinned() -> None:
    """The pins are the one source of a harness's SDK in the record, so the contract's SDK is one of them."""
    unpinned = [
        kind
        for kind, harness_cls in registry().items()
        if harness_cls.contract.sdk_package is not None and harness_cls.contract.sdk_package not in harness_cls.pinned
    ]
    assert unpinned == []


def test_a_kind_with_no_entry_point_records_nothing() -> None:
    assert harness_packages(DemoHarness()) == {}


def test_a_pin_that_is_not_installed_leaves_its_slot_out() -> None:
    class _Unpinned(DemoHarness):
        pinned: ClassVar[Mapping[str, str]] = MappingProxyType({"no-such-distribution-coder-eval": "1.0"})

    assert harness_packages(_Unpinned()) == {}


def _task(*criteria: dict[str, object]) -> TaskDefinition:
    return TaskDefinition(
        task_id="judged",
        description="d",
        initial_prompt="do it",
        agent=parse_agent_config(type="codex"),
        sandbox=SandboxConfig(driver="tempdir"),
        success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}, *criteria],  # type: ignore[list-item]
    )


def test_an_agent_judge_records_the_packages_of_its_own_harness() -> None:
    """The judge grades on the host with its own kind, so a run of another kind still names that SDK."""
    judge = {"type": "agent_judge", "description": "judge", "prompt": "grade", "agent": {"type": "claude-code"}}
    assert judge_packages(_task(judge)) == harness_packages(registry()["claude-code"]())


def test_a_task_with_no_agent_judge_records_no_judge_packages() -> None:
    assert judge_packages(_task()) == {}


def test_a_missing_package_leaves_its_slot_out(monkeypatch: pytest.MonkeyPatch) -> None:
    def installed(name: str) -> str:
        if name == "openai":
            raise PackageNotFoundError(name)
        return version(name)

    monkeypatch.setattr(host_versions, "version", installed)
    found = host_packages()
    assert "openai" not in found
    assert found["pydantic"] == version("pydantic")


def test_a_missing_uv_leaves_its_slot_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_versions, "host_cli", lambda _name: None)
    assert "uv" not in host_packages()


def test_uv_is_recorded_by_its_version_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_versions, "host_cli", lambda _name: HostCli(path="/bin/uv", version="uv 9.9.9"))
    assert host_packages()["uv"] == "uv 9.9.9"
