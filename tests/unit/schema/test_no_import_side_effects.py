"""Importing the schema layer reads nothing from the environment, opens no dotenv file and
loads no harness.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[3]

MODULES = [
    "coder_eval.schema.settings",
    "coder_eval.schema.inputs.agent_config",
    "coder_eval.schema.inputs.routing",
]


def _import_in_a_subprocess(module: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("module", MODULES)
def test_importing_reads_no_removed_knob(module: str) -> None:
    import os

    env = {**os.environ, "DEFAULT_AGENT_MODEL": "poison", "PYTHONPATH": str(REPO / "src")}
    result = _import_in_a_subprocess(module, env)
    assert result.returncode == 0, result.stderr


def test_the_guard_still_fires_when_load_settings_runs() -> None:
    """The child's stderr is UTF-8 on every host: the refusal it prints is not ASCII."""
    import os

    env = {**os.environ, "DEFAULT_AGENT_MODEL": "poison", "PYTHONPATH": str(REPO / "src"), "PYTHONUTF8": "1"}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from coder_eval.schema.settings import load_settings; load_settings(dotenv=None)",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode != 0
    assert "DEFAULT_AGENT_MODEL" in result.stderr


def test_importing_settings_does_not_read_a_dotenv_file(tmp_path: Path) -> None:
    import os

    (tmp_path / ".env").write_text("LOG_LEVEL=FROM_DOTENV\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    env.pop("LOG_LEVEL", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; from coder_eval.schema import settings; print(os.environ.get('LOG_LEVEL'))",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "None"


def test_importing_the_schema_loads_no_harness() -> None:
    """The kind list arrives through the registry, never as a schema import.

    A schema that loaded the entry points itself would make every kind reachable from any
    process that touched a model, and the layer chain would point up.
    """
    import os

    script = (
        "import sys;"
        "import coder_eval.schema.inputs.task, coder_eval.schema.inputs.criteria;"
        "from coder_eval.schema.inputs.agent_config import kind_configs;"
        "print(len(kind_configs()), 'coder_eval.harness.registry' in sys.modules)"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0 False"
