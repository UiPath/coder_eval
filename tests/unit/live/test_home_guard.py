"""The live suite's HOME: it never stages into the real one, and a credential run gets its own.

On the local driver the HOME is the host HOME itself (ADR 0010), so the helpers that choose it
and write into it are checked here, where no model call is needed.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.protocol import Environment
from coder_eval.testing.conformance import ContainerShapedEnvironment, conformance_environment
from tests.live.harness.conftest import LIVE_KINDS, host_home_for, refuse_the_real_home


def _build(home: str) -> WorkspaceBuild:
    return WorkspaceBuild(root=PurePosixPath("/work"), scratch=PurePosixPath("/scratch"), ignore=frozenset(), home=home)


@pytest.fixture
async def local(tmp_path: Path) -> AsyncIterator[Environment]:
    async with conformance_environment(tmp_path) as env:
        yield env


class TestTheRealHomeGuard:
    async def test_a_local_build_whose_home_is_the_real_one_is_refused(self, local: Environment) -> None:
        with pytest.raises(RuntimeError, match="real HOME"):
            refuse_the_real_home(local, _build(str(Path.home())))

    async def test_a_local_build_with_its_own_home_passes(self, local: Environment, tmp_path: Path) -> None:
        refuse_the_real_home(local, _build(str(tmp_path / "host-home")))

    async def test_an_isolated_build_passes(self, tmp_path: Path) -> None:
        async with conformance_environment(tmp_path, driver=ContainerShapedEnvironment) as env:
            refuse_the_real_home(env, _build(str(Path.home())))


class TestTheHostHome:
    def test_a_credential_run_gets_an_empty_home_that_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = LIVE_KINDS["claude-code"]
        monkeypatch.setenv(live.credentials[0][0], "sk-test")
        home = host_home_for(tmp_path, live)
        assert home == tmp_path / "host-home"
        assert home.is_dir()
        assert list(home.iterdir()) == []

    def test_an_opencode_home_says_that_the_plugin_package_is_installed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = LIVE_KINDS["opencode"]
        for name in live.credentials[0]:
            monkeypatch.setenv(name, "test")
        config = host_home_for(tmp_path, live) / ".config/opencode"
        assert "@opencode-ai/plugin" in json.loads((config / "package.json").read_text())["dependencies"]
        assert (config / "node_modules").is_dir()
