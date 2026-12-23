"""`prepare_grade` names the staged plugin folders as ``PLUGIN_DIRS``, joined by the grade environment's
PATH separator (ADR 0012#grade-command-gets-plugin)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker_args import CONTAINER_PATHSEP
from coder_eval.env.grade_env import UNSTAGED_MATERIAL_PATH, GradeEnvironment, GradeMaterial, prepare_grade
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import SweepReport
from coder_eval.schema.inputs.container_paths import PLUGIN_DIRS_VAR, REFERENCE_DIR_VAR
from coder_eval.schema.records.execution import Isolation
from tests.unit.env.test_grade_env_overlap import ROOT, SCRATCH, _GatedEnv


TWO_DIRS = ("/opt/coder-eval/skills/k/plugins/a", "/opt/coder-eval/skills/k/plugins/b")


async def _prepared(
    isolation: Isolation, plugin_dirs: tuple[str, ...], tmp_path: Path, *, final: bool = True
) -> GradeEnvironment:
    env = _GatedEnv(isolation=isolation)
    env.gate.set()
    build = WorkspaceBuild(root=ROOT, scratch=SCRATCH, ignore=effective_ignore_patterns(), plugin_dirs=plugin_dirs)
    return await prepare_grade(
        env,  # type: ignore[arg-type]
        build,
        GradeMaterial(reference_dir=tmp_path),
        swept=SweepReport(),
        final=final,
    )


class TestPluginDirs:
    async def test_a_container_grade_names_every_plugin_dir_in_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(os, "pathsep", ";")
        prepared = await _prepared("container", TWO_DIRS, tmp_path)
        try:
            assert prepared.criterion_env[PLUGIN_DIRS_VAR] == ":".join(TWO_DIRS) == CONTAINER_PATHSEP.join(TWO_DIRS)
        finally:
            await prepared.close()

    async def test_a_host_grade_joins_with_the_host_separator(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(os, "pathsep", ";")
        host_dirs = (str(tmp_path / "a"), str(tmp_path / "b"))
        prepared = await _prepared("none", host_dirs, tmp_path)
        try:
            assert prepared.criterion_env[PLUGIN_DIRS_VAR] == ";".join(host_dirs)
        finally:
            await prepared.close()

    async def test_no_staged_plugin_names_nothing(self, tmp_path: Path) -> None:
        prepared = await _prepared("container", (), tmp_path)
        try:
            assert PLUGIN_DIRS_VAR not in prepared.criterion_env
        finally:
            await prepared.close()

    async def test_a_between_turns_check_names_the_plugin_dirs_too(self, tmp_path: Path) -> None:
        prepared = await _prepared("container", TWO_DIRS, tmp_path, final=False)
        try:
            assert prepared.criterion_env[PLUGIN_DIRS_VAR] == CONTAINER_PATHSEP.join(TWO_DIRS)
            assert prepared.criterion_env[REFERENCE_DIR_VAR] == UNSTAGED_MATERIAL_PATH
        finally:
            await prepared.close()
