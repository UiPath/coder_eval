"""The plan options of the Harbor export tests."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from coder_eval.resolve.options import PlanOptions


def export_options(environ: Mapping[str, str] | None = None) -> PlanOptions:
    """The options `coder-eval export` compiles with: the plan runs on another host, so a docker
    task compiles on any host (ADR 0010#docker-needs-a-posix)."""
    return PlanOptions(environ=dict(environ or {}), cwd=Path.cwd(), for_this_host=False)
