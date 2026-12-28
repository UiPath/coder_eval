#!/usr/bin/env python3
"""Refuse a file access of the agent ``pull-request-reviewer`` outside the reviews in progress.

The lock of a pull request, which ``tools/pr_review.py`` writes, names the report directory of its
review. A checkout or a report directory with no lock is refused.

A PreToolUse hook: exit 2 refuses the call and shows stderr to the agent. The agent's own command turns
each other failure into exit 2.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path


ANSWER = "StructuredOutput"
PATH_ARGUMENT = {"Read": "file_path", "Grep": "path", "Glob": "path"}
ESCAPING = re.compile(r"\.\.|(?:^|[{,])\s*[/~\\]")
REVIEW = re.compile(r"(?:pr-(?P<checkout>\d+)-worktree|code-review-[^/]*-pr-(?P<report>\d+))")


def in_progress(directory: str, temporary: Path) -> bool:
    found = REVIEW.fullmatch(directory)
    lock = temporary / f"pr-{found['checkout'] or found['report']}-lock" if found else None
    if found is None or lock is None or not lock.is_file():
        return False
    return bool(found["checkout"]) or lock.read_text(encoding="utf-8") == directory


def refusal(call: dict[str, object], project: Path) -> str | None:
    """Why the call is refused, or ``None``. A search with no path would search the user's checkout."""
    tool, arguments = call["tool_name"], call["tool_input"]
    if tool == ANSWER:
        return None
    if tool not in PATH_ARGUMENT or not isinstance(arguments, dict):
        return "this agent reads and searches files only"
    target = arguments.get(PATH_ARGUMENT[tool])
    pattern = str(arguments.get("pattern", "")) if tool == "Glob" else ""
    if not f"{target}{pattern}".isprintable():
        return "a path and a glob pattern hold printable characters only"
    if not isinstance(target, str) or target != target.strip() or not Path(target).is_absolute():
        return "give an absolute path in the checkout of the pull request"
    if any(part.strip() == ".." for part in re.split(r"[/\\]", target)):
        return "give a path with no .. in it"
    if ESCAPING.search(pattern):
        return "a glob pattern stays below its path"
    temporary = (project / "tmp").resolve()
    resolved = Path(target).resolve()
    if temporary not in resolved.parents or not in_progress(resolved.relative_to(temporary).parts[0], temporary):
        return "this file is not part of the review"
    return None


def main() -> int:
    reason = refusal(json.load(sys.stdin), Path(os.environ["CLAUDE_PROJECT_DIR"]))
    sys.stderr.write(reason or "")
    return 2 if reason else 0


if __name__ == "__main__":
    sys.exit(main())
