"""Check what one run of the composite action left behind (ADR 0020#action-dogfood-agentless).

The `action-dogfood` job runs `action.yml` from the checkout, then runs this over the action's
outputs:

    uv run --extra dev python -m tools.check_action_run --workdir tasks \\
        --run-dir <run-dir> --junit <junit-path> --run-md <run-md-path> --coder-eval "$(command -v coder-eval)"

It exits 1 and prints each problem when an output is absolute, a report is missing or failed, the
``-D`` list did not reach the plan as one list, or the action's ``coder-eval`` cannot plan a task of
the BYOA fixture's kind.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from defusedxml.ElementTree import parse


OVERRIDE_PATH = "agent.allowed_tools"
OVERRIDE_TOOLS = ["Read", "Write", "Bash", "Glob"]
"""The ``-D`` list the job passes. The ``none`` kind drops it, so the plan records it under ``ignored``."""

BYOA_KIND = "byoa-demo"
BYOA_PROBE = f"""task_id: action_extra_packages_probe
description: Plans only when the {BYOA_KIND} kind is installed in the action's tool environment.
initial_prompt: not executed
agent:
  type: {BYOA_KIND}
success_criteria:
  - type: file_exists
    path: app.py
    description: not executed
"""


def output_problems(outputs: dict[str, str]) -> list[str]:
    """Each output the action reported empty or absolute: both are relative to ``working-directory``."""
    return [
        f"output {name} is {value!r}, not a relative path"
        for name, value in outputs.items()
        if not value or value.startswith("/")
    ]


def junit_problems(junit: Path) -> list[str]:
    if not junit.is_file():
        return [f"{junit} is missing"]
    root = parse(junit).getroot()
    if root is None:
        return [f"{junit} has no root element"]
    counts = {key: int(root.get(key, "0")) for key in ("tests", "failures", "errors")}
    if counts["tests"] < 1 or counts["failures"] or counts["errors"]:
        return [f"{junit} reports {counts}"]
    return []


def run_problems(run_dir: Path) -> list[str]:
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    if run["tasks_run"] < 1 or run["tasks_succeeded"] != run["tasks_run"]:
        return [f"{run_dir}/run.json: {run['tasks_succeeded']} of {run['tasks_run']} tasks succeeded"]
    return []


def override_problems(run_dir: Path) -> list[str]:
    """The ``-D`` list reached the plan whole: not split on whitespace, its ``[`` not a glob."""
    plan = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
    ignored = [entry for task in plan["tasks"] for entry in task["ignored"] if entry["path"] == OVERRIDE_PATH]
    if [(entry["layer"], entry["value"]) for entry in ignored] != [("cli", OVERRIDE_TOOLS)]:
        return [f"{run_dir}/plan.json records {OVERRIDE_PATH} as {ignored!r}, not the -D list {OVERRIDE_TOOLS!r}"]
    return []


def byoa_problems(coder_eval: str) -> list[str]:
    """``extra-packages`` reached the action's tool environment: a task of the fixture's kind plans."""
    with tempfile.TemporaryDirectory(prefix="coder_eval_action_probe_") as scratch:
        probe = Path(scratch) / "probe.yaml"
        probe.write_text(BYOA_PROBE, encoding="utf-8")
        planned = subprocess.run(
            [coder_eval, "plan", str(probe)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    if planned.returncode != 0:
        return [f"`{coder_eval} plan` refused the {BYOA_KIND} probe: {planned.stdout}{planned.stderr}"]
    return []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check what one run of the composite action left behind.")
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--junit", required=True)
    parser.add_argument("--run-md", required=True)
    parser.add_argument("--coder-eval", required=True)
    args = parser.parse_args(argv)
    outputs = {"run-dir": args.run_dir, "junit-path": args.junit, "run-md-path": args.run_md}
    problems = output_problems(outputs)
    if not problems:
        run_dir = args.workdir / args.run_dir
        problems = [
            *junit_problems(args.workdir / args.junit),
            *([] if (args.workdir / args.run_md).is_file() else [f"{args.workdir / args.run_md} is missing"]),
            *run_problems(run_dir),
            *override_problems(run_dir),
            *byoa_problems(args.coder_eval),
        ]
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
