"""Check that every row of the smoke-fail bucket's run failed.

`make test-smoke` runs the `smoke-fail` bucket, requires `coder-eval run` to exit 1, then runs
this over the bucket's run directory:

    uv run python -m tools.check_smoke_fail <run-dir>

Each `smoke-fail` task is a failure-detection sentinel, so each row must be in the `failed`
category. A row in `error` or `infra_error` (a crash, a refused file, a dead credential) is not the
failure the task detects. It reads the final rows of `run.json`; `rows.jsonl` is an append log
that also holds every row a replicate wrote before its last.

It exits 1 and prints each row that is not `failed`. It also exits 1, with one line, when
`run.json` is missing, is not JSON, has no `rows` or holds a row that is not a row summary, or
holds no row.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, ValidationError

from coder_eval.pipeline.run_layout import RUN_JSON
from coder_eval.schema.records.index import RowSummary


class _PublishedRows(BaseModel):
    rows: list[RowSummary]


def _first_error(error: ValidationError) -> str:
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else first["msg"]


def row_problems(run_dir: Path) -> list[str]:
    """One line for each row of ``run_dir`` that is not ``failed``, or why there is no row to read."""
    published = run_dir / RUN_JSON
    if not published.is_file():
        return [f"{published} is missing"]
    try:
        rows = _PublishedRows.model_validate_json(published.read_bytes()).rows
    except ValidationError as error:
        return [f"{published} is not a published run: {_first_error(error)}"]
    if not rows:
        return [f"{published} holds no row"]
    return [
        f"{row.task_id}: {row.category} ({row.status}): {row.error_message or 'no error message'}"
        for row in rows
        if row.category != "failed"
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that every row of the smoke-fail bucket's run failed.")
    parser.add_argument("run_dir", type=Path)
    problems = row_problems(parser.parse_args(argv).run_dir)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
