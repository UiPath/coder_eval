"""The rule that nothing measured a set of rows, replayed from the cases that own its answers.

``fixtures/unmeasured_cases.json`` is shared with the Evalboard's ``lib/status.ts``, which applies
the rule to the ``task_results`` of ``run.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.bridge import legacy_tally
from coder_eval.schema.records.tally import unmeasured_set
from coder_eval.schema.status import FinalStatus, report_bucket
from tests.unit.pipeline.test_legacy_bridge import _row


_FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "unmeasured_cases.json"
_CASES = json.loads(_FIXTURE.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_the_roll_up_rule_matches_the_shared_cases(case: dict[str, Any]) -> None:
    rows = [_row(**row, category=report_bucket(FinalStatus(row["status"]), boundary=None)) for row in case["rows"]]
    unmeasured_variants = [
        variant
        for variant in dict.fromkeys(row.variant_id for row in rows)
        if unmeasured_set(legacy_tally([row for row in rows if row.variant_id == variant]))
    ]
    assert unmeasured_variants == case["unmeasured_variants"]
    assert unmeasured_set(legacy_tally(rows)) is case["unmeasured_run"]


def test_the_shared_cases_hold_every_status() -> None:
    assert {row["status"] for case in _CASES for row in case["rows"]} == set(FinalStatus)
