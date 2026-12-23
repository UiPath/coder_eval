"""The CLI tests invoke the real command, which calls ``load_settings``: keep that hermetic."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coder_eval.schema import settings as settings_module
from tests.unit.resolve.conftest import REPO, clear_ambient_settings


SMOKE_SANDBOX = "sandbox:\n  driver: tempdir\n"
"""The corpus smoke task's sandbox block, as its file spells it."""


@pytest.fixture(autouse=True)
def _hermetic_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear every environment variable ``Settings`` reads, so a developer's shell cannot
    change what a planned task resolves to."""
    clear_ambient_settings(monkeypatch)
    monkeypatch.setenv("TELEMETRY_ENABLED", "false")
    monkeypatch.setattr(settings_module, "load_dotenv", _no_dotenv)


def _no_dotenv(*_args: object, **_kwargs: object) -> bool:
    """A test that runs in the checkout must not read its ``.env``: CI has none."""
    return False


@pytest.fixture(scope="session")
def smoke_task(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The corpus smoke task with ``sandbox.python: null``, as a CLI argument.

    The corpus task builds a venv that no CLI test reads. Only the sandbox block changes, so a
    case that writes a variant of this file edits the same text as the corpus file.
    """
    text = (REPO / "tasks" / "agentless_smoke_test.yaml").read_text(encoding="utf-8")
    assert text.count(SMOKE_SANDBOX) == 1, "the corpus smoke task no longer spells its sandbox block this way"
    text = text.replace(SMOKE_SANDBOX, SMOKE_SANDBOX + "  python: null\n")
    assert yaml.safe_load(text)["sandbox"] == {"driver": "tempdir", "python": None}
    path = tmp_path_factory.mktemp("smoke") / "agentless_smoke_test.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.fixture
def in_smoke_checkout(smoke_task: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the case from the smoke task's directory, as an operator grades from the checkout that
    holds the task: a stored grade copies that directory in, and the recorded-commands gate trusts
    only material under the working directory."""
    monkeypatch.chdir(Path(smoke_task).parent)
