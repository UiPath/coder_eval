"""The packaged ``host.mjs`` under the real ``node``, over a fake SDK module this suite scripts.

The fake (`fake_sdk.mjs`) records what ``initialize()`` received, so a case proves what reached
the SDK, and whether ``initialize()`` ran at all. The group cases pin that a tool in its own
process group must not outlive the host, whether the runner SIGINTs the host's whole group or the turn ends.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.plugins import PluginStep
from coder_eval.harness.launch import credentials_line
from coder_eval.schema.records.plan import StagedPlugins
from coder_eval.spi import WorkspaceBuild
from coder_eval.testing.conformance import conformance_environment, conformance_spec
from coder_eval_adapter.spawn import windows_environ
from coder_eval_uipath.delegate.config import DelegateAgentConfig
from coder_eval_uipath.delegate.contract import (
    AUTH_ERROR,
    CONFIG_ERROR,
    CONTRACT,
    CRASH_ERROR,
    ERROR_LINE,
    HOST_ENV_NAMES,
    LIVE_CREDENTIAL_NAMES,
    RESULT_LINE,
    SDK_ENV_CLEARED,
    USAGE_LINE,
)
from coder_eval_uipath.delegate.launch import HOST_SOURCE, request, sdk_entry
from coder_eval_uipath.delegate.settings import DelegateSettings


NODE = shutil.which("node")
PS = shutil.which("ps") or "/bin/ps"
needs_node = pytest.mark.skipif(NODE is None, reason="the host tests need node on PATH")
posix_sweep = pytest.mark.skipif(
    os.name == "nt", reason="the Delegate host's sweep uses ps, process groups and lsof: POSIX only"
)

FAKE_SDK = Path(__file__).with_name("fake_sdk.mjs")
REQUEST = {
    "prompt": "do it",
    "sessionId": None,
    "options": {"workingDirectory": "/w", "enableConnections": False, "environment": "alpha"},
}
"""The request every case sends unless it sets its own: its ``environment`` selects the backend."""
CREDENTIAL = {
    "DELEGATE_AUTH_TOKEN": "tok-sentinel-5b1e9c",
    "DELEGATE_TENANT_ID": "tenant-sentinel-a07d42",
    "DELEGATE_ORG_ID": "org-sentinel-3fc8e6",
}
REQUIRED = ("AUTH_TOKEN", "TENANT_ID", "ORG_ID")
"""The credential names the SDK cannot start without; the slugs are optional."""

SCRUBBED = tuple(name for live in LIVE_CREDENTIAL_NAMES for name in (live, live.removeprefix("DELEGATE_")))
"""The credential names in both spellings: none of them may reach the SDK's environment."""

WAIT_S = 60
"""How long one host process may take before the case fails instead of hanging. A busy Windows
runner can stall a node start for more than 20 s; a host that ends returns at once."""

POLL_S = 0.05
POLLS = 200
"""How often, and how many times, a group case looks for the tool's pid file: ten seconds."""

SETTLE_S = 1.5
"""How long a group case lets the host's 500 ms timer see the tool before it signals."""

DEAD_POLLS = 100
"""How many times a group case looks for the tool to be dead, at ``POLL_S``: five seconds, left early."""

TOOL_COMMAND = "sleep"
"""What the fake interop starts as its tool."""

SLOW_READER_S = 1.0
"""How long a slow reader waits before it reads: long enough for the host to exit if it does not drain."""

BURST = 8
"""How many 16 KiB events the fake writes: twice the 64 KiB pipe buffer."""


@dataclass(frozen=True)
class Ran:
    """One host process: its exit code, its JSON stdout lines, its raw output and what ``initialize()`` got."""

    code: int
    lines: list[dict[str, Any]]
    output: bytes
    record: dict[str, Any] | None


def _script(tmp_path: Path, **script: Any) -> dict[str, str]:
    path = tmp_path / "script.json"
    path.write_text(json.dumps(script), encoding="utf-8")
    return {"FAKE_SDK_SCRIPT": str(path), "FAKE_SDK_RECORD": str(tmp_path / "record.json")}


def _host(tmp_path: Path) -> str:
    path = tmp_path / "host.mjs"
    path.write_bytes(HOST_SOURCE)
    return str(path)


def _environ(tmp_path: Path, script: Mapping[str, Any], extra: Mapping[str, str]) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "TOOL_PID_FILE": str(tmp_path / "tool.pid"),
        **_script(tmp_path, **script),
        **extra,
    }


def _stdin(request: Mapping[str, Any] = REQUEST, credentials: Mapping[str, str] = CREDENTIAL) -> bytes:
    """What the runner writes: the credentials line, then the request."""
    return credentials_line(credentials) + json.dumps(request).encode()


def _parsed(stdout: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stdout.decode().splitlines() if line.startswith("{")]


def _spawn(
    tmp_path: Path, *, entry: str, environ: Mapping[str, str], script: Mapping[str, Any]
) -> subprocess.Popen[bytes]:
    """The host in a session of its own, as the runner starts it, so its whole group can be signalled."""
    assert NODE is not None
    env = _environ(tmp_path, script, environ)
    return subprocess.Popen(
        [NODE, _host(tmp_path), entry],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env if os.name != "nt" else windows_environ(env),
        start_new_session=True,
    )


def _run(
    tmp_path: Path,
    *,
    entry: str | None = None,
    environ: Mapping[str, str] | None = None,
    request: Mapping[str, Any] = REQUEST,
    credentials: Mapping[str, str] = CREDENTIAL,
    stdin: bytes | None = None,
    **script: Any,
) -> Ran:
    """One host turn to its end; ``stdin`` replaces the credentials line and the request."""
    child = _spawn(tmp_path, entry=str(FAKE_SDK) if entry is None else entry, environ=environ or {}, script=script)
    try:
        payload = _stdin(request, credentials) if stdin is None else stdin
        stdout, stderr = child.communicate(payload, timeout=WAIT_S)
    finally:
        _reap(child)
    return _ran(tmp_path, child, stdout, stderr)


def _slow_run(tmp_path: Path, **script: Any) -> Ran:
    """One host turn whose reader starts `SLOW_READER_S` late, so the host's last lines wait in the pipe.

    It never waits for the exit before it reads: a host that drains its stdout would never exit.
    """
    child = _spawn(tmp_path, entry=str(FAKE_SDK), environ={}, script=script)
    try:
        assert child.stdin is not None
        child.stdin.write(_stdin())
        child.stdin.close()
        time.sleep(SLOW_READER_S)
        stdout, stderr = child.communicate(timeout=WAIT_S)
    finally:
        _reap(child)
    return _ran(tmp_path, child, stdout, stderr)


def _ran(tmp_path: Path, child: subprocess.Popen[bytes], stdout: bytes, stderr: bytes) -> Ran:
    record = tmp_path / "record.json"
    parsed = json.loads(_read(record)) if record.exists() else None
    return Ran(child.returncode, _parsed(stdout), stdout + stderr, parsed)


def _workspace_request(tmp_path: Path) -> dict[str, Any]:
    """`REQUEST` with a ``workingDirectory`` that exists, so the host sweeps it."""
    work = tmp_path / "work"
    work.mkdir()
    return {**REQUEST, "options": {**REQUEST["options"], "workingDirectory": str(work)}}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _reap(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        if os.name != "nt":
            os.killpg(child.pid, signal.SIGKILL)
        else:
            child.kill()
        child.wait()
    for pipe in (child.stdin, child.stdout, child.stderr):
        if pipe is not None:
            pipe.close()


def _types(ran: Ran) -> list[str]:
    return [line["type"] for line in ran.lines]


def _auth(ran: Ran) -> dict[str, Any]:
    assert ran.record is not None, "initialize() was never called"
    return ran.record["options"]["auth"]


def _usage(prompt: int) -> dict[str, Any]:
    return {"promptTokens": prompt, "promptTokensCached": 0, "cacheCreationTokens": 0, "completionTokens": 1}


@needs_node
class TestTheTurn:
    def test_a_usage_line_per_history_entry_before_the_next_event_and_after_the_turn(self, tmp_path: Path) -> None:
        ran = _run(
            tmp_path,
            steps=[
                {"usage": {**_usage(10), "contextBreakdown": {"system": 1}}},
                {"event": {"type": "message", "content": "hi"}},
                {"usage": _usage(20)},
            ],
            result="hi",
            sessionId="s-1",
        )
        assert _types(ran) == ["coder_eval/init", USAGE_LINE, "message", USAGE_LINE, RESULT_LINE]
        usages = [line for line in ran.lines if line["type"] == USAGE_LINE]
        assert [line["promptTokens"] for line in usages] == [10, 20]
        assert "contextBreakdown" not in usages[0]

    def test_the_result_names_the_reply_and_the_session_and_the_host_exits_0(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, result="done", sessionId="s-1")
        assert (ran.code, ran.lines[-1]) == (0, {"type": RESULT_LINE, "result": "done", "sessionId": "s-1"})

    def test_the_request_reaches_the_sdk(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, request={**REQUEST, "sessionId": "s-0"})
        assert ran.lines[-1]["result"] == "do it|s-0"
        assert ran.record is not None
        assert ran.record["options"]["workingDirectory"] == "/w"

    def test_the_init_line_names_the_model_the_sdk_was_given(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, request={**REQUEST, "options": {**REQUEST["options"], "model": "gpt_5_6_luna"}})
        assert ran.lines[0] == {"type": "coder_eval/init", "model": "gpt_5_6_luna", "skillPaths": []}


@needs_node
class TestTheCredential:
    def test_the_auth_is_built_from_the_credentials_line(self, tmp_path: Path) -> None:
        credentials = {**CREDENTIAL, "DELEGATE_ORG_SLUG": "acme", "DELEGATE_TENANT_SLUG": "default"}
        assert _auth(_run(tmp_path, credentials=credentials)) == {
            "accessToken": CREDENTIAL["DELEGATE_AUTH_TOKEN"],
            "tenantId": CREDENTIAL["DELEGATE_TENANT_ID"],
            "organizationId": CREDENTIAL["DELEGATE_ORG_ID"],
            "organizationName": "acme",
            "tenantName": "default",
        }

    def test_the_sdk_never_sees_the_credential_in_its_environment(self, tmp_path: Path) -> None:
        """Neither at load nor at ``initialize()``: a tool process the SDK starts inherits no name,
        even when the host's own environment holds both spellings (tempdir's base environment)."""
        both = {name: f"env-{name}" for name in SCRUBBED}
        ran = _run(tmp_path, environ=both, sdk_env=list(SCRUBBED))
        assert ran.record is not None
        assert (ran.record["loadEnv"], ran.record["sdkEnv"]) == (dict.fromkeys(SCRUBBED), dict.fromkeys(SCRUBBED))
        assert _auth(ran)["accessToken"] == CREDENTIAL["DELEGATE_AUTH_TOKEN"]

    def test_the_environment_never_reaches_the_auth(self, tmp_path: Path) -> None:
        """Neither spelling in the host's environment fills a value the line leaves out."""
        environ = {name: f"env-{name}" for name in SCRUBBED}
        assert _auth(_run(tmp_path, environ=environ)) == {
            "accessToken": CREDENTIAL["DELEGATE_AUTH_TOKEN"],
            "tenantId": CREDENTIAL["DELEGATE_TENANT_ID"],
            "organizationId": CREDENTIAL["DELEGATE_ORG_ID"],
        }

    def test_a_bare_name_on_the_line_is_not_read(self, tmp_path: Path) -> None:
        bare = {name.removeprefix("DELEGATE_"): value for name, value in CREDENTIAL.items()}
        ran = _run(tmp_path, credentials=bare)
        assert (ran.code, _types(ran), ran.lines[0]["kind"]) == (1, [ERROR_LINE], CONFIG_ERROR)
        assert ran.record is None

    def test_no_slug_sends_no_names(self, tmp_path: Path) -> None:
        assert set(_auth(_run(tmp_path))) == {"accessToken", "tenantId", "organizationId"}

    @pytest.mark.parametrize("name", REQUIRED)
    def test_a_missing_required_name_is_a_config_error_before_initialize(self, tmp_path: Path, name: str) -> None:
        credentials = {key: value for key, value in CREDENTIAL.items() if key != f"DELEGATE_{name}"}
        ran = _run(tmp_path, credentials=credentials)
        assert (ran.code, _types(ran), ran.lines[0]["kind"]) == (1, [ERROR_LINE], CONFIG_ERROR)
        assert ran.lines[0]["message"] == f"no Delegate credential: set DELEGATE_{name}"
        assert ran.record is None, "initialize() was called without the credential"

    @pytest.mark.parametrize(
        "first",
        [
            json.dumps(REQUEST),
            json.dumps({"type": "turn", "values": CREDENTIAL}),
            "not json",
            "",
            credentials_line(CREDENTIAL).decode().rstrip("\n")[:-2],
        ],
        ids=["request-only", "wrong-type", "not-json", "empty", "cut-off"],
    )
    def test_a_first_line_that_is_not_the_credentials_is_a_config_error_before_initialize(
        self, tmp_path: Path, first: str
    ) -> None:
        ran = _run(tmp_path, stdin=f"{first}\n{json.dumps(REQUEST)}".encode())
        assert (ran.code, _types(ran), ran.lines[0]["kind"]) == (1, [ERROR_LINE], CONFIG_ERROR)
        assert ran.lines[0]["message"].startswith("the first stdin line is not the credentials message")
        assert ran.record is None
        assert CREDENTIAL["DELEGATE_AUTH_TOKEN"].encode() not in ran.output

    def test_a_request_that_is_not_json_is_a_crash_that_quotes_no_credential(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, stdin=credentials_line(CREDENTIAL) + b"not json")
        assert (ran.code, ran.lines[-1]["kind"]) == (1, CRASH_ERROR)
        assert ran.record is None
        assert not [value for value in CREDENTIAL.values() if value.encode() in ran.output]

    @pytest.mark.parametrize(
        ("script", "missing"),
        [({"result": "done"}, None), ({}, "DELEGATE_ORG_ID"), ({"reject": "send"}, None)],
        ids=["success", "config", "crash"],
    )
    def test_no_credential_value_is_written_to_stdout_or_stderr(
        self, tmp_path: Path, script: dict[str, Any], missing: str | None
    ) -> None:
        credentials = {key: value for key, value in CREDENTIAL.items() if key != missing}
        ran = _run(tmp_path, credentials=credentials, **script)
        assert ran.lines, "the host wrote no line, so the path was not exercised"
        assert not [value for value in credentials.values() if value.encode() in ran.output]


@needs_node
class TestTheOptionsTheHostAdds:
    def test_the_backend_and_the_environment_of_the_request_reach_the_options(self, tmp_path: Path) -> None:
        options = {**REQUEST["options"], "environment": "alpha", "backendUrl": "https://b.example/x"}
        ran = _run(tmp_path, request={**REQUEST, "options": options})
        assert ran.record is not None
        assert (ran.record["options"]["environment"], ran.record["options"]["backendUrl"]) == (
            "alpha",
            "https://b.example/x",
        )

    def test_the_auth_wins_over_one_the_request_names(self, tmp_path: Path) -> None:
        options = {**REQUEST["options"], "auth": {"accessToken": "from-the-request"}}
        assert (
            _auth(_run(tmp_path, request={**REQUEST, "options": options}))["accessToken"]
            == (CREDENTIAL["DELEGATE_AUTH_TOKEN"])
        )

    @pytest.mark.parametrize(("operator", "expected"), [(None, "1"), ("0", "0")])
    def test_telemetry_is_off_unless_the_operator_set_it(
        self, tmp_path: Path, operator: str | None, expected: str
    ) -> None:
        environ = {} if operator is None else {"DELEGATE_TELEMETRY_DISABLED": operator}
        ran = _run(tmp_path, environ=environ)
        assert ran.record is not None
        assert ran.record["telemetry"] == expected


@needs_node
class TestTheErrors:
    @pytest.mark.parametrize("entry", ["", "missing"], ids=["empty", "missing"])
    def test_no_sdk_is_one_config_line_and_exit_1(self, tmp_path: Path, entry: str) -> None:
        ran = _run(tmp_path, entry=entry and str(tmp_path / "missing.mjs"))
        assert (ran.code, _types(ran), ran.lines[0]["kind"]) == (1, [ERROR_LINE], CONFIG_ERROR)
        assert "DELEGATE_SDK_PATH" in ran.lines[0]["message"]
        assert "DELEGATE_SDK_NODE_MODULES" in ran.lines[0]["message"]

    @pytest.mark.parametrize("reject", ["initialize", "send", "unhandled"])
    def test_a_failure_after_the_credential_check_is_one_crash_line_and_exit_1(
        self, tmp_path: Path, reject: str
    ) -> None:
        ran = _run(tmp_path, reject=reject)
        assert (ran.code, _types(ran)[-1], ran.lines[-1]["kind"]) == (1, ERROR_LINE, CRASH_ERROR)
        assert _types(ran).count(ERROR_LINE) == 1

    def test_a_rejection_status_is_on_the_error_line(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, reject="send", reject_status=429)
        assert (ran.lines[-1]["type"], ran.lines[-1]["status"]) == (ERROR_LINE, 429)

    def test_a_rejection_with_no_status_has_a_null_one(self, tmp_path: Path) -> None:
        assert _run(tmp_path, reject="send").lines[-1]["status"] is None

    def test_a_rejection_the_sdk_handles_later_is_not_a_crash(self, tmp_path: Path) -> None:
        """The settings fetch rejects before the SDK awaits it; the turn goes on."""
        ran = _run(tmp_path, reject="late_handled", result="done")
        assert (ran.code, ran.lines[-1]["type"]) == (0, RESULT_LINE)

    def test_the_error_event_carries_the_actionable_status(self, tmp_path: Path) -> None:
        actionable = {"widget": "actionable_error", "meta": {"localization": {"statusCode": 401, "errorCode": "x"}}}
        ran = _run(
            tmp_path,
            steps=[{"event": {"type": "error", "error": "denied"}}],
            messages=[{"widget": "text"}, actionable],
            result="denied",
        )
        (error,) = [line for line in ran.lines if line["type"] == "error"]
        assert (error["statusCode"], error["errorCode"]) == (401, "x")

    def test_an_error_event_with_no_actionable_message_has_null_fields(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, steps=[{"event": {"type": "error", "error": "denied"}}], result="denied")
        (error,) = [line for line in ran.lines if line["type"] == "error"]
        assert (error["statusCode"], error["errorCode"]) == (None, None)


PAST_EXP = 1_000_000_000
FUTURE_EXP = 4_102_444_800
"""JWT ``exp`` claims in 2001 and in 2100: fixed, so no case reads the clock (R05)."""


def _jwt(claims: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.x"


def _backend(**options: str) -> dict[str, Any]:
    """`REQUEST` with ``options`` in place of its backend."""
    kept = {key: value for key, value in REQUEST["options"].items() if key != "environment"}
    return {**REQUEST, "options": {**kept, **options}}


@needs_node
class TestTheBackend:
    def test_no_backend_is_a_config_error_before_initialize(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, request=_backend())
        assert (ran.code, _types(ran), ran.lines[0]["kind"]) == (1, [ERROR_LINE], CONFIG_ERROR)
        assert ran.lines[0]["message"] == "no Delegate backend: set DELEGATE_BACKEND_URL or DELEGATE_ENV"
        assert ran.record is None

    def test_a_backend_the_sdk_cannot_resolve_is_a_config_error(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, backend="refuse")
        assert (ran.code, ran.lines[0]["kind"]) == (1, CONFIG_ERROR)
        assert ran.lines[0]["message"].startswith("no backend for alpha")
        assert ran.record is None

    def test_a_refused_backend_names_the_slug_variables(self, tmp_path: Path) -> None:
        message = _run(tmp_path, backend="refuse").lines[0]["message"]
        assert "DELEGATE_ORG_SLUG" in message
        assert "DELEGATE_TENANT_SLUG" in message

    def test_an_explicit_backend_url_is_not_resolved(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, request=_backend(backendUrl="https://b.example/x"), backend="refuse")
        assert ran.record is not None


@needs_node
class TestTheToken:
    @pytest.mark.parametrize("exp", [PAST_EXP, -1e20], ids=["recent", "out-of-date-range"])
    def test_an_expired_jwt_is_an_auth_error_before_initialize(self, tmp_path: Path, exp: float) -> None:
        token = _jwt({"exp": exp})
        ran = _run(tmp_path, credentials={**CREDENTIAL, "DELEGATE_AUTH_TOKEN": token})
        assert (ran.code, _types(ran), ran.lines[0]["kind"]) == (1, [ERROR_LINE], AUTH_ERROR)
        assert ran.record is None
        assert token.encode() not in ran.output

    @pytest.mark.parametrize("token", ["not-a-token", "a.b.c", "{exp}"], ids=["plain", "not-json", "no-dots"])
    def test_a_token_that_is_not_a_jwt_reaches_the_sdk(self, tmp_path: Path, token: str) -> None:
        assert _auth(_run(tmp_path, credentials={**CREDENTIAL, "DELEGATE_AUTH_TOKEN": token}))["accessToken"] == token

    @pytest.mark.parametrize("claims", [{"exp": FUTURE_EXP}, {}, {"exp": "soon"}])
    def test_a_live_jwt_or_one_with_no_exp_reaches_the_sdk(self, tmp_path: Path, claims: dict[str, Any]) -> None:
        token = _jwt(claims)
        assert _auth(_run(tmp_path, credentials={**CREDENTIAL, "DELEGATE_AUTH_TOKEN": token}))["accessToken"] == token


def test_the_host_writes_only_the_contract_kinds() -> None:
    """JavaScript cannot import the Python constants, so the source is read instead."""
    assert set(re.findall(r'fail\("([a-z_]+)"', HOST_SOURCE.decode())) == {CONFIG_ERROR, AUTH_ERROR, CRASH_ERROR}


@needs_node
class TestTheHermeticSdk:
    def test_the_desktop_skill_check_reaches_the_sdk(self, tmp_path: Path) -> None:
        ran = _run(tmp_path)
        assert ran.record is not None
        assert ran.record["existsSyncName"] == "existsSyncWithoutDesktopSkills"

    def test_the_sdks_own_variables_are_cleared(self, tmp_path: Path) -> None:
        environ = {name: f"stray-{name}" for name in SDK_ENV_CLEARED}
        ran = _run(tmp_path, environ=environ, sdk_env=list(SDK_ENV_CLEARED))
        assert ran.record is not None
        assert ran.record["sdkEnv"] == dict.fromkeys(SDK_ENV_CLEARED)

    def test_the_init_line_names_the_skill_paths(self, tmp_path: Path) -> None:
        staged = "/staged/plugins/skills"
        ran = _run(tmp_path, request={**REQUEST, "options": {**REQUEST["options"], "bundledSkillsPath": staged}})
        assert ran.lines[0]["skillPaths"] == [staged]


def _skill(root: Path, name: str, *, says: str = "") -> Path:
    """A skill folder ``name`` under ``root`` whose ``SKILL.md`` names ``says``, so a case can tell two apart."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n{says}\n", encoding="utf-8")
    return folder


def _merging(tmp_path: Path, roots: list[Path], folder: Path) -> dict[str, Any]:
    """`REQUEST` with two or more ``roots`` for the host to copy into ``folder``, as `request` sends them."""
    options = {**REQUEST["options"], "bundledSkillsPath": str(folder)}
    return {**REQUEST, "skillRoots": [str(root) for root in roots], "options": options}


def _offered(folder: Path) -> dict[str, str | None]:
    """``{name: SKILL.md text, or None}`` of each entry in ``folder``; a missing folder or a link fails the case."""
    assert folder.is_dir(), f"the host made no skills folder at {folder}"
    assert not [entry for entry in folder.iterdir() if entry.is_symlink()], "a merged skill is a copy, not a link"
    return {
        entry.name: (entry / "SKILL.md").read_text(encoding="utf-8") if (entry / "SKILL.md").is_file() else None
        for entry in sorted(folder.iterdir())
    }


@needs_node
class TestTheSkillRoots:
    """Two or more skill roots, or one that is a skill, reach the SDK as one folder that the host fills
    (ADR 0023#only-offered-skills-reach)."""

    def test_two_roots_become_the_one_folder_the_sdk_gets(self, tmp_path: Path) -> None:
        _skill(tmp_path / "a", "alpha", says="from a")
        _skill(tmp_path / "a", "beta", says="from a")
        (tmp_path / "a" / "notes").mkdir()
        _skill(tmp_path / "b", "alpha", says="from b")
        solo = _skill(tmp_path / "solo", "gamma", says="one skill")
        folder = tmp_path / "home" / "skills"
        (folder / "stale").mkdir(parents=True)
        ran = _run(tmp_path, request=_merging(tmp_path, [tmp_path / "a", tmp_path / "b", solo], folder))
        assert ran.record is not None
        assert ran.record["options"]["bundledSkillsPath"] == str(folder)
        offered = _offered(folder)
        assert sorted(offered) == ["alpha", "beta", "gamma"]
        assert "from b" in (offered["alpha"] or "")
        assert "from a" in (offered["beta"] or "")

    def test_a_link_inside_a_skill_stays_a_link(self, tmp_path: Path) -> None:
        skill = _skill(tmp_path / "a", "alpha")
        (tmp_path / "shared.md").write_text("shared", encoding="utf-8")
        (skill / "shared.md").symlink_to(tmp_path / "shared.md")
        _skill(tmp_path / "b", "beta")
        folder = tmp_path / "home" / "skills"
        _run(tmp_path, request=_merging(tmp_path, [tmp_path / "a", tmp_path / "b"], folder))
        assert (folder / "alpha" / "shared.md").is_symlink()
        assert (folder / "alpha" / "shared.md").readlink().samefile(tmp_path / "shared.md")

    def test_a_skill_root_that_cannot_be_read_is_a_crash_before_the_sdk_starts(self, tmp_path: Path) -> None:
        _skill(tmp_path / "a", "alpha")
        folder = tmp_path / "home" / "skills"
        ran = _run(tmp_path, request=_merging(tmp_path, [tmp_path / "a", tmp_path / "missing"], folder))
        assert (ran.code, ran.lines[-1].get("kind")) == (1, CRASH_ERROR)
        assert ran.record is None

    async def test_two_plugins_on_tempdir_offer_both_skills(self, tmp_path: Path) -> None:
        """`PluginStep` on a local environment gives one root per source; the launch and the host merge them."""
        _skill(tmp_path / "src" / "a" / "skills", "alpha")
        _skill(tmp_path / "src" / "b" / "skills", "beta")
        sources = [str(tmp_path / "src" / "a"), str(tmp_path / "src" / "b")]
        async with conformance_environment(tmp_path / "replicate") as env:
            build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=frozenset())
            await PluginStep(StagedPlugins(sources=sources)).apply(env, build)
        config = DelegateAgentConfig(type="delegate")
        home = tmp_path / "home"
        spec = conformance_spec(
            config, workspace_cwd="/w", home=str(home), prompt="do it", skill_roots=build.skill_roots
        )
        sent = request(spec, config, DelegateSettings(), home_id="replicate")
        ran = _run(tmp_path, request={**sent, "options": {**sent["options"], "environment": "alpha"}})
        assert ran.record is not None
        assert sorted(_offered(Path(ran.record["options"]["bundledSkillsPath"]))) == ["alpha", "beta"]

    async def test_one_source_that_is_a_skill_on_tempdir_offers_it(self, tmp_path: Path) -> None:
        """A source that is one skill gives one root that holds ``SKILL.md``; the host copies it as one skill."""
        solo = _skill(tmp_path / "src", "solo")
        async with conformance_environment(tmp_path / "replicate") as env:
            build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=frozenset())
            await PluginStep(StagedPlugins(sources=[str(solo)])).apply(env, build)
        assert build.skill_roots == (str(solo),)
        config = DelegateAgentConfig(type="delegate")
        spec = conformance_spec(
            config, workspace_cwd="/w", home=str(tmp_path / "home"), prompt="do it", skill_roots=build.skill_roots
        )
        sent = request(spec, config, DelegateSettings(), home_id="replicate")
        ran = _run(tmp_path, request={**sent, "options": {**sent["options"], "environment": "alpha"}})
        assert ran.record is not None
        assert sorted(_offered(Path(ran.record["options"]["bundledSkillsPath"]))) == ["solo"]


def _host_list(name: str) -> list[str]:
    """The string literals of the host's ``const <name> = [...]``, with each ``...<array>`` spread in place."""
    found = re.search(rf"const {name} = \[(.*?)\];", HOST_SOURCE.decode(), re.DOTALL)
    assert found is not None, f"host.mjs declares no {name} array"
    items = re.findall(r'\.\.\.([A-Z_]+)|"([^"]+)"', found.group(1))
    return [value for spread, literal in items for value in (_host_list(spread) if spread else [literal])]


def test_the_host_clears_exactly_the_contract_names() -> None:
    assert tuple(_host_list("CLEARED")) == SDK_ENV_CLEARED


def test_the_host_reads_and_deletes_exactly_the_contract_credential_names() -> None:
    expected = tuple(name.removeprefix("DELEGATE_") for name in LIVE_CREDENTIAL_NAMES)
    assert tuple(_host_list("CREDENTIAL_NAMES")) == expected


def test_the_installed_sdk_still_reads_what_the_host_neutralizes() -> None:
    """The host copies SDK internals the SDK does not export; the installed bundle must still hold them."""
    entry = sdk_entry(os.environ, Path.cwd(), Path.home())
    if entry is None:
        pytest.skip("no @uipath/delegate-sdk is installed")
    version = json.loads((entry.parents[1] / "package.json").read_text(encoding="utf-8"))["version"]
    assert CONTRACT.version_range is not None
    if not CONTRACT.version_range.contains(version):
        pytest.skip(f"the installed @uipath/delegate-sdk {version} is outside the harness's range")
    bundle = entry.read_text(encoding="utf-8", errors="replace")
    assert [path for path in _host_list("DESKTOP_SKILL_DIRS") if path not in bundle] == []
    assert [name for name in SDK_ENV_CLEARED if f"process.env.{name}" not in bundle] == []
    assert "agentTypes" in bundle


def test_the_installed_sdk_reads_no_credential_name_the_host_deletes() -> None:
    """The host deletes the credential names before the SDK import; an SDK that read one would lose its auth."""
    entry = sdk_entry(os.environ, Path.cwd(), Path.home())
    if entry is None:
        pytest.skip("no @uipath/delegate-sdk is installed")
    names = "|".join(SCRUBBED)
    read = re.compile(rf"process\.env(?:\.(?:{names})\b|\[\s*[\"'`](?:{names})[\"'`]\s*\])")
    assert read.findall(entry.read_text(encoding="utf-8", errors="replace")) == []


def test_the_host_reads_exactly_the_contract_names() -> None:
    """JavaScript cannot import the Python tuple, so the source is read instead."""
    assert set(re.findall(r"process\.env\.([A-Z_]+)", HOST_SOURCE.decode())) == set(HOST_ENV_NAMES)


@pytest.fixture
def tool_pid(tmp_path: Path) -> Iterator[Path]:
    """Where the fake interop writes its tool's pid; the tool is killed however the case ends."""
    path = tmp_path / "tool.pid"
    yield path
    if _read(path) and _is_the_tool(int(_read(path))):
        os.kill(int(_read(path)), signal.SIGKILL)


def _ps(pid: int, field: str) -> str:
    found = subprocess.run(
        [PS, "-o", f"{field}=", "-p", str(pid)], stdin=subprocess.DEVNULL, capture_output=True, check=False
    )
    return found.stdout.decode().strip()


def _alive(pid: int) -> bool:
    """A zombie is dead: it runs nothing and waits only to be reaped."""
    state = _ps(pid, "stat")
    return bool(state) and not state.startswith("Z")


def _is_the_tool(pid: int) -> bool:
    """The pid may have been reused after the tool died, so only a live ``sleep`` is the tool."""
    return _alive(pid) and Path(_ps(pid, "comm")).name == TOOL_COMMAND


def _dies(pid: int) -> bool:
    for _ in range(DEAD_POLLS):
        if not _alive(pid):
            return True
        time.sleep(POLL_S)
    return not _alive(pid)


def _wait_for(path: Path) -> int:
    for _ in range(POLLS):
        if _read(path):
            return int(_read(path))
        time.sleep(POLL_S)
    raise AssertionError(f"the fake interop never started its tool: {path}")


def _tool_call() -> dict[str, Any]:
    event = {"type": "tool_call", "toolName": "ExecuteBashCommand", "toolId": "s/1", "toolArgs": {}}
    return {"event": {**event, "toolStatus": "pending"}}


@needs_node
@posix_sweep
class TestTheToolInItsOwnGroup:
    def test_sigint_to_the_whole_group_leaves_no_tool_and_exits_130(self, tmp_path: Path, tool_pid: Path) -> None:
        """The interop exits on the group's SIGINT and orphans the tool; the remembered group dies."""
        script = {"interop": True, "hang": True, "steps": [_tool_call()]}
        child = _spawn(tmp_path, entry=str(FAKE_SDK), environ={}, script=script)
        try:
            assert child.stdin is not None
            child.stdin.write(_stdin())
            child.stdin.close()
            tool = _wait_for(tool_pid)
            time.sleep(SETTLE_S)
            os.killpg(child.pid, signal.SIGINT)
            child.wait(timeout=WAIT_S)
            assert child.stdout is not None
            lines = _parsed(child.stdout.read())
        finally:
            _reap(child)
        assert child.returncode == 130
        assert _dies(tool), "the tool outlived the host"
        assert lines[-1]["type"] == "coder_eval/interrupted"
        assert lines[-1]["killedGroups"], "the host killed no remembered group"

    def test_a_turn_that_ends_leaves_no_tool(self, tmp_path: Path, tool_pid: Path) -> None:
        ran = _run(tmp_path, interop=True, delay_ms=1000, steps=[_tool_call()], result="done")
        assert (ran.code, ran.lines[-1]["type"]) == (0, RESULT_LINE)
        assert _dies(_wait_for(tool_pid)), "the tool outlived a turn that ended"

    def test_the_tool_is_dead_while_the_host_still_waits_in_destroy(self, tmp_path: Path, tool_pid: Path) -> None:
        script = {"interop": True, "delay_ms": 1000, "steps": [_tool_call()], "result": "done", "destroy": "hang"}
        child = _spawn(tmp_path, entry=str(FAKE_SDK), environ={}, script=script)
        try:
            assert child.stdin is not None
            child.stdin.write(_stdin())
            child.stdin.close()
            assert _dies(_wait_for(tool_pid)), "a hung destroy() kept the tool alive"
            assert child.poll() is None, "the host did not wait in destroy()"
        finally:
            _reap(child)


def _interrupted(tmp_path: Path, script: Mapping[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    """The host SIGINTed as a group once its turn has started; its exit code and its lines."""
    child = _spawn(tmp_path, entry=str(FAKE_SDK), environ={}, script={**script, "hang": True})
    try:
        assert child.stdin is not None
        assert child.stdout is not None
        child.stdin.write(_stdin())
        child.stdin.close()
        first = json.loads(child.stdout.readline())
        time.sleep(SETTLE_S)
        os.killpg(child.pid, signal.SIGINT)
        child.wait(timeout=WAIT_S)
        lines = [first, *_parsed(child.stdout.read())]
    finally:
        _reap(child)
    return child.returncode, lines


@needs_node
@posix_sweep
class TestTheInterrupt:
    def test_a_destroy_that_rejects_the_turn_is_still_an_interrupt(self, tmp_path: Path) -> None:
        code, lines = _interrupted(tmp_path, {"destroy": "reject"})
        assert (code, lines[-1]["type"]) == (130, "coder_eval/interrupted")
        assert ERROR_LINE not in [line["type"] for line in lines]

    def test_a_second_sigint_during_the_interrupt_writes_no_second_line(self, tmp_path: Path) -> None:
        child = _spawn(tmp_path, entry=str(FAKE_SDK), environ={}, script={"hang": True, "destroy": "hang"})
        try:
            assert child.stdin is not None
            assert child.stdout is not None
            child.stdin.write(_stdin())
            child.stdin.close()
            child.stdout.readline()
            time.sleep(SETTLE_S)
            os.killpg(child.pid, signal.SIGINT)
            time.sleep(SETTLE_S)
            os.killpg(child.pid, signal.SIGINT)
            time.sleep(SETTLE_S)
            os.killpg(child.pid, signal.SIGKILL)
            lines = _parsed(child.stdout.read())
        finally:
            _reap(child)
        assert [line["type"] for line in lines].count("coder_eval/interrupted") == 1

    def test_a_usage_entry_with_no_event_after_it_is_flushed_before_the_interrupt(self, tmp_path: Path) -> None:
        code, lines = _interrupted(tmp_path, {"steps": [{"usage": _usage(10)}]})
        assert code == 130
        assert [line["type"] for line in lines] == ["coder_eval/init", USAGE_LINE, "coder_eval/interrupted"]


@needs_node
class TestTheExit:
    def test_a_crash_after_a_burst_still_writes_its_error_line(self, tmp_path: Path) -> None:
        ran = _slow_run(tmp_path, burst=BURST, reject="send")
        assert (ran.code, ran.lines[-1]["type"]) == (1, ERROR_LINE)

    def test_a_result_after_a_burst_reaches_the_reader(self, tmp_path: Path) -> None:
        ran = _slow_run(tmp_path, burst=BURST, result="done")
        assert (ran.code, ran.lines[-1]["type"]) == (0, RESULT_LINE)

    def test_a_failure_before_stdin_halts_the_host(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, entry="")
        assert (ran.code, _types(ran), ran.lines[0]["kind"]) == (1, [ERROR_LINE], CONFIG_ERROR)

    def test_no_line_follows_the_error_line_while_stdout_drains(self, tmp_path: Path) -> None:
        ran = _slow_run(tmp_path, burst=BURST, throw_async=True)
        assert (ran.code, ran.lines[-1]["type"]) == (1, ERROR_LINE)
        assert RESULT_LINE not in _types(ran)

    def test_a_failure_after_the_result_is_not_an_error_line(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, destroy="unhandled", result="done")
        assert (ran.code, ran.lines[-1]["type"]) == (0, RESULT_LINE)
        assert ERROR_LINE not in _types(ran)
        assert b"coder_eval/host:" in ran.output


def _mid_turn_process(tmp_path: Path, cwd: Path, *, request: Mapping[str, Any], check: Callable[[int], bool]) -> bool:
    """``check`` over the pid of a ``sleep`` this test starts in ``cwd`` while the turn runs, in a
    session of its own, so only the cwd sweep can find it. The host's timer has looked before it
    starts and again before the turn ends, so the outcome never depends on the timer's phase. The
    process is killed when the case ends, however it ends."""
    go = tmp_path / "go"
    child = _spawn(tmp_path, entry=str(FAKE_SDK), environ={}, script={"await_file": str(go), "result": "done"})
    stray: subprocess.Popen[bytes] | None = None
    try:
        assert child.stdin is not None
        child.stdin.write(_stdin(request))
        child.stdin.close()
        for _ in range(POLLS):
            if (tmp_path / "record.json").exists():
                break
            time.sleep(POLL_S)
        time.sleep(SETTLE_S)
        stray = subprocess.Popen([TOOL_COMMAND, "60"], cwd=cwd, stdin=subprocess.DEVNULL, start_new_session=True)
        time.sleep(SETTLE_S)
        go.write_text("go", encoding="utf-8")
        child.communicate(timeout=WAIT_S)
        assert child.returncode == 0
        return check(stray.pid)
    finally:
        _reap(child)
        if stray is not None:
            stray.kill()
            stray.wait()


def _sleep_in(cwd: Path) -> subprocess.Popen[bytes]:
    cwd.mkdir(exist_ok=True)
    return subprocess.Popen([TOOL_COMMAND, "60"], cwd=cwd, stdin=subprocess.DEVNULL)


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.kill()
    process.wait()


@needs_node
class TestTheWorkspace:
    @posix_sweep
    def test_a_backgrounded_child_in_the_workspace_dies_with_the_turn(self, tmp_path: Path, tool_pid: Path) -> None:
        ran = _run(tmp_path, request=_workspace_request(tmp_path), interop="background", delay_ms=1500, result="done")
        assert (ran.code, ran.lines[-1]["type"]) == (0, RESULT_LINE)
        assert _dies(_wait_for(tool_pid)), "the backgrounded child outlived the turn"

    @posix_sweep
    def test_a_process_outside_the_workspace_is_left_alone(self, tmp_path: Path) -> None:
        """Started during the turn, so only its cwd spares it."""
        outside = tmp_path / "outside"
        outside.mkdir()
        assert _mid_turn_process(tmp_path, outside, request=_workspace_request(tmp_path), check=_alive), (
            "the sweep killed a process outside the workspace"
        )

    @posix_sweep
    def test_a_process_started_in_the_workspace_during_the_turn_is_killed(self, tmp_path: Path) -> None:
        request = _workspace_request(tmp_path)
        assert _mid_turn_process(tmp_path, tmp_path / "work", request=request, check=_dies), (
            "the cwd sweep left a process the turn started in the workspace"
        )

    @posix_sweep
    def test_a_process_that_started_before_the_host_is_left_alone(self, tmp_path: Path) -> None:
        request = _workspace_request(tmp_path)
        before = _sleep_in(tmp_path / "work")
        try:
            time.sleep(SETTLE_S)
            ran = _run(tmp_path, request=request, delay_ms=1500, result="done")
            assert ran.code == 0
            assert _alive(before.pid), "the sweep killed a process that was running before the host"
        finally:
            _stop(before)

    def test_no_workspace_is_no_sweep(self, tmp_path: Path) -> None:
        ran = _run(tmp_path, result="done")
        assert (ran.code, ran.lines[-1]["type"]) == (0, RESULT_LINE)

    @posix_sweep
    def test_a_failure_during_the_interrupt_is_not_an_error_line(self, tmp_path: Path) -> None:
        code, lines = _interrupted(tmp_path, {"destroy": "unhandled"})
        assert (code, lines[-1]["type"]) == (130, "coder_eval/interrupted")
        assert ERROR_LINE not in [line["type"] for line in lines]

    @posix_sweep
    def test_a_sigint_sweeps_the_workspace_too(self, tmp_path: Path, tool_pid: Path) -> None:
        script = {"interop": "background", "delay_ms": 1500, "hang": True}
        child = _spawn(tmp_path, entry=str(FAKE_SDK), environ={}, script=script)
        try:
            assert child.stdin is not None
            child.stdin.write(_stdin(_workspace_request(tmp_path)))
            child.stdin.close()
            tool = _wait_for(tool_pid)
            time.sleep(SETTLE_S)
            os.killpg(child.pid, signal.SIGINT)
            child.wait(timeout=WAIT_S)
        finally:
            _reap(child)
        assert child.returncode == 130
        assert _dies(tool), "the backgrounded child outlived the interrupt"
