"""The CI checklist over every workflow: pinned actions, least permissions, no event data in a
shell, and no secret in a job that a fork's pull request, or a comment on it, reaches.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.makefile import MAKEFILE, prerequisites, recipe


REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.yml"))
PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
LOCAL_ACTION = "./"
UNTRUSTED_IN_SHELL = re.compile(r"\$\{\{\s*(?:github\.(?:event|head_ref)|inputs\.)")
"""An expression whose text a pull request or a dispatcher controls."""
FORK_GUARD = "github.event.pull_request.head.repo.full_name == github.repository"
OWN_TOKEN = re.compile(r"secrets\.GITHUB_TOKEN")
ANY_SECRET = re.compile(r"secrets\.[A-Za-z_]+")
NOT_A_CREDENTIAL_NAMES = ("SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS",)
NOT_A_CREDENTIAL = tuple(f"secrets.{name}" for name in NOT_A_CREDENTIAL_NAMES)
"""Secrets that hold no credential: a package-age exclusion list for the `uipath-*` pool. A fork's
pull request gets the `||` literal beside it."""
PUBLISH_WORKFLOW, PUBLISH_JOB = "release.yml", "publish"
CHECK_RELEASE_JOB = "check-release"
CHECK_DIST_JOB = "check-dist"
PYPI_PUBLISH = "pypa/gh-action-pypi-publish@"
ROOT_MOVE = "mv dist/coder_eval-*.whl dist/coder_eval-*.tar.gz dist-root/"
IMAGES_WORKFLOW = "images.yml"
IMAGE_PUSH = "docker/build-push-action@"
PULL_REQUEST_TRIGGER = re.compile(r"^\s*(?:#\s*)?(?:pull_request\s*:|on\s*:.*\bpull_request\b)", re.MULTILINE)
"""A `pull_request` trigger, as a key or in a list, live or commented out until the repository is pushed."""
PRIVILEGED_TRIGGER = re.compile(r"^\s*(?:#\s*)?(?:pull_request_target|workflow_run)\s*:", re.MULTILINE)
"""The triggers that run a fork's change with the base repository's secrets."""


NPM_INSTALL = re.compile(r"\bnpm (?:install|i|ci)\b[^\n]*")
"""An npm install line. Without `-g` or `--prefix`, npm installs into the nearest ancestor that
holds a `package.json`, which may be outside the job's directory."""


EXTRA = re.compile(r"--extra[ =]([A-Za-z0-9_-]+)")
"""An extra that `uv sync` or `uv run` installs. An undeclared one fails only the CI install."""

ROPC_REQUEST = "grant_type=password"
REFRESH_SCOPE = re.compile(r"\boffline_access\b")
"""UiPath Identity gives a password grant no refresh token, and refuses one that asks for it
(`invalid_scope`)."""


def _load(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), path
    return document


def _jobs(path: Path) -> dict[str, dict[str, Any]]:
    return _load(path)["jobs"]


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return job.get("steps", [])


def _credential_secrets(text: str) -> list[str]:
    return [
        secret
        for secret in ANY_SECRET.findall(text)
        if not OWN_TOKEN.fullmatch(secret) and secret not in NOT_A_CREDENTIAL
    ]


def _job_secrets(document: dict[str, Any], job: dict[str, Any]) -> list[str]:
    """The credential secrets a job reads: its own, the workflow's `env:`, and `secrets: inherit`."""
    body = yaml.safe_dump(document.get("env") or {}) + yaml.safe_dump(job)
    if job.get("secrets") == "inherit":
        body += " secrets.INHERITED"
    return _credential_secrets(body)


def _grants(permissions: object, scope: str) -> bool:
    """Whether a `permissions:` value gives ``scope`` write, `write-all` included."""
    return permissions == "write-all" or (isinstance(permissions, dict) and permissions.get(scope) == "write")


def test_there_are_workflows() -> None:
    assert {path.name for path in WORKFLOWS} >= {
        "release.yml",
        "live.yml",
        "live-suite.yml",
        "pr-checks.yml",
        IMAGES_WORKFLOW,
    }


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_action_is_pinned_by_a_full_sha(path: Path) -> None:
    jobs = _jobs(path).values()
    uses = [step["uses"] for job in jobs for step in _steps(job) if "uses" in step]
    uses += [job["uses"] for job in jobs if "uses" in job]
    loose = [ref for ref in uses if not ref.startswith(LOCAL_ACTION) and not PINNED.match(ref)]
    assert loose == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_shell_step_interpolates_event_data(path: Path) -> None:
    """An event field is attacker-controlled text; it reaches a shell only through `env:`."""
    runs = [step["run"] for job in _jobs(path).values() for step in _steps(job) if "run" in step]
    assert [run for run in runs if UNTRUSTED_IN_SHELL.search(run)] == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_runs_a_fork_with_the_base_secrets(path: Path) -> None:
    assert not PRIVILEGED_TRIGGER.search(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_the_default_permissions_grant_no_write(path: Path) -> None:
    """`{}` or a mapping whose every scope is `read`; a string such as `read-all` is refused."""
    permissions = _load(path).get("permissions")
    assert isinstance(permissions, dict), f"{path.name}: permissions is {permissions!r}"
    assert all(value == "read" for value in permissions.values()), f"{path.name}: permissions is {permissions!r}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_npm_install_names_where_it_installs(path: Path) -> None:
    runs = [step["run"] for job in _jobs(path).values() for step in _steps(job) if "run" in step]
    lines = [line for run in runs for line in NPM_INSTALL.findall(run)]
    assert [line for line in lines if not re.search(r"\s(?:-g|--global|--prefix)\b", line)] == []


@pytest.mark.parametrize("path", [*WORKFLOWS, REPO / "Makefile"], ids=lambda path: path.name)
def test_every_extra_an_install_names_is_declared(path: Path) -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    declared = set(pyproject["project"]["optional-dependencies"])
    assert set(EXTRA.findall(path.read_text(encoding="utf-8"))) <= declared


def test_the_extra_rule_notices_an_undeclared_extra(tmp_path: Path) -> None:
    stale = tmp_path / "stale.yml"
    stale.write_text("jobs:\n  j:\n    steps:\n      - run: uv sync --frozen --extra dev --extra spike\n")
    with pytest.raises(AssertionError):
        test_every_extra_an_install_names_is_declared(stale)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_password_grant_asks_for_a_refresh_token(path: Path) -> None:
    runs = [step["run"] for job in _jobs(path).values() for step in _steps(job) if "run" in step]
    assert [run for run in runs if ROPC_REQUEST in run and REFRESH_SCOPE.search(run)] == []


def test_the_refresh_rule_notices_a_password_grant_with_offline_access(tmp_path: Path) -> None:
    asking = tmp_path / "ropc.yml"
    asking.write_text(
        'jobs:\n  j:\n    steps:\n      - run: |\n          SCOPES="openid offline_access"\n'
        '          body="grant_type=password&scope=$SCOPES"\n'
    )
    with pytest.raises(AssertionError):
        test_no_password_grant_asks_for_a_refresh_token(asking)


def test_the_npm_rule_notices_an_install_with_no_place(tmp_path: Path) -> None:
    unsafe = tmp_path / "npm.yml"
    unsafe.write_text("on: push\npermissions: {}\njobs:\n  j:\n    steps:\n      - run: npm install left-pad\n")
    with pytest.raises(AssertionError):
        test_every_npm_install_names_where_it_installs(unsafe)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_only_the_publish_job_mints_an_oidc_token(path: Path) -> None:
    minting = [name for name, job in _jobs(path).items() if _grants(job.get("permissions"), "id-token")]
    assert minting == ([PUBLISH_JOB] if path.name == PUBLISH_WORKFLOW else [])


def test_the_release_builds_only_the_released_distributions() -> None:
    """The build job builds by name through `tools.build_release` (ADR 0002#internal-packages-never-released)."""
    jobs = _jobs(REPO / ".github" / "workflows" / PUBLISH_WORKFLOW)
    assert any("python -m tools.build_release dist/" in step.get("run", "") for step in _steps(jobs["build"]))


def test_the_root_distribution_publishes_last() -> None:
    """The members go up first, so the index never holds a root without its siblings (ADR 0002#release-tag)."""
    steps = _steps(_jobs(REPO / ".github" / "workflows" / PUBLISH_WORKFLOW)[PUBLISH_JOB])
    uploads = [index for index, step in enumerate(steps) if step.get("uses", "").startswith(PYPI_PUBLISH)]
    assert [steps[index]["with"]["packages-dir"] for index in uploads] == ["dist/", "dist-root/"]
    moves = [index for index, step in enumerate(steps) if ROOT_MOVE in step.get("run", "")]
    assert moves
    assert moves[0] < uploads[0]
    assert steps[uploads[0]]["with"].get("skip-existing") is True
    assert "skip-existing" not in steps[uploads[1]]["with"]


def test_the_release_is_installed_from_the_index_before_the_github_release() -> None:
    """A tag gets its GitHub release only after a fresh install of it from PyPI reports its version."""
    jobs = _jobs(REPO / ".github" / "workflows" / PUBLISH_WORKFLOW)
    assert CHECK_RELEASE_JOB in jobs
    check = jobs[CHECK_RELEASE_JOB]
    assert isinstance(check["needs"], list)
    assert {"build", PUBLISH_JOB} <= set(check["needs"])
    assert "permissions" not in check
    assert check["env"]["VERSION"] == "${{ needs.build.outputs.version }}"
    runs = "\n".join(step.get("run", "") for step in _steps(check))
    assert '"coder-eval[all]==$VERSION"' in runs
    assert re.search(r'pip install\b[^\n]*"coder-eval==\$VERSION"', runs)
    assert runs.count('test "$got" = "coder-eval $VERSION"') == 2
    assert isinstance(jobs["github-release"]["needs"], list)
    assert CHECK_RELEASE_JOB in jobs["github-release"]["needs"]


def test_the_release_installs_its_wheels_before_the_upload() -> None:
    """The upload cannot be undone, so a fresh venv installs the built wheels and runs the CLI first."""
    jobs = _jobs(REPO / ".github" / "workflows" / PUBLISH_WORKFLOW)
    assert CHECK_DIST_JOB in jobs
    check = jobs[CHECK_DIST_JOB]
    assert check["needs"] == ["build"]
    assert "permissions" not in check
    assert check["env"]["VERSION"] == "${{ needs.build.outputs.version }}"
    runs = "\n".join(step.get("run", "") for step in _steps(check))
    assert re.search(r"uv pip install\b[^\n]*\sdist/\*\.whl$", runs, re.MULTILINE)
    assert 'test "$got" = "coder-eval $VERSION"' in runs
    assert "coder-eval plan tasks/agentless_smoke_test.yaml" in runs
    assert isinstance(jobs[PUBLISH_JOB]["needs"], list)
    assert CHECK_DIST_JOB in jobs[PUBLISH_JOB]["needs"]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_builds_every_member(path: Path) -> None:
    """`--all-packages` would also build each internal package for PyPI."""
    runs = [step.get("run", "") for job in _jobs(path).values() for step in _steps(job)]
    assert [run for run in runs if "--all-packages" in run] == []


def test_only_a_tag_builds_a_release() -> None:
    """A dispatch on a branch named like a tag builds nothing, so no branch's wheels reach PyPI."""
    build = _jobs(REPO / ".github" / "workflows" / PUBLISH_WORKFLOW)["build"]
    assert build["if"] == "github.ref_type == 'tag' && startsWith(github.ref_name, 'v')"


def _image_pushers(paths: list[Path]) -> list[str]:
    """Each workflow other than `images.yml` with a step that pushes an image."""
    return [
        path.name
        for path in paths
        if path.name != IMAGES_WORKFLOW
        and any(step.get("uses", "").startswith(IMAGE_PUSH) for job in _jobs(path).values() for step in _steps(job))
    ]


def test_every_image_push_goes_through_the_images_workflow() -> None:
    """`images.yml` holds the image names and tags, once."""
    workflows = REPO / ".github" / "workflows"
    assert _jobs(workflows / PUBLISH_WORKFLOW)["images"]["uses"] == f"./.github/workflows/{IMAGES_WORKFLOW}"
    assert set(_jobs(workflows / PUBLISH_WORKFLOW)["images"]["with"]) == {"version"}
    assert _image_pushers(WORKFLOWS) == []
    pushes = [step for job in _jobs(workflows / IMAGES_WORKFLOW).values() for step in _steps(job)]
    assert [step for step in pushes if step.get("uses", "").startswith(IMAGE_PUSH)]


def test_every_release_moves_latest() -> None:
    """No caller but `workflow_call` reaches `images.yml`, and each image gets its version and `latest`."""
    images = _load(REPO / ".github" / "workflows" / IMAGES_WORKFLOW)
    assert set(images[True]) == {"workflow_call"}
    (names,) = [step for job in images["jobs"].values() for step in _steps(job) if step.get("id") == "names"]
    latest = [line.strip() for line in names["run"].splitlines() if ":latest" in line]
    assert latest == ['TAGS="ghcr.io/$OWNER/$IMAGE:$VERSION,ghcr.io/$OWNER/$IMAGE:latest"']


def test_the_image_rule_notices_a_push_outside_the_images_workflow(tmp_path: Path) -> None:
    rogue = tmp_path / "rogue.yml"
    rogue.write_text(f"jobs:\n  j:\n    steps:\n      - uses: {IMAGE_PUSH}{'0' * 40}\n")
    assert _image_pushers([rogue]) == ["rogue.yml"]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_a_job_a_fork_can_reach_holds_no_secret_without_the_guard(path: Path) -> None:
    """A workflow that has, or will have, a `pull_request` trigger has the trigger line."""
    if not PULL_REQUEST_TRIGGER.search(path.read_text(encoding="utf-8")):
        return
    document = _load(path)
    for name, job in document["jobs"].items():
        if secrets := _job_secrets(document, job):
            assert FORK_GUARD in str(job.get("if", "")), f"{path.name}:{name} reads {secrets} with no fork guard"


def test_the_guard_test_notices_a_missing_guard(tmp_path: Path) -> None:
    unsafe = tmp_path / "unsafe.yml"
    unsafe.write_text(
        "on:\n  pull_request:\npermissions:\n  contents: read\njobs:\n  j:\n    steps:\n"
        "      - run: echo\n        env:\n          K: ${{ secrets.ANTHROPIC_API_KEY }}\n"
    )
    with pytest.raises(AssertionError, match="no fork guard"):
        test_a_job_a_fork_can_reach_holds_no_secret_without_the_guard(unsafe)


COMMENT_TRIGGER = "issue_comment"
"""A comment on any pull request, a fork's included, runs the workflow of the base branch with its secrets."""

FORK_REFUSAL = (".head.repo.full_name", "$GITHUB_REPOSITORY", "exit 1", "-H @-")
"""What the first step of a job a comment reaches holds: it reads the pull request's head repository
with the token on curl's stdin, compares it with this repository, and fails the job when they differ.
The step has `shell: bash`: only that shell adds `-o pipefail`, so a failed curl fails the step."""


RUNS_AFTER_A_FAILURE = re.compile(r"\balways\(\)|\bfailure\(\)|!\s*cancelled\(\)")
"""A step `if:` that runs the step after an earlier step of its job failed."""


def _token_in_curl_argv(run: str) -> bool:
    return any(
        "curl " in part and ("TOKEN" in part or "secrets." in part)
        for line in run.splitlines()
        for part in line.split("|")
    )


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_an_issue_comment_job_refuses_a_fork_first(path: Path) -> None:
    """The job-level `if:` cannot see where the pull request's branch lives, so the first step reads it."""
    document = _load(path)
    if COMMENT_TRIGGER not in (document.get(True) or {}):
        return
    for name, job in document["jobs"].items():
        if not _job_secrets(document, job):
            continue
        first, *later = _steps(job) or [{}]
        run = first.get("run", "")
        refuses = COMMENT_TRIGGER in str(first.get("if", "")) and all(part in run for part in FORK_REFUSAL)
        assert refuses, f"{path.name}:{name} reads a secret on a comment with no fork refusal first"
        assert first.get("shell") == "bash", f"{path.name}:{name} runs the refusal without pipefail"
        assert "continue-on-error" not in first, f"{path.name}:{name} goes on after the refusal fails"
        after = [step.get("name", step) for step in later if RUNS_AFTER_A_FAILURE.search(str(step.get("if", "")))]
        assert after == [], f"{path.name}:{name} runs {after} after the refusal fails"
        assert not _token_in_curl_argv(run), f"{path.name}:{name} passes the token in curl's argv"


def _refusal(curl: str) -> str:
    return (
        "      - if: github.event_name == 'issue_comment'\n        shell: bash\n        run: |\n"
        f"          r=$(printf 'Authorization: Bearer %s\\n' \"$GH_TOKEN\" | {curl} | jq -r .head.repo.full_name)\n"
        '          if [ "$r" != "$GITHUB_REPOSITORY" ]; then exit 1; fi\n'
    )


SAFE_CURL = 'curl -H @- "$U"'


@pytest.mark.parametrize(
    ("first_step", "message"),
    [
        ("      - run: echo\n", "no fork refusal first"),
        (_refusal('curl -H @- -H "Authorization: Bearer $GH_TOKEN" "$U"'), "token in curl's argv"),
        (_refusal('curl -H @- -H "X: $GITHUB_TOKEN" "$U"'), "token in curl's argv"),
        (_refusal('curl -H @- -H "X: ${{ secrets.PAT }}" "$U"'), "token in curl's argv"),
        (_refusal(SAFE_CURL).replace("        shell: bash\n", ""), "without pipefail"),
        (_refusal(SAFE_CURL) + "        continue-on-error: true\n", "goes on after the refusal fails"),
        (_refusal(SAFE_CURL) + "      - if: always()\n        run: echo\n", "after the refusal fails"),
        (_refusal(SAFE_CURL) + "      - if: ${{ !cancelled() }}\n        run: echo\n", "after the refusal fails"),
        (_refusal(SAFE_CURL) + "      - if: success() || failure()\n        run: echo\n", "after the refusal fails"),
    ],
    ids=[
        "no-refusal",
        "gh-token-in-argv",
        "github-token-in-argv",
        "secret-in-argv",
        "no-shell-bash",
        "continue-on-error",
        "always",
        "not-cancelled",
        "failure",
    ],
)
def test_the_comment_rule_notices_a_missing_or_leaky_refusal(tmp_path: Path, first_step: str, message: str) -> None:
    unsafe = tmp_path / "comment.yml"
    unsafe.write_text(
        "on:\n  issue_comment:\n    types: [created]\npermissions: {}\njobs:\n  j:\n"
        "    if: github.event_name == 'issue_comment'\n    steps:\n"
        f"{first_step}      - run: echo\n        env:\n          K: ${{{{ secrets.AWS_BEARER_TOKEN_BEDROCK }}}}\n"
    )
    with pytest.raises(AssertionError, match=message):
        test_an_issue_comment_job_refuses_a_fork_first(unsafe)


@pytest.mark.parametrize(
    "rest",
    [
        "jobs:\n  j:\n    if: github.event.issue.pull_request\n    steps:\n      - run: echo\n"
        "        env:\n          K: ${{ secrets.AWS_BEARER_TOKEN_BEDROCK }}\n",
        "jobs:\n  j:\n    uses: ./.github/workflows/review.yml\n    secrets: inherit\n",
        "env:\n  K: ${{ secrets.AWS_BEARER_TOKEN_BEDROCK }}\njobs:\n  j:\n    steps:\n      - run: echo\n",
    ],
    ids=["if-names-no-comment", "secrets-inherit", "workflow-env"],
)
def test_the_comment_rule_checks_every_job_and_every_secret_it_reads(tmp_path: Path, rest: str) -> None:
    unsafe = tmp_path / "comment.yml"
    unsafe.write_text(f"on:\n  issue_comment:\n    types: [created]\npermissions: {{}}\n{rest}")
    with pytest.raises(AssertionError, match="no fork refusal first"):
        test_an_issue_comment_job_refuses_a_fork_first(unsafe)


@pytest.mark.parametrize(
    "permissions", ["permissions: {}\n", "permissions:\n  contents: read\n  pull-requests: read\n"]
)
def test_the_permission_rule_accepts_no_permissions_and_read_only_scopes(tmp_path: Path, permissions: str) -> None:
    workflow = tmp_path / "read.yml"
    workflow.write_text(f"on: push\n{permissions}jobs: {{}}\n")
    test_the_default_permissions_grant_no_write(workflow)


@pytest.mark.parametrize(
    "permissions", ["permissions:\n  contents: read\n  issues: write\n", "permissions: read-all\n", ""]
)
def test_the_permission_rule_refuses_a_write_scope(tmp_path: Path, permissions: str) -> None:
    workflow = tmp_path / "write.yml"
    workflow.write_text(f"on: push\n{permissions}jobs: {{}}\n")
    with pytest.raises(AssertionError, match="permissions is"):
        test_the_default_permissions_grant_no_write(workflow)


@pytest.mark.parametrize(
    ("secret", "safe"), [("SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS", True), ("ANTHROPIC_API_KEY", False)]
)
def test_a_non_credential_secret_needs_no_guard(tmp_path: Path, secret: str, safe: bool) -> None:
    workflow = tmp_path / "shared.yml"
    workflow.write_text(
        f"on:\n  pull_request:\npermissions:\n  contents: read\nenv:\n  K: ${{{{ secrets.{secret} || '' }}}}\n"
        "jobs:\n  j:\n    steps:\n      - run: echo\n"
    )
    if safe:
        test_a_job_a_fork_can_reach_holds_no_secret_without_the_guard(workflow)
    else:
        with pytest.raises(AssertionError, match="no fork guard"):
            test_a_job_a_fork_can_reach_holds_no_secret_without_the_guard(workflow)


@pytest.mark.parametrize(
    "run", ["echo ${{ github.event.pull_request.title }}", "echo ${{github.head_ref}}", "echo ${{ inputs.tag }}"]
)
def test_the_shell_rule_notices_untrusted_text(run: str) -> None:
    assert UNTRUSTED_IN_SHELL.search(run)


@pytest.mark.parametrize("trigger", ["on: [push, pull_request]\n", "on: pull_request\n", "on:\n  pull_request:\n"])
def test_every_pull_request_spelling_counts(trigger: str) -> None:
    assert PULL_REQUEST_TRIGGER.search(trigger)


MAKE_CALL = re.compile(r"^\s*make\s+(?P<args>[^\n#]*)", re.MULTILINE)
"""A `make` call at the start of a shell line: its goals and its `X=Y` options."""

MAKE_TARGET = re.compile(r"^(?P<name>[A-Za-z0-9_.-]+):", re.MULTILINE)


def _step_goals(step: dict[str, Any]) -> set[str]:
    """The goals of a step's `make` calls, without their `NAME=value` options."""
    words = [word for call in MAKE_CALL.finditer(step.get("run", "")) for word in call.group("args").split()]
    return {word for word in words if "=" not in word}


def _make_goals(job: dict[str, Any]) -> set[str]:
    """The goals of a job's `make` calls, without their `NAME=value` options."""
    return {goal for step in _steps(job) for goal in _step_goals(step)}


def _undefined_targets(path: Path) -> list[str]:
    defined = set(MAKE_TARGET.findall((REPO / "Makefile").read_text(encoding="utf-8")))
    return sorted(goal for job in _jobs(path).values() for goal in _make_goals(job) if goal not in defined)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_make_call_names_a_defined_target(path: Path) -> None:
    """CI runs what a developer runs, so a workflow calls only the Makefile's targets."""
    assert _undefined_targets(path) == []


def test_the_target_rule_notices_an_unknown_target(tmp_path: Path) -> None:
    stale = tmp_path / "stale.yml"
    stale.write_text("jobs:\n  j:\n    steps:\n      - run: make sync no-such-target UV_SYNC_FLAGS=--frozen\n")
    assert _undefined_targets(stale) == ["no-such-target"]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_ignores_an_advisory_of_its_own(path: Path) -> None:
    """The ignored advisories are `osv-scanner.toml`'s, which `make audit` reads."""
    runs = [step["run"] for job in _jobs(path).values() for step in _steps(job) if "run" in step]
    assert not [run for run in runs if "--ignore-vuln" in run]


LIVE = REPO / ".github" / "workflows" / "live.yml"
LIVE_SUITE = REPO / ".github" / "workflows" / "live-suite.yml"
PR_CHECKS = REPO / ".github" / "workflows" / "pr-checks.yml"
ROPC = "DELEGATE_ROPC_"
"""The Delegate bot's password-grant secrets: only the mint step may read them."""


def _secret_names(text: object) -> set[str]:
    return {name.removeprefix("secrets.") for name in ANY_SECRET.findall(yaml.safe_dump(text))}


def _suite_job() -> dict[str, Any]:
    (job,) = _jobs(LIVE_SUITE).values()
    return job


def _live_step(job: dict[str, Any]) -> dict[str, Any]:
    (step,) = [step for step in _steps(job) if "make test-live" in step.get("run", "")]
    return step


LIVE_GATE_JOB = "live-gate"


def _live_group_jobs() -> dict[str, dict[str, Any]]:
    return {name: job for name, job in _jobs(LIVE).items() if name != LIVE_GATE_JOB}


def _caller_secrets() -> dict[str, set[str]]:
    return {name: set(job.get("secrets") or {}) for name, job in _live_group_jobs().items()}


def test_the_live_suite_builds_the_image_before_the_live_tests() -> None:
    """With no framework image, every docker live case would fail on the missing image."""
    steps = _steps(_suite_job())
    runs = [step.get("run", "") for step in steps]
    built = next(index for index, run in enumerate(runs) if "make docker-image" in run)
    live = next(index for index, run in enumerate(runs) if "make test-live" in run)
    assert built < live
    assert steps[built]["if"] == "inputs.docker"
    assert steps[live]["env"]["LIVE_REQUIRE"] == "1"


def test_the_grok_build_job_takes_grok_from_the_framework_image() -> None:
    """The host grok is the binary the image checked by its SHA-256, so no step downloads another."""
    steps = _steps(_suite_job())
    runs = [step.get("run", "") for step in steps]
    built = next(index for index, run in enumerate(runs) if "make docker-image" in run)
    copied = next(index for index, run in enumerate(runs) if "/usr/local/bin/grok" in run)
    live = next(index for index, run in enumerate(runs) if "make test-live" in run)
    assert built < copied < live
    assert steps[built]["env"]["INSTALL_GROK"] == "${{ inputs.group == 'grok-build' && '1' || '' }}"
    assert "${{" not in runs[built]
    assert {clause.strip() for clause in steps[copied]["if"].split("&&")} == {
        "inputs.group == 'grok-build'",
        "inputs.docker",
    }
    assert '>> "$GITHUB_PATH"' in runs[copied]
    assert not re.search(r"\b(?:curl|wget)\b", runs[copied])


def test_the_freehand_job_installs_the_release_the_image_pins() -> None:
    """The host freehand is the image's release, and no dependency is younger than the package-age gate."""
    steps = _steps(_suite_job())
    runs = [step.get("run", "") for step in steps]
    installs = [index for index, step in enumerate(steps) if step.get("if") == "inputs.group == 'freehand'"]
    live = next(index for index, run in enumerate(runs) if "make test-live" in run)
    assert len(installs) == 1, "the freehand group needs one step that installs the host freehand"
    (installed,) = installs
    run = runs[installed]
    assert installed < live
    assert "s/^ARG FREEHAND_VERSION=//p' docker/Dockerfile" in run
    assert re.search(
        r'uv tool install --exclude-newer "\$\(date [^)]*\$SAFE_CHAIN_MINIMUM_PACKAGE_AGE_HOURS hours ago', run
    )
    assert '"freehand-ai==$FREEHAND"' in run
    assert '>> "$GITHUB_PATH"' in run
    assert 'freehand" --version' in run
    assert "|| true" not in run
    assert "${{" not in run


def test_live_runs_one_job_per_group() -> None:
    from tests.live.gates import GROUPS, HARBOR

    jobs = _live_group_jobs()
    assert {job["with"]["group"] for job in jobs.values()} == set(GROUPS) - {HARBOR}
    for name, job in jobs.items():
        assert job["with"]["group"] == name
        assert job["uses"] == "./.github/workflows/live-suite.yml"
        assert job.get("secrets") != "inherit", name
        assert FORK_GUARD in job["if"], name
        assert "github.actor != 'dependabot[bot]'" in job["if"], name


def test_every_secret_a_live_job_passes_is_one_the_suite_declares() -> None:
    declared = set(_load(LIVE_SUITE)[True]["workflow_call"]["secrets"])
    passed = set().union(*_caller_secrets().values())
    assert passed <= declared, sorted(passed - declared)


def test_only_the_mint_and_test_steps_of_the_live_suite_read_a_secret() -> None:
    job = _suite_job()
    (mint,) = [step for step in _steps(job) if step.get("id") == "ropc"]
    live = _live_step(job)
    others = [step for step in _steps(job) if step is not mint and step is not live]
    assert not ANY_SECRET.search(yaml.safe_dump(others))
    assert ROPC not in yaml.safe_dump([step for step in _steps(job) if step is not mint])
    assert _secret_names(job.get("env") or {}) == set()
    assert _secret_names(_load(LIVE_SUITE).get("env") or {}) == {"SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS"}


def _reads(live: Any, passed: set[str]) -> set[str]:
    """The one credential set of ``live`` that ``passed`` holds, its endpoints and its model variable."""
    (credential,) = [set(alternative) for alternative in live.credentials if set(alternative) <= passed]
    model = {live.model.variable} if live.model.variable is not None else set()
    return credential | set(live.endpoints) | model


def test_each_live_job_passes_exactly_the_secrets_its_group_reads() -> None:
    """A key reaches only the job that spends it (ADR 0020#live-jobs-run-per-group)."""
    from tests.live.harness.conftest import BEDROCK, LIVE_KINDS, OPENROUTER
    from tests.live.harness.test_dialog_live import SIMULATOR

    passed = {name: secrets - set(NOT_A_CREDENTIAL_NAMES) for name, secrets in _caller_secrets().items()}
    expected = {kind: _reads(live, passed[kind]) for kind, live in LIVE_KINDS.items() if kind != "delegate"}
    expected["claude-code"] |= _reads(SIMULATOR, passed["claude-code"])
    expected["grok-build"] |= {*BEDROCK, *OPENROUTER}
    expected["freehand"] |= {*BEDROCK, *OPENROUTER}
    expected["delegate"] = {
        f"{ROPC}CLIENT_ID",
        f"{ROPC}CLIENT_SECRET",
        f"{ROPC}USERNAME",
        f"{ROPC}PASSWORD",
        "DELEGATE_ORG_ID",
        "DELEGATE_TENANT_ID",
        "DELEGATE_ORG_SLUG",
        "DELEGATE_TENANT_SLUG",
    }
    expected["shared"] = {
        "ANTHROPIC_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_REGION",
        "CODEX_API_KEY",
        "CODEX_BASE_URL",
        "CODEX_MODEL",
        "GEMINI_API_KEY",
    }
    assert passed == expected


def test_the_mint_step_keeps_the_bot_credentials_out_of_argv_and_off_other_hosts() -> None:
    """jq reads the password grant from its environment, curl follows no redirect, and only the
    live step reads the token."""
    job = _suite_job()
    (mint,) = [step for step in _steps(job) if step.get("id") == "ropc"]
    run = mint["run"]
    for name, value in mint["env"].items():
        if ROPC in value:
            assert not re.search(rf"\$\{{?{name}\b(?!:\?)", run), f"{name} reaches an argv"
    (curl,) = [line for line in run.replace("\\\n", " ").splitlines() if "| curl " in line]
    assert not re.search(r"\s(?:-L|--location)\b", curl)
    assert "--proto '=https'" in curl
    assert "GITHUB_ENV" not in run
    assert [step for step in _steps(job) if "steps.ropc" in yaml.safe_dump(step)] == [_live_step(job)]


def test_the_live_suite_keeps_the_package_age_gate() -> None:
    """Only the packages that publish with the Delegate SDK skip the gate, never their dependencies."""
    (install,) = [step for step in _steps(_suite_job()) if "make delegate-sdk" in step.get("run", "")]
    assert "skip-minimum-package-age" not in LIVE_SUITE.read_text(encoding="utf-8")
    excluded = install["env"]["SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS"].split(",")
    assert excluded[0] == "${{ env.SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS }}"
    assert excluded[1:] == ["@uipath/delegate-sdk", "@uipath/delegate-runtime-linux-x64"]


def test_the_live_suite_and_pr_checks_share_one_package_age_list() -> None:
    """Both workflows run on the `uipath-*` pool, so both give its gate the same exclusions."""
    name = "SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS"
    assert _load(LIVE_SUITE)["env"][name] == _load(PR_CHECKS)["env"][name]


def test_the_live_suite_uploads_the_junit_file_make_test_live_writes() -> None:
    """A rename on one side would make the upload find nothing, and `if-no-files-found: ignore` hides it."""
    (upload,) = [step for step in _steps(_suite_job()) if "upload-artifact" in step.get("uses", "")]
    assert upload["with"]["path"] == "tmp/live/${{ inputs.group }}.xml"
    assert any("--junit-xml=tmp/live/$(or $(LIVE_GROUP),all).xml" in line for line in recipe("test-live"))


def test_make_delegate_sdk_refuses_an_empty_version() -> None:
    """An empty version would make npm install the latest release, not the contract's."""
    done = subprocess.run(
        [shutil.which("make") or "make", "-n", "delegate-sdk", "DELEGATE_SDK_VERSION="],
        cwd=REPO,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode != 0
    assert "names no Delegate SDK version" in done.stderr


def test_the_suite_declares_exactly_the_secrets_its_steps_read() -> None:
    document = _load(LIVE_SUITE)
    read = _secret_names(document.get("env") or {}) | _secret_names(document["jobs"])
    assert set(document[True]["workflow_call"]["secrets"]) == read


def test_the_action_dogfood_runs_the_checkout_with_the_list_its_check_expects() -> None:
    """The job and `tools/check_action_run.py` name one `-D` list, and the job holds no secret."""
    from tools.check_action_run import OVERRIDE_PATH, OVERRIDE_TOOLS

    job = _jobs(PR_CHECKS)["action-dogfood"]
    (action,) = [step for step in _steps(job) if step.get("uses") == LOCAL_ACTION]
    assert action["with"]["version"] == "local"
    assert f"{OVERRIDE_PATH}=[{','.join(OVERRIDE_TOOLS)}]" in action["with"]["args"].splitlines()
    assert not ANY_SECRET.search(yaml.safe_dump(job))


def test_the_windows_job_runs_the_make_target_with_no_secret() -> None:
    """The job runs `make test-windows` on the uipath pool, or on a hosted runner for a fork."""
    job = _jobs(PR_CHECKS)["windows"]
    assert {"uipath-windows-latest", "windows-latest"} <= set(re.findall(r"[\w-]*windows-latest", job["runs-on"]))
    assert "make test-windows" in [step.get("run") for step in _steps(job)]
    assert not ANY_SECRET.search(yaml.safe_dump(job))


def test_the_windows_smoke_job_runs_hello_date_behind_the_fork_guard() -> None:
    """Only the step that runs `make test-windows-smoke` gets the Bedrock credential."""
    job = _jobs(PR_CHECKS)["windows-smoke"]
    assert job["runs-on"] == "uipath-windows-latest"
    assert FORK_GUARD in job["if"]
    assert "github.actor != 'dependabot[bot]'" in job["if"]
    (smoke,) = [step for step in _steps(job) if "make test-windows-smoke" in step.get("run", "")]
    assert ANY_SECRET.search(yaml.safe_dump(smoke.get("env") or {}))
    assert not ANY_SECRET.search(yaml.safe_dump(job.get("env") or {}))
    assert not ANY_SECRET.search(yaml.safe_dump([step for step in _steps(job) if step is not smoke]))


GATE_JOB = "quality-gate"
GATE_NAME = "Quality Gate (Format, Lint, Type, Test, Security)"
"""The context that the public repository's ruleset requires. The ruleset is outside this repository,
so the test pins the name on purpose."""
GATE_RESULTS = "${{ join(needs.*.result, ' ') }}"
SHARD_ENV = "${{ strategy.job-index }}/${{ strategy.job-total }}"
FORK_CARVE_OUT = FORK_GUARD.replace(" == ", " != ")
"""The `runs-on` test that sends a fork's pull request to a stock runner, off the pool."""
OSV_SCAN = '"${OSV_BIN}" --config=osv-scanner.toml --lockfile=uv.lock'
SHARDED_TARGETS = {"test-cov", "test-docker"}


def _unconditional(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The steps of a job that have no `if:`, so they run on every pull request."""
    return [step for step in _steps(job) if "if" not in step]


def _gate_targets() -> set[str]:
    """The make targets of the gate: the prerequisites and the `$(MAKE)` goals of `verify`, plus
    `audit` and `test-docker`, which ADR 0020 keeps out of `verify` (the network, a docker daemon)."""
    calls = [line.split()[1:] for line in recipe("verify") if line.startswith("$(MAKE) ")]
    called = {word for words in calls for word in words if "=" not in word}
    return {*prerequisites("verify"), *called, "audit", "test-docker"}


def test_the_quality_gate_joins_every_job_that_runs_a_gate_check() -> None:
    """A gate job outside `needs` would fail with the pull request still green (ADR 0020#ci-gate-runs-parallel)."""
    jobs = _jobs(PR_CHECKS)
    gate = jobs[GATE_JOB]
    assert gate["name"] == GATE_NAME
    assert gate.get("if") == "always()"
    assert not [step for step in _steps(gate) if "uses" in step]
    targets = _gate_targets()
    goals = {name: {goal for step in _unconditional(job) for goal in _step_goals(step)} for name, job in jobs.items()}
    checking = {name: job for name, job in jobs.items() if goals[name] & targets}
    assert set(gate.get("needs", [])) == set(checking)
    assert targets <= {goal for name in checking for goal in goals[name]}
    scans = [
        line.strip()
        for job in checking.values()
        for step in _unconditional(job)
        for line in step.get("run", "").splitlines()
    ]
    assert OSV_SCAN in scans
    assert _unconditional(gate) == _steps(gate)
    for name, job in {**checking, GATE_JOB: gate}.items():
        assert FORK_CARVE_OUT in job["runs-on"], name
        assert "'ubuntu-latest'" in job["runs-on"], name
        assert "continue-on-error" not in job, name
        assert not [step for step in _steps(job) if "continue-on-error" in step], name


@pytest.mark.skipif(os.name == "nt", reason="the step runs under bash on Linux")
@pytest.mark.parametrize(
    ("results", "passes"),
    [
        ("success success success success", True),
        ("success failure success success", False),
        ("success success skipped success", False),
        ("cancelled success success success", False),
        ("", False),
    ],
)
def test_the_quality_gate_step_passes_only_when_every_job_succeeded(results: str, passes: bool) -> None:
    """The step runs with no `-e`, so it must fail by itself on each result that is not `success`."""
    _assert_the_gate_step(_jobs(PR_CHECKS)[GATE_JOB], results, passes=passes)


def _assert_the_gate_step(gate: dict[str, Any], results: str, *, passes: bool) -> None:
    steps = _steps(gate)
    assert [(step.get("env") or {}).get("RESULTS") for step in steps] == [GATE_RESULTS]
    done = subprocess.run(
        [shutil.which("bash") or "bash", "--noprofile", "--norc", "-c", steps[0]["run"]],
        env={**os.environ, "RESULTS": results},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (done.returncode == 0) is passes, done.stdout


def test_the_live_gate_joins_every_live_group() -> None:
    """A group outside `needs` would fail with the pull request still green (ADR 0020#live-gate-joins-groups)."""
    gate = _jobs(LIVE)[LIVE_GATE_JOB]
    assert gate["name"] == "Live Gate (all live groups)"
    assert gate["if"] == "always()"
    assert sorted(gate["needs"]) == sorted(_live_group_jobs())
    assert FORK_CARVE_OUT in gate["runs-on"]
    assert "'ubuntu-latest'" in gate["runs-on"]
    assert "continue-on-error" not in yaml.safe_dump(gate)
    assert _unconditional(gate) == _steps(gate)


@pytest.mark.skipif(os.name == "nt", reason="the step runs under bash on Linux")
@pytest.mark.parametrize(
    ("results", "passes"),
    [
        ("success success success", True),
        ("skipped skipped skipped", True),
        ("success skipped success", False),
        ("skipped success skipped", False),
        ("success failure success", False),
        ("skipped skipped failure", False),
        ("failure failure failure", False),
        ("cancelled cancelled cancelled", False),
        ("", False),
    ],
)
def test_the_live_gate_step_passes_only_on_all_passed_or_all_skipped(results: str, passes: bool) -> None:
    """Every group has one `if:`, so a skip of only some groups is a fault, not a fork."""
    _assert_the_gate_step(_jobs(LIVE)[LIVE_GATE_JOB], results, passes=passes)


def test_every_sharded_job_takes_its_shard_from_the_matrix() -> None:
    """A hard-coded shard loses a part of the suite; a fail-fast matrix hides a second failed shard."""
    jobs = _jobs(PR_CHECKS).values()
    assert not [step for job in jobs for step in _steps(job) if "TEST_SHARD" in step.get("run", "")]
    sharded = [(job, step) for job in jobs for step in _steps(job) if _step_goals(step) & SHARDED_TARGETS]
    assert sharded
    for job, step in sharded:
        assert (step.get("env") or {}).get("TEST_SHARD") == SHARD_ENV
        assert job["strategy"]["fail-fast"] is False


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_starts_workers_by_core_count(path: Path) -> None:
    """On a runner VM, `-n auto` counts physical cores and starts one worker, which made the docker suite serial."""
    runs = [step["run"] for job in _jobs(path).values() for step in _steps(job) if "run" in step]
    assert not [run for run in runs if re.search(r"WORKERS=auto\b|-n\s+auto\b", run)]


def test_every_docker_shard_builds_the_image_before_the_docker_tests() -> None:
    """With no framework image the container cases skip, and a shard of skips passes."""
    docker = [job for job in _jobs(PR_CHECKS).values() if "test-docker" in _make_goals(job)]
    assert docker
    for job in docker:
        goals = [_step_goals(step) for step in _unconditional(job)]
        built = [index for index, step in enumerate(goals) if "docker-image" in step]
        tested = [index for index, step in enumerate(goals) if "test-docker" in step]
        assert built
        assert tested
        assert built[0] < tested[0]


def test_the_coverage_job_combines_the_data_of_every_unit_shard() -> None:
    """One file name for every shard, or a path off the parts directory, combines one shard's data or none."""
    jobs = _jobs(PR_CHECKS)
    (upload,) = [step for step in _steps(jobs["unit"]) if "upload-artifact" in step.get("uses", "")]
    (download,) = [step for step in _steps(jobs["coverage"]) if "download-artifact" in step.get("uses", "")]
    (parts,) = [
        line.split("?=")[1].strip()
        for line in MAKEFILE.read_text(encoding="utf-8").splitlines()
        if line.startswith("COVERAGE_PARTS ?=")
    ]
    assert upload["with"]["name"] == download["with"]["pattern"].removesuffix("*") + "${{ strategy.job-index }}"
    assert download["with"]["merge-multiple"] is True
    assert upload["with"]["path"] == download["with"]["path"] == f"{parts}/"
    assert any("$(COVERAGE_PARTS)/part-$(subst /,-of-,$(TEST_SHARD))" in line for line in recipe("test-cov"))
