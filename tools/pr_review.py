"""The steps of ``/coder-eval-code-review pr:<N>`` that touch git and GitHub.

    uv run python -m tools.pr_review prepare <N> [--allow-fork]
    uv run python -m tools.pr_review post <N> <comment-file>
    uv run python -m tools.pr_review clean <N>

``prepare`` checks the pull request out in ``tmp/pr-<N>-worktree`` and prints the path of an
``args.json``, the arguments of the axes workflow. ``post`` redacts the comment and publishes it.
``clean`` removes the checkout. Each refusal is one line on stderr and exit 1.

Rationale: a pull request is untrusted, so no name or text of it reaches a shell, and the checkout
holds no symlink and no file that Claude Code loads as an instruction.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from coder_eval.pipeline.redact import REDACTED, Redactor


REPO = Path(__file__).resolve().parents[1]
STALE_AFTER_SECONDS = 3 * 3600
COMMENT_LIMIT = 65_536
"""The longest review body that GitHub accepts."""

RULE_PATHS = ("CLAUDE.md", ".claude/shared", "docs/design", "docs/adr", "tests/lint")
INSTRUCTION_FILES = frozenset({"claude.md", "claude.local.md", "agents.md"})
INSTRUCTION_DIRECTORY = ".claude"
PACKAGE_ROOTS = ("src/coder_eval", "harnesses", "vendors", "tools", "plugins")
CODEQL_CHECK = "Analyze"
PUBLISHED_SECRETS = re.compile(
    r"gh[pousr]_\w{20,}|xox[a-z]-[\w-]{10,}|(?<![A-Za-z0-9])sk-[\w-]{16,}"
    + r"|(?P<name>(?:AccountKey|SharedAccessKey|Password|Pwd|sig|X-Amz-Signature)[\"']?\s*)"
    + r"(?:(?P<sign>[=:]\s*)(?:\"[^\"\n]*\"|'[^'\n]*')|(?P<equals>=\s*)[^\s&;\"'`]+)",
    re.IGNORECASE,
)
"""Shapes that `Redactor` keeps in a local record and that a public comment must not hold."""

SHOWN_ALERTS = 40


class ReviewError(Exception):
    """The review cannot continue; the message says why."""


def _run(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    program = shutil.which(argv[0])
    if program is None:
        raise ReviewError(f"{argv[0]} is not on PATH")
    return subprocess.run([program, *argv[1:]], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, check=False)


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").strip()


def _checked(argv: Sequence[str], cwd: Path) -> bytes:
    done = _run(argv, cwd)
    if done.returncode:
        raise ReviewError(f"{' '.join(argv[:3])} failed: {_text(done.stderr)[-500:]}")
    return done.stdout


def _git(root: Path, *argv: str) -> str:
    return _text(_checked(["git", *argv], root))


def worktree_path(root: Path, number: int) -> Path:
    return root / "tmp" / f"pr-{number}-worktree"


def _head_ref(number: int) -> str:
    return f"refs/coder-eval-review/pr-{number}"


def clean(root: Path, number: int) -> None:
    """Remove the checkout of ``number`` and its private ref; nothing to remove is not an error."""
    worktree = worktree_path(root, number)
    if worktree.exists() and _run(["git", "worktree", "remove", "--force", str(worktree)], root).returncode:
        shutil.rmtree(worktree)
    _git(root, "update-ref", "-d", _head_ref(number))


def _refuse_running_review(root: Path, number: int) -> None:
    worktree = worktree_path(root, number)
    if not worktree.exists():
        return
    if time.time() - worktree.stat().st_mtime < STALE_AFTER_SECONDS:
        raise ReviewError(
            f"{worktree} exists: a review of #{number} can be in progress. If none is, run "
            + f"`python -m tools.pr_review clean {number}`"
        )
    clean(root, number)


def strip_instructions(worktree: Path) -> None:
    """Delete each file and directory that Claude Code loads by itself, in any letter case."""
    for parent, directories, files in os.walk(worktree):
        for name in [x for x in directories if x.casefold() == INSTRUCTION_DIRECTORY]:
            shutil.rmtree(Path(parent, name))
            directories.remove(name)
        for name in files:
            if name.casefold() in INSTRUCTION_FILES:
                Path(parent, name).unlink()


def _extract_rules(root: Path, base: str, rules: Path) -> None:
    archive = _checked(["git", "archive", "--format=tar", base, "--", *RULE_PATHS], root)
    rules.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(rules, filter="data")
    if not (rules / ".claude/shared/review-axes.md").is_file():
        raise ReviewError("the default branch has no .claude/shared/review-axes.md, so it has no review contract")


def _changed_files(worktree: Path, base: str) -> list[str]:
    diff = ["git", "diff", "--no-renames", "--name-only", "-z", f"{base}..HEAD"]
    names = [os.fsdecode(name) for name in _checked(diff, worktree).split(b"\0") if name]
    if not names:
        raise ReviewError("the pull request changes no file")
    for name in names:
        if not name.isprintable():
            raise ReviewError(f"a file name holds a control character: {name!r}")
    return names


def ci_checks(root: Path, number: int) -> tuple[list[str], bool]:
    """The summary lines of the pull request's checks, and whether its CodeQL analysis passed.

    ``gh`` exits non-zero for a failed or a pending check too, so only its output tells an error."""
    done = _run(["gh", "pr", "checks", str(number), "--json", "name,bucket"], root)
    try:
        checks: list[dict[str, str]] = json.loads(done.stdout)
    except ValueError:
        return [f"- CI: not run: {_text(done.stderr)[-200:] or 'gh gave no check'}"], False
    by_bucket: dict[str, list[str]] = {}
    for check in checks:
        by_bucket.setdefault(check["bucket"], []).append(" ".join(check["name"].split())[:100])
    labels = {"pass": "pass", "fail": "FAIL"}
    lines = [
        f"- CI → {labels.get(bucket, f'not run ({bucket})')}: {'; '.join(sorted(names))}"
        for bucket, names in sorted(by_bucket.items())
    ]
    analysed = any(name.startswith(CODEQL_CHECK) for name in by_bucket.get("pass", []))
    return lines or ["- CI: not run"], analysed


def codeql_alerts(root: Path, number: int, *, analysed: bool) -> str:
    """The open alerts; an empty list is a result only when the analysis of this commit passed."""
    if not analysed:
        return "CodeQL: not run: the analysis of this commit has not passed"
    query = ".[] | [.rule.id, .most_recent_instance.location.path, .most_recent_instance.location.start_line] | @tsv"
    api = ["gh", "api", "repos/{owner}/{repo}/code-scanning/alerts", "-X", "GET"]
    done = _run(
        [*api, "-f", "state=open", "-f", f"ref=refs/pull/{number}/merge", "--paginate", "--jq", query],
        root,
    )
    if done.returncode:
        return f"CodeQL: not run: {_text(done.stderr)[-200:]}"
    alerts = _text(done.stdout).splitlines()
    return "\n".join([f"CodeQL: {len(alerts)} open alert(s)", *alerts[:SHOWN_ALERTS]])


def complexity(worktree: Path, names: Sequence[str]) -> str:
    """The functions of grade D or worse in the changed Python files."""
    paths = [str(worktree / name) for name in names if name.endswith(".py") and (worktree / name).is_file()]
    if not paths:
        return "radon: no Python file changed"
    done = _run(["uvx", "radon", "cc", "-s", "-n", "D", *paths], worktree.parent)
    if done.returncode:
        return f"radon: not run: {_text(done.stderr)[-200:]}"
    return f"radon cc, grade D or worse:\n{_text(done.stdout) or 'none'}"


def _packages(root: Path) -> str:
    return ", ".join(
        f"{parent}/{child.name}"
        for parent in PACKAGE_ROOTS
        for child in sorted((root / parent).glob("*/"))
        if child.is_dir() and not child.name.startswith(("_", "."))
    )


def _workflow_args(root: Path, number: int, view: Mapping[str, Any], report: Path, stamp: datetime) -> dict[str, Any]:
    worktree, base_ref = worktree_path(root, number), f"refs/remotes/origin/{view['baseRefName']}"
    base = _git(root, "merge-base", base_ref, _head_ref(number))
    names = _changed_files(worktree, base)
    checks, analysed = ci_checks(root, number)
    alerts, functions = codeql_alerts(root, number, analysed=analysed), complexity(worktree, names)
    return {
        "repoRoot": str(worktree),
        "contractRoot": str(report / "rules"),
        "untrusted": True,
        "intent": f"{view['title']}\n\n{view['body']}".strip(),
        "scopeKind": "diff",
        "diffCommand": f"git diff {base}..HEAD",
        "files": [str(worktree / name) for name in names],
        "packages": _packages(root),
        "toolSummary": "\n".join([*checks, f"- {alerts.splitlines()[0]}"]),
        "signals": {"1": functions, "5": f"{functions}\n{alerts}", "3": alerts, "4": alerts, "6": alerts},
        "meta": {
            "timestamp": stamp.isoformat(timespec="seconds"),
            "sha": _git(worktree, "rev-parse", "HEAD"),
            "branch": f"pr-{number}",
        },
    }


def prepare(root: Path, number: int, *, allow_fork: bool) -> Path:
    """Check ``number`` out and return the path of its ``args.json``.

    A failure leaves no checkout. The rules of the review come from the default branch, so a pull
    request cannot loosen a rule, or name a base with loose rules, and then pass it.

    Raises:
        ReviewError: a fork without ``allow_fork``, a review in progress, or a failed step.
    """
    fields = "title,body,baseRefName,isCrossRepository"
    view = json.loads(_checked(["gh", "pr", "view", str(number), "--json", fields], root))
    if view["isCrossRepository"] and not allow_fork:
        raise ReviewError(
            f"#{number} comes from a fork, and the review agents have your shell and your credentials. "
            + "Read its diff first, then give --allow-fork"
        )
    _refuse_running_review(root, number)
    stamp = datetime.now(UTC)
    report = root / "tmp" / f"code-review-{stamp:%Y%m%dT%H%M%SZ}-pr-{number}"
    worktree = worktree_path(root, number)
    default = json.loads(_checked(["gh", "repo", "view", "--json", "defaultBranchRef"], root))["defaultBranchRef"][
        "name"
    ]
    branches = {view["baseRefName"], default}
    try:
        refspecs = [f"+refs/heads/{branch}:refs/remotes/origin/{branch}" for branch in sorted(branches)]
        _git(root, "fetch", "--quiet", "origin", *refspecs, f"+refs/pull/{number}/head:{_head_ref(number)}")
        inert = ["-c", "core.symlinks=false", "-c", f"core.hooksPath={os.devnull}"]
        _git(root, *inert, "worktree", "add", "--force", "--detach", str(worktree), _head_ref(number))
        strip_instructions(worktree)
        _extract_rules(root, f"refs/remotes/origin/{default}", report / "rules")
        arguments = _workflow_args(root, number, view, report, stamp)
        path = report / "args.json"
        path.write_text(json.dumps(arguments, indent=2), encoding="utf-8")
    except BaseException:
        clean(root, number)
        raise
    return path


def _without_value(found: re.Match[str]) -> str:
    return "".join(found[group] or "" for group in ("name", "sign", "equals")) + REDACTED


def public_comment(text: str, redactor: Redactor) -> str:
    """``text`` with no credential, and with no mention, image or HTML that GitHub acts on."""
    text = PUBLISHED_SECRETS.sub(_without_value, redactor.redact(text))
    for pattern, inert in ((r"@(?=[A-Za-z0-9])", "@\u200b"), (r"!\[", "!\u200b["), (r"<(?=[A-Za-z/!?])", "<\u200b")):
        text = re.sub(pattern, inert, text)
    if len(text) > COMMENT_LIMIT:
        raise ReviewError(f"the comment has {len(text)} characters; GitHub accepts {COMMENT_LIMIT}")
    return text


def post(root: Path, number: int, comment: Path, environ: Mapping[str, str]) -> None:
    """Publish ``comment`` as a review comment, never as an approval or a request for changes."""
    known = {name: value for name, value in dotenv_values(root / ".env").items() if value}
    texts = [Redactor.from_environ(source) for source in (known, environ)]
    token = _text(_run(["gh", "auth", "token"], root).stdout)
    redactor = Redactor(frozenset({token} - {""}).union(*(source.values for source in texts)))
    public = comment.with_name("posted-comment.md")
    public.write_text(public_comment(comment.read_text(encoding="utf-8"), redactor), encoding="utf-8")
    _checked(["gh", "pr", "review", str(number), "--comment", "--body-file", str(public)], root)


def _number(text: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,8}", text):
        raise argparse.ArgumentTypeError("the pull request is a number")
    return int(text)


def main(argv: Sequence[str] | None = None, root: Path = REPO) -> int:
    parser = argparse.ArgumentParser(description="Check out, publish and clean up a pull request review.")
    steps = parser.add_subparsers(dest="step", required=True)
    for step in ("prepare", "post", "clean"):
        steps.add_parser(step).add_argument("number", type=_number)
    steps.choices["prepare"].add_argument("--allow-fork", action="store_true")
    steps.choices["post"].add_argument("comment", type=Path)
    options = parser.parse_args(argv)
    try:
        if options.step == "prepare":
            print(prepare(root, options.number, allow_fork=options.allow_fork))
        elif options.step == "post":
            post(root, options.number, options.comment, os.environ)
        else:
            clean(root, options.number)
    except ReviewError as error:
        print(f"pr_review: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
