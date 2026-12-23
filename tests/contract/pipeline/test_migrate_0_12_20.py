"""``migrate`` reads what 0.12.20 wrote: a real agentless run, and the resolved task of each kind.

It misses whether a migrated value equals what 0.12.20 recorded: the view parity covers only
``fixtures/legacy/runs/`` (ADR 0030#migrate-drops-unset-0-12-keys).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.reader import normalise_legacy, without_unset_legacy_keys
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.schema.inputs.task import TaskDefinition


FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "v0_12_20"
RESOLVED: dict[str, Any] = json.loads((FIXTURE / "resolved_by_kind.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("kind", sorted(RESOLVED))
def test_every_kind_a_0_12_20_resolved_block_validates(kind: str) -> None:
    task = TaskDefinition.model_validate(without_unset_legacy_keys(normalise_legacy(RESOLVED[kind])))
    assert task.agent is not None


def test_a_set_claude_code_sdk_options_is_kept_and_validates() -> None:
    resolved = copy.deepcopy(RESOLVED["claude-code"])
    resolved["agent"]["sdk_options"] = {"effort": "low"}

    task = TaskDefinition.model_validate(without_unset_legacy_keys(normalise_legacy(resolved)))

    assert task.agent is not None
    assert task.agent.model_dump()["sdk_options"] == {"effort": "low"}


def test_a_0_12_20_run_migrates_every_row(tmp_path: Path) -> None:
    result = migrate_run(FIXTURE / "runs012", tmp_path / "out", redactor=Redactor())
    assert [row.quarantine for row in result.index.rows] == [None]
    assert result.absent == ()
