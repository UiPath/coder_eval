"""A third-party harness drives a real turn, found only through its installed entry point.

Install the fixture, run without a sync, then sync it away again (``uv run`` keeps an extra
package, and an installed ``byoa-demo`` breaks the registry's exact assertions in the unit suite)::

    uv pip install -e tests/fixtures/byoa_demo_plugin
    uv run --no-sync pytest tests/test_byoa_plugin_live.py -m live -n 0
    make sync

The model is Claude Code's live model: Haiku, with the Bedrock id on ``API_BACKEND=bedrock``.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coder_eval.harness.registry import HARNESS_GROUP
from coder_eval.pipeline.run_layout import PLAN_JSON, RUN_JSON
from tests.live.gates import skip_unmet
from tests.live.harness.conftest import LIVE_KINDS, credential_present, live_model


pytestmark = pytest.mark.live

REPO = Path(__file__).resolve().parents[1]
KIND = "byoa-demo"
CLAUDE = LIVE_KINDS["claude-code"]


def _installed() -> bool:
    return KIND in importlib.metadata.entry_points(group=HARNESS_GROUP).names


def test_byoa_plugin_harness_runs_a_real_turn(tmp_path: Path) -> None:
    if not _installed():
        skip_unmet("the fixture is not installed: uv pip install -e tests/fixtures/byoa_demo_plugin")
    if not credential_present(CLAUDE.credentials):
        skip_unmet("no credential for claude-code")
    model = live_model(CLAUDE)
    assert model is not None
    run_dir = tmp_path / "run"
    arguments = [str(Path(sys.executable).parent / "coder-eval"), "run", str(REPO / "tasks" / "hello_date.yaml")]
    arguments += ["--type", KIND, "--model", model, "-D", "agent.demo_label=live", "--run-dir", str(run_dir)]
    done = subprocess.run(
        arguments,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "TELEMETRY_ENABLED": "false"},
        cwd=REPO,
        timeout=600,
        check=False,
    )
    assert (run_dir / RUN_JSON).is_file(), f"no {RUN_JSON}; coder-eval exited {done.returncode}"
    summary = json.loads((run_dir / RUN_JSON).read_text(encoding="utf-8"))
    assert summary["tasks_succeeded"] == 1, summary
    assert summary["task_results"][0]["harness_kind"] == KIND
    plan = json.loads((run_dir / PLAN_JSON).read_text(encoding="utf-8"))
    assert plan["tasks"][0]["task"]["agent"]["demo_label"] == "live"
