"""A run directory with a two-key plan, shared by the store tests."""

from __future__ import annotations

import importlib.metadata
import os
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.harness.registry import HARNESS_GROUP, load_harnesses
from coder_eval.harness.registry import _reset_for_tests as reset_registry
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import compile_plan
from coder_eval.schema.inputs.agent_config import _reset_kind_configs as reset_kind_configs
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.settings import Settings
from tests import factories
from tests.hermetic import hermetic_path, shell_python
from tests.unit.harness.conftest import entry_point
from tests.unit.harness.fake_harness import FAKE_KIND
from tests.unit.resolve.conftest import REPO, clear_ambient_settings


KEY_A = ReplicateKey(variant_id="default", task_id="smoke", replicate=0)
KEY_B = ReplicateKey(variant_id="default", task_id="smoke", replicate=1)
UNPLANNED = ReplicateKey(variant_id="default", task_id="never-planned", replicate=0)


def plan_for(*keys: ReplicateKey) -> Plan:
    return factories.plan(tasks=[factories.task_plan(key=key) for key in keys])


@pytest.fixture(autouse=True)
def _hermetic_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear every environment variable ``Settings`` reads, so a developer's shell (an exported
    ``API_BACKEND`` or ``EVALUATION_BACKEND``) cannot change what a test resolves; telemetry stays off."""
    clear_ambient_settings(monkeypatch)
    monkeypatch.setenv("TELEMETRY_ENABLED", "false")


@pytest.fixture(autouse=True)
def _no_retry_wait(instant_backoff: list[float]) -> None:
    """A crash retries at once: no pipeline case asserts the delay the retry table asks for."""


@pytest.fixture
def store(tmp_path: Path) -> RunStore:
    """A store whose plan carries two replicates of one task."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(KEY_A, KEY_B))
    return store


def execution_for(key: ReplicateKey, **overrides: object):
    from coder_eval.schema.records.execution import Identity

    identity = Identity(
        run_id="2026-03-01_10-00-00", task_id=key.task_id, variant_id=key.variant_id, replicate=key.replicate
    )
    return factories.execution(identity=identity, plan_ref=_plan_ref(key), **overrides)


def _plan_ref(key: ReplicateKey):
    from coder_eval.schema.records.execution import PlanRef

    return PlanRef(task_key=key, plan_digest="0" * 64)


SIMULATION = {"enabled": True, "max_turns": 2, "persona": "a user", "goal": "get it done"}
"""The smallest enabled simulation block a task validates with: two turns, then stop."""

WRITE_PROOF = shell_python("open('proof.txt','w').write('hello')")
"""The default ``pre_run`` command: write ``hello`` to ``proof.txt``, in either host shell."""

PROOF_IS_THERE = shell_python("import os,sys; sys.exit(not os.path.isfile('proof.txt'))")
"""A command that exits 0 when ``proof.txt`` is a file, in either host shell."""


def touch(path: str) -> str:
    """A command that creates the empty file ``path``, in either host shell."""
    return shell_python(f"open('{path}','a').close()")


def make_dirs(path: str) -> str:
    """A command that creates the directory ``path`` and its parents, in either host shell."""
    return shell_python(f"import os; os.makedirs('{path}',exist_ok=True)")


FAKE_CRITERIA = [{"type": "file_exists", "path": "proof.txt", "description": "pre_run wrote its proof"}]


def fake_task(directory: Path, task_id: str = "fake_task", **fields: Any) -> Path:
    """One task file driving the fake CLI kind, with ``fields`` laid over a passing default.

    The default builds no venv; a case that needs one passes its own ``sandbox``.
    """
    body: dict[str, Any] = {
        "task_id": task_id,
        "description": "a task the fake CLI runs",
        "initial_prompt": "go",
        "agent": {"type": FAKE_KIND},
        "sandbox": {"driver": "tempdir", "python": None},
        "pre_run": [{"command": WRITE_PROOF}],
        "success_criteria": FAKE_CRITERIA,
        **fields,
    }
    path = directory / f"{task_id}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(body, sort_keys=False), encoding="utf-8")
    return path


def compile_fake(files: Sequence[Path], **options: Any) -> Plan:
    """The plan for ``files`` under the default experiment, refused loudly when it does not compile."""
    experiment, default_experiment = load_experiments(None, environ={})
    result = compile_plan(
        list(files),
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=REPO, **options),
        settings=Settings(anthropic_api_key="test-key"),
        run_id="2026-03-05_10-00-00",
        created_at=datetime(2026, 3, 5, 10, 0, tzinfo=UTC),
    )
    assert isinstance(result, Plan), f"the fake plan must compile: {result}"
    return result


def fake_environ(fake_dir: Path, home: Path) -> dict[str, str]:
    """The host mapping a fake run is handed: the fake CLI first on PATH, nothing else of the host."""
    return {"PATH": f"{fake_dir}{os.pathsep}{hermetic_path()}", "HOME": str(home)}


@pytest.fixture
def fake_kind() -> Iterator[Callable[[str], None]]:
    """Register the fake CLI kind beside the real ones, as ``attribute`` of the fake module.

    The real registry is restored afterwards, whatever the case registered.
    """
    real = list(importlib.metadata.entry_points(group=HARNESS_GROUP))

    def register(attribute: str = "FakeHarness") -> None:
        reset_registry()
        reset_kind_configs()
        points = [*real, entry_point(FAKE_KIND, attribute)]
        load_harnesses(entry_points=lambda group: points if group == HARNESS_GROUP else [])

    register()
    try:
        yield register
    finally:
        reset_registry()
        reset_kind_configs()
        load_harnesses()


@pytest.fixture
def in_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the case from ``tmp_path``, as an operator grades from their own checkout.

    The recorded-commands gate trusts host material under the working directory, and the fake
    tasks' directories live under ``tmp_path``.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path
