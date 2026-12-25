"""The `coder-eval run` a live boundary test drives under docker, and the kind a task plans to."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import yaml

from coder_eval.harness.registry import registry
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.inputs.container_paths import CONTAINER_HOME
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.settings import Settings
from tests.live.harness.conftest import LIVE_KINDS, REPO
from tests.live.models import LIVE_MODELS


RUN_TIMEOUT_SECONDS = 900


def harness_kind(task_file: Path, *, settings: Settings, environ: Mapping[str, str]) -> str | None:
    """The harness kind ``plan`` resolves for one task file; for a refused file, its YAML's
    ``agent.type``, or ``None`` when it names none."""
    experiment, default_experiment = load_experiments(None, environ=environ)
    result = compile_plan(
        [task_file],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ=environ, cwd=REPO),
        settings=settings,
        run_id="user-corpus",
        created_at=datetime.now(UTC),
    )
    if isinstance(result, Plan) and result.tasks:
        return result.tasks[0].harness.kind
    authored = yaml.safe_load(task_file.read_text(encoding="utf-8"))
    kind = (authored.get("agent") or {}).get("type") if isinstance(authored, dict) else None
    return kind if isinstance(kind, str) else None


def run_arguments(task: Path, kind: str, model: str, run_dir: Path, *extra: str) -> list[str]:
    """``coder-eval run`` on ``task`` under docker, with the live overrides of ``kind``."""
    arguments = ["uv", "run", "coder-eval", "run", str(task), "--type", kind, "--model", model]
    arguments += [part for entry in LIVE_MODELS[kind].overrides for part in ("-D", entry)]
    arguments += ["--driver", "docker", "--preservation-mode", "MOVE_ON_WRITE", "--run-dir", str(run_dir)]
    return [*arguments, *extra]


def provider_arguments(kind: str, staging: Path) -> list[str]:
    """The ``-D`` entries that give ``kind`` its live provider in a container.

    They forward the credential names that no contract declares, and mount the provider files, which
    this writes under ``staging``. `plan` refuses a ``staging`` inside the task's directory.
    """
    live = LIVE_KINDS[kind]
    declared = registry()[kind].contract.credential_variables
    names = [name for name in live.names if name not in declared] if live.in_environment else []
    mounts: list[str] = []
    for relative, text in (live.provider_files() if live.provider_files is not None else {}).items():
        source = staging / relative
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(text, encoding="utf-8")
        mounts.append(f"{source}:{CONTAINER_HOME}/{relative}:ro")
    entries = {"env_passthrough_extra": names, "extra_mounts": mounts}
    return [
        part for key, value in entries.items() if value for part in ("-D", f"sandbox.docker.{key}={json.dumps(value)}")
    ]


def run(arguments: Sequence[str], *, timeout_seconds: float = RUN_TIMEOUT_SECONDS, cwd: Path = REPO) -> None:
    """Run the CLI from ``cwd`` (the repository root by default), with telemetry off; the run directory is
    the result. ``coder-eval`` loads the ``.env`` of its working directory."""
    subprocess.run(
        list(arguments),
        stdin=subprocess.DEVNULL,
        env={**os.environ, "TELEMETRY_ENABLED": "false"},
        cwd=cwd,
        timeout=timeout_seconds,
        check=False,
    )


def replicates(run_dir: Path) -> dict[str, Replicate]:
    """Every replicate the run planned, by ``variant/task/replicate``."""
    store = RunStore(run_dir, redactor=Redactor())
    return {
        f"{entry.key.variant_id}/{entry.key.task_id}/{entry.key.replicate}": store.load(entry.key)
        for entry in store.read_plan().tasks
    }
