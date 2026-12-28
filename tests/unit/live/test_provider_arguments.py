"""`provider_arguments`: what a boundary run adds so that a kind reaches its live provider in a container."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coder_eval.resolve.overrides import build_overrides
from tests.live.boundary.cli_run import provider_arguments
from tests.live.harness.conftest import AZURE, PI_PROVIDER_FILE
from tests.live.models import LIVE_MODELS


KEY = "a-key-value-that-must-not-travel"


@pytest.fixture(autouse=True)
def azure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AZURE[0], KEY)
    monkeypatch.setenv(AZURE[1], "resource")
    monkeypatch.setenv("PI_SPIKE_MODEL", "azure/some-model")


def test_the_azure_names_are_forwarded_for_pi_and_opencode_only(tmp_path: Path) -> None:
    forwarded = {
        kind: found
        for kind in LIVE_MODELS
        if (found := _overrides(kind, tmp_path).get("sandbox.docker.env_passthrough_extra"))
    }
    assert forwarded == {"pi": list(AZURE), "opencode": list(AZURE)}


def test_pi_mounts_its_provider_file_in_the_agent_home_without_the_key(tmp_path: Path) -> None:
    [mount] = _overrides("pi", tmp_path)["sandbox.docker.extra_mounts"]
    assert mount == f"{tmp_path / PI_PROVIDER_FILE}:/root/{PI_PROVIDER_FILE}:ro"
    written = (tmp_path / PI_PROVIDER_FILE).read_text(encoding="utf-8")
    assert "azure" in json.loads(written)["providers"]
    assert KEY not in written


def _overrides(kind: str, staging: Path) -> dict[str, list[str]]:
    arguments = provider_arguments(kind, staging)
    assert arguments[::2] == ["-D"] * (len(arguments) // 2)
    return build_overrides(set_overrides=arguments[1::2])
