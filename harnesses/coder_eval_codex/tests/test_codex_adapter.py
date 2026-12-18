"""`coder_eval_codex/adapter.py` driven in-process, over an in-memory reader and two line lists.

What the conformance suite cannot reach through a whole turn lives here: the skill copies' every
branch, the ``CODEX_HOME`` refusal, the login, the stderr tee, a turn whose app-server would not
start, and the order of the close and the cancel. The turns that spawn run the real SDK against
the fake app-server of `codex_conformance_body`, except the custom-provider case, which runs the
pinned `codex` against a local HTTP stub.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from functools import cached_property
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import create_autospec

import pytest
from codex_conformance_body import (
    CODEX_BODY,
    CODEX_TOOL_BODY,
    CODEX_TOOL_THEN_WAIT_BODY,
    FAKE_VERSION,
    SKILLS_SEEN_NAME,
)
from openai_codex import AsyncCodex, AsyncTurnHandle
from openai_codex.client import CodexClient
from openai_codex.models import AgentMessageDeltaNotification, Notification, UnknownNotification

from coder_eval.spi import LaunchSpec
from coder_eval.testing.conformance import credentials_message, host_turn_request, read_audit, write_fake_cli
from coder_eval_adapter import base
from coder_eval_codex import adapter
from coder_eval_codex.contract import AGENTS_SKILLS_SUBDIR, EXECUTABLE, THREAD_OPENED_NOTIFICATION
from coder_eval_codex.launch import build_launch, cli_bin_dir


KEY = "sk-not-a-real-key-0002"
SETTLE_SECONDS = 10.0
"""How long a case waits for a line the adapter writes."""


class Wire:
    """The protocol and stderr lines the adapter wrote, in order, and the reader it serves."""

    def __init__(self) -> None:
        self.out: list[dict[str, Any]] = []
        self.err: list[str] = []
        self.changed = asyncio.Event()

    @cached_property
    def reader(self) -> asyncio.StreamReader:
        """Built on first use, inside the case's loop: a sync case never needs one."""
        return asyncio.StreamReader()

    def protocol(self, text: str) -> None:
        self.out.append(json.loads(text))
        self.changed.set()

    def stderr(self, text: str) -> None:
        self.err.append(text)

    def send(self, message: dict[str, Any]) -> None:
        self.reader.feed_data(json.dumps(message).encode() + b"\n")

    def methods(self) -> list[str]:
        return [str(line.get("method")) for line in self.out]

    def turn_ends(self) -> list[dict[str, Any]]:
        return [line["params"] for line in self.out if line.get("method") == base.TURN_END]

    async def wait_for(self, found: Callable[[], bool], *, settle: float = SETTLE_SECONDS) -> None:
        async with asyncio.timeout(settle):
            while not found():
                self.changed.clear()
                await self.changed.wait()


def turn_request(spec: LaunchSpec, fake_dir: Path, *, turn: int = 1) -> dict[str, Any]:
    """The turn request the host builds for ``spec``, with the fake's directory first on PATH."""
    return host_turn_request(build_launch, spec, fake_dir=fake_dir, turn=turn)


def credentials(spec: LaunchSpec) -> dict[str, str]:
    """The values of the credentials message the host sends for ``spec``."""
    return credentials_message(build_launch(spec), spec, {})["values"]


async def serve(
    wire: Wire,
    request: dict[str, Any],
    *,
    credentials: dict[str, str] | None = None,
    during: Callable[[Wire], Awaitable[None]] | None = None,
    settle: float = SETTLE_SECONDS,
) -> int:
    """Serve one turn to its `TURN_END`, with ``during`` run once the request is in, then the end of input.

    A case that fails first cancels the adapter, which closes its client and the app-server with it.
    """
    codex = adapter.CodexAdapter(wire.protocol, wire.stderr)
    serving = asyncio.create_task(codex.serve(wire.reader))
    try:
        wire.send({"type": base.CREDENTIALS, "values": credentials or {}, "pinned": []})
        wire.send(request)
        if during is not None:
            await during(wire)
        await wire.wait_for(lambda: bool(wire.turn_ends()), settle=settle)
        wire.reader.feed_eof()
        return await asyncio.wait_for(serving, settle)
    finally:
        if not serving.done():
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def fake_dir(tmp_path: Path) -> Path:
    return tmp_path / "fake-bin"


@pytest.fixture
def turn_spec(
    spec: Callable[..., LaunchSpec], tmp_path: Path, workspace: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., LaunchSpec]:
    """A local spec over this case's workspace and HOME, whose launch names the fake by path.

    The launch's `cli_bin_dir` is the fake's directory, so the binary is ``fake-bin/codex``
    (``codex.exe`` on Windows, which `write_fake_cli` writes) and no PATH lookup is needed.
    """
    monkeypatch.setattr("coder_eval_codex.launch.cli_bin_dir", lambda: str(fake_dir))

    def make(**fields: Any) -> LaunchSpec:
        built = spec(home=str(tmp_path / "home"), **fields)
        return replace(built, workspace_cwd=str(workspace))

    return make


@pytest.fixture
def fake(fake_dir: Path) -> Callable[[str], Path]:
    def write(body: str) -> Path:
        write_fake_cli(fake_dir, EXECUTABLE, body=body, version=FAKE_VERSION)
        return fake_dir

    return write


@pytest.fixture(autouse=True)
def sdk_drain() -> Iterator[None]:
    """Whatever `prepare` did to the SDK's drain is undone after every case, as a new process would hold it."""
    yield
    CodexClient._start_stderr_drain_thread = adapter._SDK_DRAIN  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]


def _skill(root: Path, name: str, marker: str = "marker") -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / adapter.SKILL_FILE).write_text(marker, encoding="utf-8")
    return folder


def _copies(target: Path) -> dict[str, str]:
    """The ``SKILL.md`` text of each placed skill, read through a path that must be its own real path."""
    placed: dict[str, str] = {}
    for entry in target.iterdir():
        assert not entry.is_symlink()
        assert os.path.realpath(entry / adapter.SKILL_FILE) == str(entry / adapter.SKILL_FILE)
        placed[entry.name] = (entry / adapter.SKILL_FILE).read_text(encoding="utf-8")
    return placed


class TestTheSkillCopies:
    def test_each_skill_is_a_copy_of_the_first_root_that_offers_its_name(self, tmp_path: Path) -> None:
        _skill(tmp_path / "one", "a", marker="the first a")
        _skill(tmp_path / "one", "b")
        second_a = _skill(tmp_path / "two", "a", marker="the second a")
        wire, target = Wire(), tmp_path / "work" / AGENTS_SKILLS_SUBDIR
        adapter.CodexAdapter(wire.protocol, wire.stderr).offer_skills(
            [str(tmp_path / "one"), str(tmp_path / "two")], str(target)
        )
        assert _copies(target) == {"a": "the first a", "b": "marker"}
        (shadowed,) = wire.err
        assert shadowed.startswith(base.DIAGNOSTIC_PREFIX)
        assert str(second_a) in shadowed

    def test_a_root_that_is_a_skill_is_copied_under_its_folder_name(self, tmp_path: Path) -> None:
        solo = _skill(tmp_path, "solo")
        target = tmp_path / "work" / AGENTS_SKILLS_SUBDIR
        adapter.CodexAdapter(Wire().protocol, Wire().stderr).offer_skills([str(solo)], str(target))
        assert _copies(target) == {"solo": "marker"}

    def test_a_folder_without_a_skill_file_and_an_absent_root_offer_nothing(self, tmp_path: Path) -> None:
        (tmp_path / "one" / "not-a-skill").mkdir(parents=True)
        target = tmp_path / "work" / AGENTS_SKILLS_SUBDIR
        adapter.CodexAdapter(Wire().protocol, Wire().stderr).offer_skills(
            [str(tmp_path / "one"), str(tmp_path / "absent")], str(target)
        )
        assert not target.exists()

    @pytest.mark.parametrize("planted", ["file", "directory", "link"])
    def test_whatever_the_agent_put_at_a_skill_is_replaced(self, tmp_path: Path, planted: str) -> None:
        skill = _skill(tmp_path / "one", "a")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        place = tmp_path / "work" / AGENTS_SKILLS_SUBDIR / "a"
        place.parent.mkdir(parents=True)
        if planted == "file":
            place.write_text("mine", encoding="utf-8")
        elif planted == "directory":
            place.mkdir()
            (place / "planted.txt").write_text("mine", encoding="utf-8")
        else:
            place.symlink_to(elsewhere, target_is_directory=True)
        adapter.CodexAdapter(Wire().protocol, Wire().stderr).offer_skills([str(tmp_path / "one")], str(place.parent))
        assert _copies(place.parent) == {"a": "marker"}
        assert not (place / "planted.txt").exists()
        assert sorted(path.name for path in skill.iterdir()) == [adapter.SKILL_FILE]
        assert elsewhere.is_dir()

    def test_an_edit_of_the_copy_does_not_reach_the_staged_skill_or_the_next_turn(self, tmp_path: Path) -> None:
        skill = _skill(tmp_path / "one", "a")
        wire, target = Wire(), tmp_path / "work" / AGENTS_SKILLS_SUBDIR
        codex = adapter.CodexAdapter(wire.protocol, wire.stderr)
        codex.offer_skills([str(tmp_path / "one")], str(target))
        (target / "a" / adapter.SKILL_FILE).write_text("edited", encoding="utf-8")
        assert (skill / adapter.SKILL_FILE).read_text(encoding="utf-8") == "marker"
        codex.offer_skills([str(tmp_path / "one")], str(target))
        assert _copies(target) == {"a": "marker"}
        assert wire.err == []

    @pytest.mark.parametrize(
        ("broken", "named"),
        [("listing", "listing the staged skills"), ("target", "creating"), ("copy", "copying")],
    )
    def test_a_step_that_fails_raises_and_says_what_it_was_doing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str, named: str
    ) -> None:
        _skill(tmp_path / "one", "a")
        target = tmp_path / "work" / AGENTS_SKILLS_SUBDIR

        def refuse(*_: Any, **__: Any) -> Any:
            raise PermissionError("refused")

        if broken == "listing":
            monkeypatch.setattr(Path, "iterdir", refuse)
        elif broken == "target":
            target.parent.mkdir(parents=True)
            target.write_text("a file where the directory goes", encoding="utf-8")
        else:
            monkeypatch.setattr(adapter, "place_copy", refuse)
        with pytest.raises(RuntimeError, match=named):
            adapter.CodexAdapter(Wire().protocol, Wire().stderr).offer_skills([str(tmp_path / "one")], str(target))


class TestTheCodexHome:
    def test_it_is_made_and_one_that_exists_is_kept(self, tmp_path: Path) -> None:
        home = tmp_path / "home" / ".codex"
        adapter.make_codex_home(str(home))
        kept = home / "sessions" / "kept.jsonl"
        kept.parent.mkdir()
        kept.write_text("{}\n", encoding="utf-8")
        adapter.make_codex_home(str(home))
        assert kept.read_text(encoding="utf-8") == "{}\n"

    def test_a_home_that_cannot_be_made_raises_the_reason(self, tmp_path: Path) -> None:
        blocker = tmp_path / "home"
        blocker.write_text("a file where the HOME should be", encoding="utf-8")
        with pytest.raises(RuntimeError, match="could not create CODEX_HOME"):
            adapter.make_codex_home(str(blocker / ".codex"))


class TestSerialise:
    def test_a_model_payload_is_dumped_by_field_name(self) -> None:
        payload = AgentMessageDeltaNotification(delta="hi", itemId="m1", threadId="t1", turnId="u1")
        assert adapter.serialise(Notification(method="item/agentMessage/delta", payload=payload)) == {
            "method": "item/agentMessage/delta",
            "params": {"delta": "hi", "item_id": "m1", "thread_id": "t1", "turn_id": "u1"},
        }

    def test_an_unknown_notification_is_dumped_as_its_dataclass(self) -> None:
        payload = UnknownNotification(params={"anything": 1})
        assert adapter.serialise(Notification(method="new/thing", payload=payload)) == {
            "method": "new/thing",
            "params": {"params": {"anything": 1}},
        }


class TestTheLogin:
    async def test_a_login_the_server_refused_is_a_diagnostic_and_the_turn_proceeds(self) -> None:
        wire = Wire()
        client = create_autospec(AsyncCodex, instance=True)
        client.login_api_key.side_effect = RuntimeError("the server refused the key")
        await adapter.CodexAdapter(wire.protocol, wire.stderr).login(client, KEY)
        client.login_api_key.assert_awaited_once_with(KEY)
        (line,) = wire.err
        assert "login_api_key failed" in line

    async def test_a_run_with_no_key_does_not_log_in(self) -> None:
        client = create_autospec(AsyncCodex, instance=True)
        await adapter.CodexAdapter(Wire().protocol, Wire().stderr).login(client, None)
        client.login_api_key.assert_not_called()


class TestTheImport:
    def test_importing_the_module_patches_nothing(self) -> None:
        assert CodexClient._start_stderr_drain_thread is adapter._SDK_DRAIN  # pyright: ignore[reportPrivateUsage]
        assert adapter._SDK_DRAIN.__qualname__ == "CodexClient._start_stderr_drain_thread"  # pyright: ignore[reportPrivateUsage]

    def test_prepare_tees_the_drain(self) -> None:
        adapter.CodexAdapter(Wire().protocol, Wire().stderr).prepare()
        assert CodexClient._start_stderr_drain_thread is not adapter._SDK_DRAIN  # pyright: ignore[reportPrivateUsage]


class TestATurn:
    """A whole turn against the fake app-server, the SDK spawning it as the adapter would."""

    async def test_it_stores_the_thread_open_under_the_requests_method_and_tees_the_stderr(
        self, turn_spec: Callable[..., LaunchSpec], fake: Callable[[str], Path]
    ) -> None:
        wire = Wire()
        request = turn_request(turn_spec(), fake(CODEX_TOOL_BODY))
        assert await serve(wire, request) == 0
        assert wire.turn_ends()[0]["result"] == "completed"
        assert wire.methods()[:3] == [base.READY, base.INITIALIZED, THREAD_OPENED_NOTIFICATION]
        assert wire.out[2]["params"]["model"] == "gpt-fake"
        assert wire.err.count("fake app-server: one tool call") == 1
        assert wire.err.index("fake app-server: one tool call") < wire.err.index(f"{base.END_MARK_PREFIX} nonce-1")

    async def test_it_makes_codex_home_and_logs_in_only_with_a_key(
        self,
        turn_spec: Callable[..., LaunchSpec],
        fake: Callable[[str], Path],
        settings: Callable[..., Any],
        tmp_path: Path,
    ) -> None:
        fake_dir = fake(CODEX_BODY)
        logins: list[int] = []
        for key in (None, KEY):
            spec = turn_spec(harness_settings=settings(codex_api_key=key))
            wire = Wire()
            await serve(wire, turn_request(spec, fake_dir), credentials=credentials(spec))
            assert wire.turn_ends()[0]["result"] == "completed", wire.err
            received = [json.loads(line).get("method") for line in read_audit(fake_dir).stdin.splitlines()]
            logins.append(received.count("account/login/start"))
            if key is not None:
                assert read_audit(fake_dir).env["CODEX_API_KEY"] == key, "the app-server reads the key from its env"
        assert (tmp_path / "home" / ".codex").is_dir()
        assert logins == [0, 1]

    async def test_the_hosts_stop_sends_the_vendors_interrupt(
        self, turn_spec: Callable[..., LaunchSpec], fake: Callable[[str], Path]
    ) -> None:
        fake_dir = fake(CODEX_TOOL_THEN_WAIT_BODY)

        async def stop_after_the_tool(wire: Wire) -> None:
            await wire.wait_for(lambda: "item/completed" in wire.methods())
            wire.send({"type": base.STOP, "turn": 1, "attempt": 1})

        wire = Wire()
        await serve(wire, turn_request(turn_spec(), fake_dir), during=stop_after_the_tool)
        assert wire.turn_ends()[0]["result"] == "stopped"
        received = [json.loads(line).get("method") for line in read_audit(fake_dir).stdin.splitlines()]
        assert received[-1] == "turn/interrupt"
        assert wire.methods()[-1] == base.TURN_END

    async def test_an_app_server_that_will_not_start_ends_the_turn_with_its_stderr_once(
        self, turn_spec: Callable[..., LaunchSpec], fake: Callable[[str], Path]
    ) -> None:
        request = turn_request(turn_spec(), fake(CODEX_BODY))
        request["request"]["binary_argv"].append("--not-an-option")
        wire = Wire()
        await serve(wire, request)
        (ended,) = wire.turn_ends()
        refused = [line for line in wire.err if line.startswith("error: unexpected argument")]
        assert ended["result"] == "error"
        assert len(refused) == 1
        assert ended["error"].count(refused[0]) == 1


class TestTheSkillCopiesOfATurn:
    """The copies are there while the app-server discovers skills, and gone however the turn ends."""

    @staticmethod
    async def stop_after_the_tool(wire: Wire) -> None:
        await wire.wait_for(lambda: "item/completed" in wire.methods())
        wire.send({"type": base.STOP, "turn": 1, "attempt": 1})

    @pytest.mark.parametrize("ending", ["completed", "stopped", "error"])
    async def test_no_copy_is_left_after_the_turn(
        self,
        turn_spec: Callable[..., LaunchSpec],
        fake: Callable[[str], Path],
        tmp_path: Path,
        workspace: Path,
        ending: str,
    ) -> None:
        _skill(tmp_path / "staged", "a")
        spec = replace(turn_spec(), skill_roots=(str(tmp_path / "staged"),))
        fake_dir = fake(CODEX_TOOL_THEN_WAIT_BODY if ending == "stopped" else CODEX_BODY)
        request = turn_request(spec, fake_dir)
        if ending == "error":
            request["request"]["binary_argv"].append("--not-an-option")
        wire = Wire()
        await serve(wire, request, during=self.stop_after_the_tool if ending == "stopped" else None)
        assert wire.turn_ends()[0]["result"] == ending, wire.err
        if ending != "error":
            seen = json.loads((fake_dir / SKILLS_SEEN_NAME).read_text(encoding="utf-8"))
            assert seen == {"a": {"text": "marker", "link": False}}
        assert not (workspace / ".agents").exists()
        assert [line for line in wire.err if "skill copy" in line] == []

    async def test_a_folder_the_agent_made_beside_the_copies_stays(
        self, turn_spec: Callable[..., LaunchSpec], fake: Callable[[str], Path], tmp_path: Path, workspace: Path
    ) -> None:
        _skill(tmp_path / "staged", "a")
        mine = _skill(workspace / AGENTS_SKILLS_SUBDIR, "mine")
        spec = replace(turn_spec(), skill_roots=(str(tmp_path / "staged"),))
        wire = Wire()
        await serve(wire, turn_request(spec, fake(CODEX_BODY)))
        assert wire.turn_ends()[0]["result"] == "completed", wire.err
        assert sorted(path.name for path in (workspace / AGENTS_SKILLS_SUBDIR).iterdir()) == [mine.name]

    def test_a_copy_that_cannot_be_removed_is_a_diagnostic(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _skill(tmp_path / "one", "a")
        target = tmp_path / "work" / AGENTS_SKILLS_SUBDIR
        wire = Wire()
        codex = adapter.CodexAdapter(wire.protocol, wire.stderr)
        offered = codex.offer_skills([str(tmp_path / "one")], str(target))

        def refuse(*_: Any, **__: Any) -> None:
            raise PermissionError("refused")

        monkeypatch.setattr(adapter.shutil, "rmtree", refuse)
        codex.remove_skills(offered)
        (said,) = wire.err
        assert said.startswith(base.DIAGNOSTIC_PREFIX)
        assert str(target / "a") in said
        assert (target / "a").is_dir()


class TestTheCloseOrder:
    async def test_a_cancel_closes_the_client_before_it_cancels_the_read(self) -> None:
        """The read is a worker thread only the close wakes; a cancel first would strand it."""
        order: list[str] = []
        parked = asyncio.Event()
        client = create_autospec(AsyncCodex, instance=True)
        handle = create_autospec(AsyncTurnHandle, instance=True)

        async def close() -> None:
            order.append("close")

        async def stream() -> Any:
            parked.set()
            try:
                await asyncio.Event().wait()
            finally:
                order.append("read cancelled")
            yield

        client.close.side_effect = close
        handle.stream.side_effect = stream
        turn = base.Turn(turn_request_shape())
        streaming = asyncio.create_task(
            adapter.CodexAdapter(Wire().protocol, Wire().stderr).stream(turn, handle, client)
        )
        await asyncio.wait_for(parked.wait(), SETTLE_SECONDS)
        streaming.cancel()
        await asyncio.wait({streaming}, timeout=SETTLE_SECONDS)
        assert streaming.cancelled()
        assert order == ["close", "read cancelled"]
        handle.interrupt.assert_not_called()


def turn_request_shape() -> dict[str, Any]:
    """The fields `base.Turn` checks, for a case that drives one method of the adapter."""
    return {"turn": 1, "attempt": 1, "nonce": "n", "prompt": "p", "interrupt_seconds": 1.0}


REAL_TURN_SECONDS = 60.0
"""How long the pinned binary gets to send its request to the stub and give up on the stub's error."""

STUB_ERROR = b'{"error":{"message":"stub","type":"invalid_request_error"}}'
"""What the stub answers every request with: an error the binary does not retry."""

API_VERSION = "2025-04-01-preview"


class StubRequest(NamedTuple):
    path: str
    authorization: str | None


def start_stub(seen: list[StubRequest]) -> ThreadingHTTPServer:
    """A local endpoint that records each request and refuses it."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.reply()

        def do_POST(self) -> None:
            self.reply()

        def reply(self) -> None:
            seen.append(StubRequest(self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(STUB_ERROR)))
            self.end_headers()
            self.wfile.write(STUB_ERROR)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — the base class's name
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class TestTheCustomProviderOnTheRealBinary:
    """The pinned `codex` accepts the ``-c`` provider overrides and sends the turn to the custom endpoint.

    ``app-server-only`` takes the provider out of the thread options, so only the argv can route
    the request; openai-codex 0.167 refuses a turn whose provider only the thread names.
    """

    @pytest.mark.parametrize("thread_provider", [False, True], ids=["app-server-only", "app-server-and-thread"])
    async def test_the_turn_reaches_the_custom_endpoint_with_the_key(
        self,
        spec: Callable[..., LaunchSpec],
        settings: Callable[..., Any],
        tmp_path: Path,
        workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        thread_provider: bool,
    ) -> None:
        if cli_bin_dir() is None:
            pytest.skip("openai-codex-cli-bin is not installed")
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            monkeypatch.setenv(name, "http://127.0.0.1:9")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        seen: list[StubRequest] = []
        server = start_stub(seen)
        try:
            endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1"
            found = settings(codex_api_key=KEY, codex_base_url=endpoint, codex_api_version=API_VERSION)
            built = replace(
                spec(model="stub-model", home=str(tmp_path / "home"), harness_settings=found),
                workspace_cwd=str(workspace),
            )
            request = host_turn_request(build_launch, built)
            if not thread_provider:
                options = request["request"]["thread_options"]
                del options["model_provider"], options["config"]
            wire = Wire()
            await serve(wire, request, credentials=credentials(built), settle=REAL_TURN_SECONDS)
        finally:
            server.shutdown()
            server.server_close()
        routed = [r for r in seen if r.path.startswith("/v1/responses") and f"api-version={API_VERSION}" in r.path]
        assert routed, f"the stub saw {seen}; stderr: {wire.err[-5:]}"
        assert {r.authorization for r in routed} == {f"Bearer {KEY}"}
