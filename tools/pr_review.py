"""The steps of ``/coder-eval-code-review pr:<N>`` that touch git and GitHub.

    uv run python -m tools.pr_review prepare <N> [--allow-fork[=<sha>]]
    uv run python -m tools.pr_review report <N> <directory> <workflow-output>
    uv run python -m tools.pr_review post <N> <comment-file>
    uv run python -m tools.pr_review clean <N> (--review <directory> | --force)

``prepare`` checks the pull request out in ``tmp/pr-<N>-worktree`` and prints the path of an
``args.json``, the arguments of the axes workflow. ``report`` writes the report files that the
workflow returned to <directory>, the directory of ``args.json``. ``post`` redacts the comment and publishes it.
``clean`` removes the checkout of the review that wrote <directory>. A refusal is a message on stderr
and a non-zero exit.

Rationale: a pull request is untrusted, so no name or text of it reaches a shell, and the checkout
holds no symlink and no file that Claude Code loads as an instruction. The review agents have no
shell, so ``prepare`` writes what they need from git and GitHub to files. The session that calls this
script has a shell, so of the pull request and the agents it gets only counts and file names (`FILE_NAME`).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import signal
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
from coder_eval.schema.inputs.credentials import CREDENTIAL_SUFFIXES
from coder_eval_adapter.spawn import TASKKILL_TIMEOUT_SECONDS, taskkill_argv


REPO = Path(__file__).resolve().parents[1]
STALE_AFTER_SECONDS = 3 * 3600
COMMAND_SECONDS = 180
TIMED_OUT = 124
ANY_COMMIT = "any"
COMMENT_LIMIT = 65_536
"""The longest review body that GitHub accepts."""

RULE_PATHS = (
    *("CLAUDE.md", ".claude/shared", "docs/design", "docs/adr", "tests/lint"),
    *("pyproject.toml", "Makefile", "conftest.py", ".github/workflows"),
)
INSTRUCTION_FILES = frozenset({"claude.md", "claude.local.md", "agents.md"})
INSTRUCTION_DIRECTORY = ".claude"
HISTORY_LIMIT = 100_000
PACKAGE_ROOTS = ("src", "src/coder_eval", "harnesses", "vendors", "tools", "plugins")
CODEQL_CHECK = "Analyze"
CHECK_RESULTS = {
    "pass": "pass",
    "fail": "FAIL",
    **{bucket: f"not run ({bucket})" for bucket in ("cancel", "pending", "skipping")},
}
FILE_NAME = re.compile(r"[\w./@+=,()\[\]{}$#%~&'-]{1,250}", re.ASCII)
"""The calling session reads the names, so one has no space and no line break. Words that a hyphen joins still pass."""
REPORT_FILE = re.compile(r"\d\d-[a-z-]+\.md|results\.json")
_QUOTED = r"\\*(?:\"(?:\\.|\"\"|[^\"\\\n])*(?:\"|\\?$)|'(?:\\.|''|[^'\\\n])*(?:'|\\?$))"
_FIELD = r"[\w.-]{0,64}(?:AccountKey|SharedAccessKey|Password|Passwd|Pwd|sig|X-Amz-Signature)"
_SUFFIXED = rf"[\w.-]{{0,64}}[_-](?:{'|'.join(suffix.removeprefix('_') for suffix in CREDENTIAL_SUFFIXES)})"
_LONG_WITH_DIGIT = r"(?=[^\s&;\"'`,)]{0,200}\d)[^\s&;\"'`,)]{8,}"
PUBLISHED_SECRETS = re.compile(
    r"(?<![A-Za-z0-9])sk-[\w-]{16,}"
    + r"|(?P<bearer>\bBearer\s+)[\w.~+/=-]{16,}"
    + rf"|(?P<quoted>\b(?:{_FIELD}|{_SUFFIXED})\\*[\"']?\s*[=:]\s*){_QUOTED}"
    + rf"|(?P<field>\b{_FIELD}\s*=\s*)[^\s&;\"'`]+"
    + rf"|(?P<long>\b(?:{_FIELD}|{_SUFFIXED})\\*[\"']?\s*[=:]\s*){_LONG_WITH_DIGIT}",
    re.IGNORECASE | re.MULTILINE,
)
"""Shapes that `Redactor` keeps in a local record and that a public comment must not hold."""

SHOWN_ALERTS = 40
SEVERITIES = ("critical", "high", "medium", "low")
LIVE_MARKUP = re.compile(
    r"@(?=[a-z0-9])|!(?=\[)|<(?=[a-z/!?])|\](?=[(\[:])|(?:https?|ftp)(?=://)|www(?=\.)", re.IGNORECASE
)
"""What makes GitHub act on a text. A zero-width space goes after each match, so the reader sees no change."""


class ReviewError(Exception):
    """The review cannot continue; the message says why."""


def _kill_tree(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        with contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(
                taskkill_argv(process.pid),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=TASKKILL_TIMEOUT_SECONDS,
            )
        process.kill()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)


def _run(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    program = shutil.which(argv[0])
    if program is None:
        raise ReviewError(f"{argv[0]} is not on PATH")
    with subprocess.Popen(
        [program, *argv[1:]],
        cwd=cwd,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=COMMAND_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            return subprocess.CompletedProcess(argv, TIMED_OUT, b"", f"no answer in {COMMAND_SECONDS} s".encode())
        except BaseException:
            _kill_tree(process)
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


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


def _lock_path(root: Path, number: int) -> Path:
    return root / "tmp" / f"pr-{number}-lock"


def _takeover_path(root: Path, number: int) -> Path:
    return root / "tmp" / f"pr-{number}-lock-takeover"


def _remove_checkout(root: Path, number: int) -> None:
    worktree = worktree_path(root, number)
    removal = ["git", "worktree", "remove", "--force", "--force", str(worktree)]
    try:
        if worktree.exists() and _run(removal, root).returncode:
            shutil.rmtree(worktree)
    finally:
        _git(root, "update-ref", "-d", _head_ref(number))


def _release(root: Path, number: int) -> None:
    """Remove the checkout, the private ref and the lock; a step that fails does not stop the next one."""
    try:
        _remove_checkout(root, number)
    finally:
        _lock_path(root, number).unlink(missing_ok=True)


def clean(root: Path, number: int, *, review: Path | None) -> None:
    """End ``review``, the report directory of `prepare`; ``None`` ends the review of any owner.

    Raises:
        ReviewError: another review holds the lock, or a step failed.
    """
    lock = _lock_path(root, number)
    if review is not None:
        if not lock.exists():
            return
        if lock.read_text(encoding="utf-8") != review.name:
            raise ReviewError(f"another review of #{number} is in progress, so its checkout stays")
    else:
        _takeover_path(root, number).unlink(missing_ok=True)
    _release(root, number)


def _is_stale(lock: Path) -> bool:
    return time.time() - lock.stat().st_mtime >= STALE_AFTER_SECONDS


def _create(path: Path, text: str) -> None:
    with path.open("x", encoding="utf-8") as file:
        file.write(text)


def _claim(root: Path, number: int, owner: str) -> None:
    """Take the lock of ``number`` for ``owner``, or refuse while another review holds one that is not stale.

    The staleness is read again under a second lock, so of two takeovers one cannot remove the
    lock that the other just made."""
    lock = _lock_path(root, number)
    lock.parent.mkdir(exist_ok=True)
    try:
        if lock.exists() and _is_stale(lock):
            takeover = _takeover_path(root, number)
            _create(takeover, owner)
            try:
                if _is_stale(lock):
                    lock.unlink()
            finally:
                takeover.unlink()
        _create(lock, owner)
    except (FileExistsError, FileNotFoundError):
        raise ReviewError(
            f"a review of #{number} can be in progress. If none is, run "
            + f"`uv run python -m tools.pr_review clean {number} --force`"
        ) from None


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


def _changed_files(root: Path, base: str, head: str) -> list[str]:
    diff = ["git", "diff", "--no-renames", "--name-only", "-z", f"{base}..{head}"]
    names = [os.fsdecode(name) for name in _checked(diff, root).split(b"\0") if name]
    if not names:
        raise ReviewError("the pull request changes no file")
    refused = sum(not FILE_NAME.fullmatch(name) for name in names)
    if refused:
        raise ReviewError(
            f"{refused} changed file(s) have a name that is too long, or that holds a space, a control character "
            + "or a character outside ASCII; review this pull request by hand"
        )
    return names


def ci_checks(root: Path, number: int) -> tuple[str, str, bool]:
    """The count of the pull request's checks by result, their names, and whether its CodeQL analysis passed.

    ``gh`` exits non-zero for a failed or a pending check too, so only its output tells an error."""
    done = _run(["gh", "pr", "checks", str(number), "--json", "name,bucket"], root)
    try:
        checks: list[dict[str, str]] = json.loads(done.stdout)
    except ValueError:
        return "CI: not run", f"CI: not run: {_text(done.stderr)[-200:] or 'gh gave no check'}", False
    by_bucket: dict[str, list[str]] = {}
    for check in checks:
        result = CHECK_RESULTS.get(check["bucket"], "not run")
        by_bucket.setdefault(result, []).append(" ".join(check["name"].split())[:100])
    counts = ", ".join(f"{len(names)} {result}" for result, names in sorted(by_bucket.items()))
    lines = [f"CI → {result}: {'; '.join(sorted(names))}" for result, names in sorted(by_bucket.items())]
    analyses = {bucket for bucket, names in by_bucket.items() if any(x.startswith(CODEQL_CHECK) for x in names)}
    return f"CI: {counts or 'not run'}", "\n".join(lines), analyses == {"pass"}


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
        if child.is_dir() and not child.name.startswith(("_", ".")) and FILE_NAME.fullmatch(child.name)
    )


def _is_instruction(name: str) -> bool:
    *directories, file = name.casefold().split("/")
    return INSTRUCTION_DIRECTORY in directories or file in INSTRUCTION_FILES


def _write_signals(root: Path, number: int, names: Sequence[str], report: Path) -> dict[str, Any]:
    """Write the results of the automated checks, and return the counts and the file for each axis."""
    counts, checks, analysed = ci_checks(root, number)
    alerts = codeql_alerts(root, number, analysed=analysed)
    texts = {"checks": checks, "codeql": alerts, "radon": complexity(worktree_path(root, number), names)}
    for name, text in texts.items():
        (report / f"{name}.txt").write_text(text, encoding="utf-8")
    codeql, radon = f"Read {report / 'codeql.txt'}.", f"Read {report / 'radon.txt'}."
    analysis = alerts.splitlines()[0] if re.match(r"CodeQL: \d", alerts) else "CodeQL: not run"
    return {
        "toolSummary": f"- {counts}\n- {analysis}",
        "signals": {"1": radon, "5": f"{radon} {codeql}", "3": codeql, "4": codeql, "6": codeql},
    }


def _write_change(worktree: Path, base: str, names: Sequence[str], report: Path) -> dict[str, str]:
    """Write the diff, the fix commits before the change, and the changed instruction files, which
    the checkout does not hold. A numbered name keeps Claude Code from loading one, and keeps one from
    replacing another; ``index.txt`` gives the path of each. ``--text`` shows a file that the change
    marks as binary, and no NUL byte is left that hides the diff from a search."""
    diff, history, removed = report / "change.diff", report / "fix-commits.txt", report / "removed-files"
    show = ["git", "diff", "--text", "--no-renames", "--no-ext-diff", "--no-textconv", f"{base}..HEAD"]
    diff.write_bytes(_checked(show, worktree).replace(b"\0", b"?"))
    commits = ["git", "log", "-200", "--no-merges", "-E", "--grep=^fix", "--format==== %h %s%n%b", base]
    history.write_bytes(_checked(commits, worktree)[:HISTORY_LIMIT])
    removed.mkdir()
    index: list[str] = []
    for number, name in enumerate(filter(_is_instruction, names)):
        shown = _run(["git", "show", f"HEAD:{name}"], worktree)
        index.append(f"{number:04d}.txt: {name}" if shown.returncode == 0 else f"no copy, see the diff: {name}")
        if shown.returncode == 0:
            (removed / f"{number:04d}.txt").write_bytes(shown.stdout.replace(b"\0", b"?"))
    (removed / "index.txt").write_text("\n".join(index), encoding="utf-8")
    return {"diffFile": str(diff), "historyFile": str(history), "removedFiles": str(removed)}


def _workflow_args(
    root: Path, number: int, view: Mapping[str, Any], report: Path, base: str, names: Sequence[str]
) -> dict[str, Any]:
    worktree = worktree_path(root, number)
    claim = report / "author-claim.md"
    claim.write_text(f"{view['title']}\n\n{view['body']}".strip(), encoding="utf-8")
    change = _write_change(worktree, base, names, report)
    return {
        **_write_signals(root, number, names, report),
        "repoRoot": str(worktree),
        "scope": f"Pull request #{number}",
        "scopeKind": "diff",
        "files": [str(worktree / name) for name in names],
        "packages": _packages(worktree),
        "pullRequest": {
            **change,
            "rulesRoot": str(report / "rules"),
            "rulePaths": list(RULE_PATHS),
            "claimFile": str(claim),
            "checksFile": str(report / "checks.txt"),
        },
        "meta": {
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "sha": _git(worktree, "rev-parse", "HEAD"),
            "branch": f"pr-{number}",
        },
    }


def _outside_text(view: Mapping[str, Any]) -> str | None:
    if view["isCrossRepository"]:
        return "comes from a fork"
    return "comes from a bot, and its text can quote outsiders" if view["author"].get("is_bot") else None


def _require_consent(number: int, view: Mapping[str, Any], consent: str | None) -> None:
    outside, head = _outside_text(view), view["headRefOid"]
    if outside and consent is None:
        raise ReviewError(
            f"#{number} {outside}, so its text can try to steer the review. "
            + f"Read its diff first, then give --allow-fork={head}"
        )
    if consent not in (None, ANY_COMMIT, head):
        raise ReviewError(f"#{number} is now at {head}, not at the commit that you allowed")


def prepare(root: Path, number: int, *, consent: str | None) -> Path:
    """Check ``number`` out and return the path of its ``args.json``.

    A failure leaves no checkout. The rules of the review come from the default branch, so a pull
    request cannot loosen a rule, or name a base with loose rules, and then pass it.

    Raises:
        ReviewError: a fork or a bot without ``consent`` (a commit, or `ANY_COMMIT`),
            a review in progress, a head that moved, or a failed step.
    """
    fields = "title,body,baseRefName,isCrossRepository,headRefOid,author"
    view = json.loads(_checked(["gh", "pr", "view", str(number), "--json", fields], root))
    _require_consent(number, view, consent)
    report = root / "tmp" / f"code-review-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-pr-{number}"
    worktree = worktree_path(root, number)
    repository = json.loads(_checked(["gh", "repo", "view", "--json", "defaultBranchRef"], root))
    default = repository["defaultBranchRef"]["name"]
    branches = {view["baseRefName"], default}
    _claim(root, number, report.name)
    try:
        _remove_checkout(root, number)
        refspecs = [f"+refs/heads/{branch}:refs/remotes/origin/{branch}" for branch in sorted(branches)]
        _git(root, "fetch", "--quiet", "origin", *refspecs, f"+refs/pull/{number}/head:{_head_ref(number)}")
        if _git(root, "rev-parse", _head_ref(number)) != view["headRefOid"]:
            raise ReviewError(f"#{number} changed during the checkout, or origin is another repository; try again")
        base = _git(root, "merge-base", f"refs/remotes/origin/{view['baseRefName']}", _head_ref(number))
        names = _changed_files(root, base, _head_ref(number))
        inert = ["-c", "core.symlinks=false", "-c", f"core.hooksPath={os.devnull}"]
        _git(root, *inert, "worktree", "add", "--force", "--detach", str(worktree), _head_ref(number))
        strip_instructions(worktree)
        _extract_rules(root, f"refs/remotes/origin/{default}", report / "rules")
        arguments = _workflow_args(root, number, view, report, base, names)
        path = report / "args.json"
        path.write_text(json.dumps(arguments, indent=2), encoding="utf-8")
    except BaseException as error:
        try:
            _release(root, number)
        except (ReviewError, OSError) as failure:
            error.add_note(f"the cleanup failed too: {failure}")
        raise
    return path


def write_report(number: int, report: Path, output: Path) -> str:
    """Write the files that the workflow returned in ``output`` to ``report``, and return their counts.

    Raises:
        ReviewError: ``report`` is not the directory of a review of ``number``, or ``output`` has no report.
    """
    if not report.name.endswith(f"-pr-{number}") or not (report / "args.json").is_file():
        raise ReviewError(f"{report} is not the report directory of a review of #{number}")
    try:
        answer = json.loads(output.read_text(encoding="utf-8"))
        result = answer.get("result", answer)
        result = json.loads(result) if isinstance(result, str) else result
        files = {name: bytes.fromhex(text) for name, text in result["report"].items()}
        counts = [f"{result['commentTotals'][severity]:d} {severity}" for severity in SEVERITIES]
    except (ValueError, KeyError, AttributeError, TypeError):
        raise ReviewError("the workflow gave no report") from None
    if not all(REPORT_FILE.fullmatch(name) for name in files):
        raise ReviewError("the workflow named a file that is not a report file")
    for name, text in files.items():
        (report / name).write_bytes(text)
    return f"{len(files)} files in {report}: {', '.join(counts)}"


def _without_value(found: re.Match[str]) -> str:
    return "".join(kept for kept in found.groupdict().values() if kept) + REDACTED


def public_comment(text: str, redactor: Redactor) -> str:
    """``text`` with no credential, and with no mention, link, image or HTML that GitHub acts on."""
    text = PUBLISHED_SECRETS.sub(_without_value, redactor.redact(text))
    text = LIVE_MARKUP.sub("\\g<0>\u200b", text)
    if len(text) > COMMENT_LIMIT:
        raise ReviewError(f"the comment has {len(text)} characters; GitHub accepts {COMMENT_LIMIT}")
    return text


def _env_files(root: Path) -> list[Path]:
    """The ``.env`` of this checkout and of the main checkout, which a linked worktree does not have."""
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return [root / ".env", common.parent / ".env"]


def _redactor(root: Path, environ: Mapping[str, str]) -> Redactor:
    values = {_text(_checked(["gh", "auth", "token"], root))}
    for source in (environ, *(dotenv_values(path) for path in _env_files(root))):
        values |= Redactor.from_environ({name: value for name, value in source.items() if value}).values
    return Redactor(frozenset(values - {""}))


def post(root: Path, number: int, comment: Path, environ: Mapping[str, str]) -> None:
    """Publish ``comment`` as a review comment on the commit that ``args.json`` beside it names.

    It is never an approval or a request for changes.

    Raises:
        ReviewError: the pull request moved since ``prepare``, or a step failed.
    """
    reviewed = json.loads(comment.with_name("args.json").read_text(encoding="utf-8"))["meta"]["sha"]
    public = comment.with_name("posted-comment.md")
    text = public_comment(comment.read_text(encoding="utf-8"), _redactor(root, environ))
    public.write_text(text, encoding="utf-8")
    view = json.loads(_checked(["gh", "pr", "view", str(number), "--json", "headRefOid"], root))
    if view["headRefOid"] != reviewed:
        raise ReviewError(f"#{number} moved to {view['headRefOid']} after the review of {reviewed}: review it again")
    reviews = ["gh", "api", f"repos/{{owner}}/{{repo}}/pulls/{number}/reviews", "-X", "POST", "-f", "event=COMMENT"]
    _checked([*reviews, "-f", f"commit_id={reviewed}", "-F", f"body=@{public}"], root)


def _number(text: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,8}", text):
        raise argparse.ArgumentTypeError("the pull request is a number")
    return int(text)


def _commit(text: str) -> str:
    if text != ANY_COMMIT and not re.fullmatch(r"[0-9a-f]{40}", text):
        raise argparse.ArgumentTypeError("the allowed commit is the full SHA, 40 hexadecimal digits")
    return text


def _stop(_signal: int, _frame: object) -> None:
    raise SystemExit(143)


def main(argv: Sequence[str] | None = None, root: Path = REPO) -> int:
    parser = argparse.ArgumentParser(description="Check out, publish and clean up a pull request review.")
    steps = parser.add_subparsers(dest="step", required=True)
    for step in ("prepare", "report", "post", "clean"):
        steps.add_parser(step).add_argument("number", type=_number)
    steps.choices["prepare"].add_argument("--allow-fork", nargs="?", const=ANY_COMMIT, type=_commit, metavar="SHA")
    steps.choices["report"].add_argument("directory", type=Path)
    steps.choices["report"].add_argument("output", type=Path, help="the output file of the workflow")
    steps.choices["post"].add_argument("comment", type=Path)
    owner = steps.choices["clean"].add_mutually_exclusive_group(required=True)
    owner.add_argument("--review", type=Path, metavar="DIRECTORY", help="the directory of its args.json")
    owner.add_argument("--force", action="store_true", help="end the review of any owner")
    options = parser.parse_args(argv)
    try:
        if options.step == "prepare":
            print(prepare(root, options.number, consent=options.allow_fork))
        elif options.step == "report":
            print(write_report(options.number, options.directory, options.output))
        elif options.step == "post":
            post(root, options.number, options.comment, os.environ)
        else:
            clean(root, options.number, review=options.review)
    except (ReviewError, OSError) as error:
        print("; ".join([f"pr_review: {error}", *getattr(error, "__notes__", [])]), file=sys.stderr)
        return 1
    return 0


def run() -> int:
    """`main` for a process of its own: a SIGTERM stops the running command and cleans up."""
    signal.signal(signal.SIGTERM, _stop)
    return main()


if __name__ == "__main__":
    sys.exit(run())
