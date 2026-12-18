"""The live bench: every built-in agent harness's contract rows against its live model.

``make test-live`` and the live job of each kind run it. It prints each report (``-s``, and in a
failed job's log) and fails on a ``DRIFT``, or when every row is ``SKIPPED``: then no probe
reached a verdict, and a green bench would say nothing. A kind with no credential or no model is skipped,
or fails under ``LIVE_REQUIRE=1``.
``BENCH_DRIVERS=docker`` runs the docker half.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from coder_eval.testing.bench import Verdict, bench
from tests.contract.env.conftest import docker_is_usable
from tests.live.gates import skip_unmet
from tests.live.harness.conftest import LIVE_KINDS, credential_present, image_arch_unmet, live_model, missing_model
from tests.live.models import LIVE_MODELS


pytestmark = pytest.mark.live

DRIVERS = os.environ.get("BENCH_DRIVERS", "tempdir").split(",")


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("kind", sorted(LIVE_MODELS))
def test_the_bench_finds_no_drift(kind: str, driver: str, tmp_path: Path) -> None:
    if driver == "docker" and (why := docker_is_usable() or image_arch_unmet(LIVE_KINDS[kind])) is not None:
        skip_unmet(why)
    if not credential_present(LIVE_KINDS[kind].credentials):
        skip_unmet(f"no credential for {kind}")
    if (reason := missing_model(LIVE_KINDS[kind])) is not None:
        skip_unmet(reason)
    model = live_model(LIVE_KINDS[kind])
    report = asyncio.run(
        bench(
            kind,
            model,
            driver="docker" if driver == "docker" else "tempdir",
            run_dir=tmp_path,
            environ=dict(os.environ),
            host_home=Path.home(),
        )
    )
    print(report.to_markdown())  # noqa: T201 — the report is the job log a DRIFT is read from
    drifted = [f"{row.row}: {row.evidence}" for row in report.rows if row.verdict is Verdict.DRIFT]
    assert drifted == [], f"{kind} on {driver} drifted:\n" + "\n".join(drifted)
    assert any(row.verdict is not Verdict.SKIPPED for row in report.rows), (
        f"{kind} on {driver}: every row was SKIPPED, so no probe reached a verdict"
    )
