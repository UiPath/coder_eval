"""The recording scrub, exercised where the unit suite runs it.

`coder_eval.testing.scrub` is the only thing between a real Claude turn and a committed fixture.
Each case here is one class of thing a fixture must never carry: the fragmented path, the same
path split between two threads at one block index, a whole path, a uuid, a provider-stamped id,
the ``system/init`` inventory, the account's rate-limit state, a host pid, an epoch, a
wall-clock stamp, a calendar date, a signature under any of its names and a credential.

Every value a case feeds in is fabricated. Where the RUNNING uid is what the scrub must match,
a case asks `os.getuid` rather than spelling one, so nothing here is green only on one machine.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any
from urllib.parse import quote

import pytest

from coder_eval.testing import STAMP, scrub
from coder_eval.testing.scrub import (
    FIXTURE_SKILLS,
    FIXTURE_TOOLS,
    HOST_FILE_TEXT,
    INIT_KEPT,
    PLATFORM_TEMP,
    SECRET_MARK,
    STAND_IN_EPOCH_MS,
    STAND_IN_ID_MARK,
    STAND_IN_SIGNATURE,
    STAND_IN_TIMESTAMP,
    STAND_IN_WORKSPACE,
    LeakError,
    masked_paths,
    refuse_leaks_in,
    scrub_stream,
)


OTHER_UID = 4242
"""A uid that is nobody's here. Where a case needs the RUNNING one it asks `os.getuid`, so that a
literal in this file can never be a host value and no case is green only where it was written."""

TEMP_DIR = "/var/folders/zz/fabricatedtokennotahostof0000gn"
"""A macOS temp root of the right SHAPE and none of the right bytes. It names no real machine."""

HOST_PATH = f"{TEMP_DIR}/T/coder_eval_hello_date_smoke_a1/app.py"
TEMP_LEAF = "fabricatedtokennotahostof0000gn"
SESSION = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
FRAGMENT_SIZE = 3
"""Short enough that no single fragment matches any leak pattern, which is the defect's shape."""

REASONING_BLOB = json.dumps(
    {
        "id": "rs_9fabricatedreasoningid0000",
        "type": "reasoning",
        "content": [],
        "encrypted_content": "gAAAA" + "Qx7" * 400,
    }
)
"""A provider's reasoning blob of the real SHAPE and none of the real bytes.

The ciphertext is account-scoped, which is why `STAND_IN_SIGNATURE` exists; the value here is
typed by hand, so nothing of any account's is republished to prove that the rule reaches it."""

HANDED_TO_THE_CHILD = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
"""A fabricated Azure-shaped key: undelimited hex, which is why no pattern can name one."""

SESSION_ID = "ses_9fabricatedsessionid0000"
CALL_ID = "call_9fabricatedcallid00000000"
ITEM_ID = "fc_9fabricateditemid000000000"
"""Three ids of the shape both new CLIs stamp — a prefix, an underscore and base62 — and of no run."""

DIGITLESS_CALL_ID = "call_FabricatedCallIdWithNoDigit"
"""A provider id whose random base62 body drew no digit, which one in about seventy of them does.

Codex's app-server passes the Responses API's own call ids through, and a live recording carried
two of this shape past a rule that asked every id for a digit."""
VERTEX_TOOL_ID = "toolu_vrtx_01FabricatedToolUseId0000"
"""A tool-use id that a model behind a cloud provider stamps, with the provider's segment."""

INIT = {
    "type": "system",
    "subtype": "init",
    "cwd": "/workspace",
    "session_id": SESSION,
    "uuid": "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff",
    "model": "claude-haiku-4-5-20251001",
    "permissionMode": "acceptEdits",
    "claude_code_version": "2.1.278",
    "mcp_servers": [],
    "tools": ["Task", "Bash", "FixtureToolOne", "FixtureToolTwo"],
    "skills": ["fixture-skill-one", "fixture-skill-two"],
    "slash_commands": ["fixture-command-one", "fixture-command-two"],
    "agents": ["fixture-agent"],
    "capabilities": {"fixture": True},
    "output_style": "default",
    "analytics_disabled": False,
    "memory_paths": [f"{TEMP_DIR}/T/CLAUDE.md"],
    "messaging_socket_path": f"{TEMP_DIR}/T/claude-{OTHER_UID}/socket",
}
"""A ``system/init`` of the real shape, built only from fabricated names: no host inventory here.

The names a real line carries are the whole reason `INIT_KEPT` is an allowlist, so writing them
into a test file to prove they are dropped would republish exactly what the allowlist removes."""

RATE_LIMIT = {
    "type": "rate_limit_event",
    "rate_limit_info": {
        "status": "allowed_warning",
        "resetsAt": 1773014400,
        "rateLimitType": "seven_day",
        "utilization": 0.71,
        "isUsingOverage": False,
        "unifiedWindows": {"seven_day": {"utilization": 0.71, "resetsAt": 1773014400}},
    },
}
"""The account's plan state, at second resolution, which is why the epoch rule cannot see it."""

HOOK_OUTPUT = (
    "Cloning repository: git@github.example.test:fabricated/marketplace.git\n"
    "✘ Failed to add marketplace: populate the GH_TOKEN environment variable\n"
)
"""What a host's own ``SessionStart`` hook printed, of the real shape and none of the real bytes.

Three leak patterns at once — a git remote, a credential name and a host — and every byte of it
is the recording machine's configuration rather than anything the turn produced."""


def _hook(subtype: str) -> dict[str, Any]:
    return _stdout(
        {
            "type": "system",
            "subtype": subtype,
            "hook_name": "SessionStart:startup",
            "hook_event": "SessionStart",
            "stdout": "",
            "stderr": HOOK_OUTPUT,
            "output": HOOK_OUTPUT,
            "session_id": SESSION,
        }
    )


def _host_read(path: str, text: str, *, tool_result: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """One Delegate ``ReadFile`` call and its result, as the host writes them."""
    call = {"type": "tool_call", "toolName": "ReadFile", "toolId": "read-1", "toolArgs": {"file_path": path}}
    result = {"type": "tool_result", "toolName": "ReadFile", "toolId": "read-1", "toolStatus": "completed"}
    return [_stdout(call), _stdout({**result, "toolResult": {"content": text, **(tool_result or {})}})]


def _stdout(payload: Mapping[str, Any]) -> dict[str, Any]:
    return _at("2026-03-03T20:17:40", payload)


def _at(stamp: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    line = json.dumps(payload, separators=(",", ":"))
    return {"t": stamp, "turn": 1, "attempt": 1, "src": "stdout", "line": line, "recorded_at": None}


def _ms(stamp: str) -> int:
    """One naive-UTC instant as the epoch milliseconds a CLI would have embedded for it."""
    return int((datetime.fromisoformat(stamp) - datetime(1970, 1, 1)).total_seconds() * 1000)  # noqa: DTZ001 — naive UTC, the one stamp basis


def _delta(index: int, field: str, piece: str, parent: str | None = None) -> dict[str, Any]:
    event = {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", field: piece}}
    return _stdout({"type": "stream_event", "event": event, "session_id": SESSION, "parent_tool_use_id": parent})


def _edge(kind: str, index: int, parent: str | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {"type": kind, "index": index}
    if kind == "content_block_start":
        event["content_block"] = {"type": "tool_use", "input": {}}
    return _stdout({"type": "stream_event", "event": event, "session_id": SESSION, "parent_tool_use_id": parent})


def _pieces(text: str) -> list[str]:
    return [text[at : at + FRAGMENT_SIZE] for at in range(0, len(text), FRAGMENT_SIZE)] or [""]


def _block(index: int, field: str, text: str, parent: str | None = None) -> list[dict[str, Any]]:
    """One content block as the CLI writes it: a start, a fragment every few characters, a stop."""
    return [
        _edge("content_block_start", index, parent),
        *[_delta(index, field, piece, parent) for piece in _pieces(text)],
        _edge("content_block_stop", index, parent),
    ]


def _scrub(
    tmp_path: Path,
    records: list[dict[str, Any]],
    *,
    paths: Mapping[str, str] | None = None,
    secrets: Sequence[str] = (),
) -> list[str]:
    source = tmp_path / "stream.jsonl"
    source.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    destination = tmp_path / "fixture.jsonl"
    scrub_stream(source, destination, paths=masked_paths(tmp_path) if paths is None else paths, secrets=secrets)
    return destination.read_text(encoding="utf-8").splitlines()


def _payloads(lines: list[str]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for text in lines:
        line = json.loads(text).get("line")
        if isinstance(line, str) and line.startswith("{"):
            found.append(json.loads(line))
    return found


def _rejoined(lines: list[str], field: str = "partial_json") -> str:
    """Every fragment of the stream joined back, which is what any real consumer of it does."""
    pieces: list[str] = []
    for payload in _payloads(lines):
        event = payload.get("event", {})
        if event.get("type") == "content_block_delta":
            pieces.append(str(event.get("delta", {}).get(field, "")))
    return "".join(pieces)


def _by_thread(lines: list[str], field: str = "partial_json") -> dict[tuple[str | None, int], str]:
    """The fragments joined the way a consumer that separates by thread joins them."""
    found: dict[tuple[str | None, int], str] = {}
    for payload in _payloads(lines):
        event = payload.get("event", {})
        if event.get("type") != "content_block_delta":
            continue
        key = (payload.get("parent_tool_use_id"), int(event["index"]))
        found[key] = found.get(key, "") + str(event.get("delta", {}).get(field, ""))
    return found


def _masks(tmp_path: Path) -> dict[str, str]:
    return masked_paths(tmp_path, TEMP_DIR)


def _frames(traceback: TracebackType | None) -> list[FrameType]:
    """Every frame pytest would print the locals of, innermost last."""
    found: list[FrameType] = []
    while traceback is not None:
        found.append(traceback.tb_frame)
        traceback = traceback.tb_next
    return found


def _spelling(value: object) -> str:
    """One local as pytest renders it, which is what a secret would be printed as."""
    try:
        return repr(value)
    except Exception:  # noqa: BLE001 — a repr that raises prints nothing, so it hides nothing
        return ""


class TestTheFragmentedPath:
    """The defect that shipped: a path no single line carries and every reader gets back."""

    def test_a_path_streamed_in_fragments_is_scrubbed_as_the_text_it_joins_to(self, tmp_path: Path) -> None:
        records = _block(1, "partial_json", json.dumps({"file_path": HOST_PATH}))
        lines = _scrub(tmp_path, records, paths=_masks(tmp_path))
        rejoined = _rejoined(lines)
        assert "/var/folders" not in rejoined
        assert TEMP_LEAF not in rejoined
        assert json.loads(rejoined)["file_path"].endswith("/app.py")

    def test_the_rewritten_block_is_spread_back_over_the_fragments_it_arrived_in(self, tmp_path: Path) -> None:
        """A rewrite that stuffed the text into one delta would keep the count and lose the shape."""
        records = _block(1, "partial_json", json.dumps({"file_path": HOST_PATH}))
        lines = _scrub(tmp_path, records, paths=_masks(tmp_path))
        deltas = [
            payload["event"]
            for payload in _payloads(lines)
            if payload.get("event", {}).get("type") == "content_block_delta"
        ]
        assert len(deltas) == len(records) - 2
        assert {event["index"] for event in deltas} == {1}
        pieces = [str(event["delta"]["partial_json"]) for event in deltas]
        rejoined = "".join(pieces)
        assert STAND_IN_WORKSPACE in rejoined, "the joined text is what the mask reached"
        assert max(len(piece) for piece in pieces) <= -(-len(rejoined) // len(pieces))

    def test_a_fragmented_path_the_mask_never_reaches_fails_the_recording(self, tmp_path: Path) -> None:
        """No single line matches a pattern here, which is why a per-line gate let the defect ship."""
        records = _block(1, "partial_json", json.dumps({"file_path": HOST_PATH}))
        source = tmp_path / "raw.jsonl"
        source.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
        assert all("/var/folders" not in text for text in source.read_text(encoding="utf-8").splitlines())
        with pytest.raises(LeakError, match="a platform temp root"):
            _scrub(tmp_path, records, paths={})

    def test_two_threads_at_one_index_keep_their_own_text(self, tmp_path: Path) -> None:
        """Keyed by index alone, both threads' fragments land in one run and join to nonsense.

        Nothing contiguous is left for the mask to reach or for a pattern to match, so the gate
        reports clean and every consumer that splits by thread gets the host path back whole.
        """
        main, sub = json.dumps({"file_path": HOST_PATH}), json.dumps({"command": "ls -la"})
        records = [_edge("content_block_start", 0), _delta(0, "partial_json", _pieces(main)[0])]
        records.append(_edge("content_block_start", 0, "toolu_sub"))
        for one, two in zip(_pieces(main)[1:], _pieces(sub), strict=False):
            records += [_delta(0, "partial_json", one), _delta(0, "partial_json", two, "toolu_sub")]
        records += [_delta(0, "partial_json", piece) for piece in _pieces(main)[1 + len(_pieces(sub)) :]]
        records += [_edge("content_block_stop", 0, "toolu_sub"), _edge("content_block_stop", 0)]
        threads = _by_thread(_scrub(tmp_path, records, paths=_masks(tmp_path)))
        assert TEMP_DIR not in threads[(None, 0)]
        assert json.loads(threads[(None, 0)])["file_path"].endswith("/app.py")
        assert json.loads(threads[("toolu_sub", 0)])["command"] == "ls -la"

    def test_an_index_reopened_before_it_closed_fails_the_recording(self, tmp_path: Path) -> None:
        """One thread, one index, two starts: the fragments after the second cannot be attributed."""
        records = [_edge("content_block_start", 0), _delta(0, "partial_json", "{}"), _edge("content_block_start", 0)]
        with pytest.raises(LeakError, match="reopened"):
            _scrub(tmp_path, records, paths=_masks(tmp_path))


class TestWholeLines:
    @pytest.mark.skipif(os.name == "nt", reason="the scrub masks a POSIX recording host's paths")
    def test_a_plain_path_is_masked(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "system", "subtype": "status", "cwd": str(tmp_path / "workspace")})]
        lines = _scrub(tmp_path, records)
        assert _payloads(lines)[0]["cwd"] == "/workspace/workspace"

    @pytest.mark.skipif(os.name == "nt", reason="Claude Code's claude-<uid> directory exists on POSIX only")
    def test_a_project_directory_named_after_the_working_directory_is_masked(self, tmp_path: Path) -> None:
        """Claude Code flattens a cwd into a name with every ``/`` AND every ``_`` turned into ``-``."""
        root = f"{TEMP_DIR}/T/coder_eval_claude_subagent_test_a96v"
        flattened = root.replace("/", "-").replace("_", "-")
        named = f"/private/tmp/claude-{os.getuid()}{flattened}/tasks/a.output"
        records = [_stdout({"type": "user", "output_file": named})]
        payload = _payloads(_scrub(tmp_path, records, paths=masked_paths(tmp_path, root)))[0]
        assert payload["output_file"] == "/workspace/claude-uid-workspace/tasks/a.output"

    @pytest.mark.skipif(os.name == "nt", reason="the scrub masks a POSIX recording host's paths")
    def test_a_percent_encoded_path_is_masked(self, tmp_path: Path) -> None:
        """A CLI that names a folder after the working directory writes every ``/`` as ``%2F``."""
        named = f"{tmp_path}/grok-home/sessions/{quote(str(tmp_path / 'ws'), safe='')}/a.log"
        records = [_stdout({"type": "tool_call_update", "rawOutput": {"output_file": named}})]
        payload = _payloads(_scrub(tmp_path, records))[0]
        assert payload["rawOutput"]["output_file"] == "/workspace/grok-home/sessions/%2Fworkspace%2Fws/a.log"

    def test_a_colon_before_an_escape_is_not_a_windows_path(self, tmp_path: Path) -> None:
        """``step-01.txt:\\n`` reads as a drive letter to any pattern that only wants ``X:\\``."""
        text = "Now continue with step-01.txt:\nand then the next one."
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        assert _payloads(_scrub(tmp_path, records))[0]["message"]["content"][0]["text"] == text

    def test_a_uuid_gets_one_stable_stand_in_and_two_uuids_get_two(self, tmp_path: Path) -> None:
        other = "11111111-2222-4333-8444-555555555555"
        records = [_stdout({"type": "user", "session_id": SESSION, "uuid": SESSION, "parent": other})]
        payload = _payloads(_scrub(tmp_path, records))[0]
        assert payload["session_id"] == payload["uuid"] == "00000000-0000-4000-8000-000000000000"
        assert payload["parent"] == "00000000-0000-4000-8000-000000000001"

    def test_scrubbing_an_already_scrubbed_stream_changes_nothing(self, tmp_path: Path) -> None:
        """A stand-in must not be renumbered, or a second pass would rewrite every id it sees."""
        records = [_stdout({"type": "user", "session_id": SESSION, "uuid": SESSION})]
        once = _scrub(tmp_path, records)
        twice = _scrub(tmp_path, [json.loads(text) for text in once])
        assert once == twice

    def test_a_host_pid_gets_a_stand_in(self, tmp_path: Path) -> None:
        records = [{"t": "x", "turn": 1, "attempt": 1, "src": "runner", "event": "process_spawned", "pid": 74760}]
        assert json.loads(_scrub(tmp_path, records)[0])["pid"] == 4000

    def test_the_stamps_are_respaced_evenly(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "system", "subtype": "status"}) for _ in range(3)]
        stamps = [json.loads(text)["t"] for text in _scrub(tmp_path, records)]
        assert stamps == ["2026-01-15T09:00:00", "2026-01-15T09:00:00.100000", "2026-01-15T09:00:00.200000"]

    def test_an_embedded_epoch_keeps_its_place_between_the_lines_it_arrived_between(self, tmp_path: Path) -> None:
        """Re-stamping a line and re-stamping a stamp it carries are one operation, not two.

        A `CLI_EPOCH_MS` decoder reads its generation windows from the embedded stamps while the
        turn bracket comes from ``t``. A stamp given a ladder of its own runs past the last line
        as soon as a stream carries more stamps than lines, and the recorded turn then replays
        with its four wall-clock buckets over-tiling by that much (arch#values-records).
        """
        records = [
            _at("2026-03-03T20:17:40", {"type": "step_start", "timestamp": _ms("2026-03-03T20:17:40.400")}),
            _at("2026-03-03T20:17:41", {"type": "tool", "start": _ms("2026-03-03T20:17:40.500")}),
            _at("2026-03-03T20:17:42", {"type": "step_finish", "timestamp": _ms("2026-03-03T20:17:41.900")}),
        ]
        payloads = _payloads(_scrub(tmp_path, records))
        first, tool, last = payloads[0]["timestamp"], payloads[1]["start"], payloads[2]["timestamp"]
        assert STAND_IN_EPOCH_MS < first < tool < last < STAND_IN_EPOCH_MS + 200
        assert first < STAND_IN_EPOCH_MS + 100 <= last

    def test_a_stored_t_written_with_a_z_still_places_an_embedded_epoch(self, tmp_path: Path) -> None:
        """The run store writes ``t`` with a ``Z`` (arch#values-records); the ladder reads it as naive UTC."""
        records = [
            _at("2026-03-03T20:17:40Z", {"type": "step_start", "timestamp": _ms("2026-03-03T20:17:40.400")}),
            _at("2026-03-03T20:17:41Z", {"type": "step_finish", "timestamp": _ms("2026-03-03T20:17:41.400")}),
        ]
        payloads = _payloads(_scrub(tmp_path, records))
        assert STAND_IN_EPOCH_MS < payloads[0]["timestamp"] < STAND_IN_EPOCH_MS + 100 <= payloads[1]["timestamp"]


class TestTheHostInventory:
    def test_the_init_line_keeps_only_what_the_decoder_and_the_live_cases_read(self, tmp_path: Path) -> None:
        payload = _payloads(_scrub(tmp_path, [_stdout(INIT)]))[0]
        assert payload["session_id"] == "00000000-0000-4000-8000-000000000000"
        assert payload["model"] == INIT["model"]
        assert payload["permissionMode"] == INIT["permissionMode"]
        assert payload["claude_code_version"] == INIT["claude_code_version"]
        assert set(payload) == {*INIT_KEPT, "tools", "skills"}
        assert not {"slash_commands", "agents", "capabilities", "output_style", "analytics_disabled"} & set(payload)
        assert not {"memory_paths", "messaging_socket_path"} & set(payload)

    def test_the_init_line_still_fills_applied_skills_and_mcp_tools(self, tmp_path: Path) -> None:
        payload = _payloads(_scrub(tmp_path, [_stdout(INIT)]))[0]
        assert payload["tools"] == list(FIXTURE_TOOLS)
        assert payload["skills"] == list(FIXTURE_SKILLS)
        assert [name for name in payload["tools"] if name.startswith("mcp__")]

    def test_the_handshake_reply_is_dropped(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "control_response", "response": {"commands": ["ultrareview"]}})]
        records.append(_stdout({"type": "system", "subtype": "status"}))
        assert len(_scrub(tmp_path, records)) == 1

    def test_a_handshake_written_with_spaces_is_still_dropped(self, tmp_path: Path) -> None:
        """The old check matched a substring, so any whitespace variation defeated it."""
        record = _stdout({"type": "control_response", "response": {}})
        record["line"] = json.dumps({"type": "control_response", "response": {}})
        assert _scrub(tmp_path, [record]) == []

    def test_the_accounts_rate_limit_state_is_dropped(self, tmp_path: Path) -> None:
        """Which window the plan is in and how much of it is spent is account state, not a turn."""
        records = [_stdout(RATE_LIMIT), _stdout({"type": "system", "subtype": "status"})]
        lines = _scrub(tmp_path, records)
        assert len(lines) == 1
        assert _payloads(lines)[0]["subtype"] == "status"

    def test_a_rate_limit_line_that_survived_fails_the_recording(self, tmp_path: Path) -> None:
        """The gate refuses it too, so a fixture written before this rule cannot sit in the tree."""
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": "isUsingOverage"}]}})]
        with pytest.raises(LeakError, match="an account's rate-limit state"):
            _scrub(tmp_path, records)

    @pytest.mark.parametrize("subtype", ["hook_started", "hook_progress", "hook_response"])
    def test_what_a_session_start_hook_of_the_host_printed_is_dropped(self, tmp_path: Path, subtype: str) -> None:
        """A machine's managed hook runs inside every live turn and republishes its own output.

        Three of these went into one Claude dialog recording and the gate refused all three; the
        decoder answers nothing for any ``system`` subtype but ``init``, so dropping them changes
        no replay.
        """
        records = [_hook(subtype), _stdout({"type": "system", "subtype": "status"})]
        lines = _scrub(tmp_path, records)
        assert len(lines) == 1
        assert _payloads(lines)[0]["subtype"] == "status"

    def test_a_stdout_line_that_is_not_a_json_object_is_dropped(self, tmp_path: Path) -> None:
        """An SDK's console chatter on the protocol pipe names the host's loopback port.

        The Delegate SDK prints ``Interop spawned at http://localhost:<port>`` on stdout, and the
        gate refuses a recording that holds it. No decoder reads a stdout line that is not a JSON
        object, so dropping one changes no replay.
        """
        chatter = {**_stdout({}), "line": "[DelegateAgent] Interop spawned at http://localhost:60559"}
        lines = _scrub(tmp_path, [chatter, _stdout({"type": "done"})])
        assert [json.loads(text)["line"] for text in lines] == ['{"type":"done"}']

    def test_a_json_object_after_leading_whitespace_is_kept(self, tmp_path: Path) -> None:
        """A decoder reads the line with `json.loads`, which skips the whitespace, so the scrub must too."""
        spaced = {**_stdout({}), "line": ' {"type":"done"}'}
        assert [json.loads(text)["line"] for text in _scrub(tmp_path, [spaced])] == [' {"type":"done"}']

    def test_a_read_of_a_host_file_outside_the_run_keeps_its_call_and_loses_its_text(self, tmp_path: Path) -> None:
        """The desktop app's own skill document quotes ``/Users/...`` and the gate refused it.

        What the host has installed is its inventory, not the run's; the call and its status stay,
        so a replay counts the same tool. The SDK returns the file under ``attachments`` too, and
        the skill's catalogue entry under ``metadata``.
        """
        extra = {"responseType": "success", "attachments": [{"content": "/Users/x"}], "metadata": {"skill": "fs"}}
        records = _host_read(
            "/Applications/Fabricated.app/skills/SKILL.md", "paths look like /Users/...", tool_result=extra
        )
        payloads = _payloads(_scrub(tmp_path, records))
        assert payloads[0]["toolArgs"]["file_path"] == "/Applications/Fabricated.app/skills/SKILL.md"
        assert payloads[1]["toolResult"] == {"responseType": "success", "content": HOST_FILE_TEXT}
        assert payloads[1]["toolStatus"] == "completed"

    def test_a_failed_host_read_keeps_the_status_the_decoder_reads(self, tmp_path: Path) -> None:
        """The decoder reads a call's status from ``responseType``: losing it replays an error as a success."""
        records = _host_read(
            "/Applications/Fabricated.app/SKILL.md", "no /Users/ here", tool_result={"responseType": "error"}
        )
        assert _payloads(_scrub(tmp_path, records))[1]["toolResult"] == {
            "responseType": "error",
            "content": HOST_FILE_TEXT,
        }

    def test_a_host_read_with_no_text_content_gets_the_stand_in_too(self, tmp_path: Path) -> None:
        """With no ``content`` string, the decoder quotes the whole result, so only the status survives."""
        call, result = _host_read("/Applications/Fabricated.app/SKILL.md", "")
        payload = {**json.loads(result["line"]), "toolResult": {"lines": ["/Users/x"], "responseType": "rejected"}}
        records = [call, {**result, "line": json.dumps(payload)}]
        assert _payloads(_scrub(tmp_path, records))[1]["toolResult"] == {
            "responseType": "rejected",
            "content": HOST_FILE_TEXT,
        }

    def test_a_path_that_only_shares_a_root_s_prefix_is_outside_the_run(self, tmp_path: Path) -> None:
        records = _host_read("/opt/run-sibling/SKILL.md", "host text")
        payloads = _payloads(_scrub(tmp_path, records, paths={"/opt/run": STAND_IN_WORKSPACE}))
        assert payloads[1]["toolResult"]["content"] == HOST_FILE_TEXT

    @pytest.mark.skipif(os.name == "nt", reason="the scrub masks a POSIX recording host's paths")
    def test_a_read_inside_the_run_keeps_its_text(self, tmp_path: Path) -> None:
        payloads = _payloads(_scrub(tmp_path, _host_read(f"{tmp_path}/app.py", "print('hi')")))
        assert payloads[1]["toolResult"] == {"content": "print('hi')"}

    def test_a_host_read_is_at_the_scrub_s_fixed_point(self, tmp_path: Path) -> None:
        records = _host_read("/Applications/Fabricated.app/skills/SKILL.md", "paths look like /Users/...")
        once = _scrub(tmp_path, records)
        again = _scrub(tmp_path, [json.loads(text) for text in once])
        assert again == once

    def test_a_stderr_line_that_is_not_json_is_kept(self, tmp_path: Path) -> None:
        """The rule is the protocol pipe only: stderr is prose, and the committed Pi streams carry one."""
        warning = {**_stdout({}), "src": "stderr", "line": "(node:1) ExperimentalWarning: localStorage"}
        assert [json.loads(text)["src"] for text in _scrub(tmp_path, [warning])] == ["stderr"]

    def test_a_system_subtype_that_is_not_a_hook_is_kept(self, tmp_path: Path) -> None:
        """The rule is the ``hook_`` family and not every ``system`` line, nor every name that
        begins with the word: the committed recordings carry ``status`` and ``thinking_tokens``
        and must re-scrub byte for byte."""
        records = [_stdout({"type": "system", "subtype": name}) for name in ("status", "thinking_tokens", "hooks")]
        assert [payload["subtype"] for payload in _payloads(_scrub(tmp_path, records))] == [
            "status",
            "thinking_tokens",
            "hooks",
        ]


class TestTheIdentifiersBesideTheText:
    def test_a_thinking_signature_is_replaced(self, tmp_path: Path) -> None:
        """Its protobuf embeds the recording account's organisation id, which no uuid rule reaches."""
        block = {"type": "thinking", "thinking": "hmm", "signature": "ErUBCkYIBRgCKkB" + "x" * 600}
        payload = _payloads(_scrub(tmp_path, [_stdout({"type": "assistant", "message": {"content": [block]}})]))[0]
        assert payload["message"]["content"][0]["signature"] == STAND_IN_SIGNATURE

    def test_an_epoch_stamp_is_replaced(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "system", "subtype": "task_updated", "patch": {"end_time": 1772569066773}})]
        assert _payloads(_scrub(tmp_path, records))[0]["patch"]["end_time"] == STAND_IN_EPOCH_MS

    def test_an_epoch_second_stamp_joins_the_ladder_the_lines_are_on(self, tmp_path: Path) -> None:
        """Codex stamps a turn's own ``started_at`` and ``completed_at`` in epoch SECONDS.

        Left alone they keep the recording's real clock beside a ``t`` respaced from `STAMP`,
        which is the two-clocks file that the stand-in for Claude's ``timestamp`` retired.
        """
        opened = {"id": "turn-1", "started_at": _ms("2026-03-03T20:17:40") // 1000}
        closed = {**opened, "completed_at": _ms("2026-03-03T20:17:42") // 1000}
        records = [
            _at("2026-03-03T20:17:40.050", {"method": "turn/started", "params": {"turn": opened}}),
            _at("2026-03-03T20:17:41", {"method": "item/started", "params": {}}),
            _at("2026-03-03T20:17:42.050", {"method": "turn/completed", "params": {"turn": closed}}),
        ]
        payloads = _payloads(_scrub(tmp_path, records))
        started = payloads[0]["params"]["turn"]["started_at"]
        completed = payloads[2]["params"]["turn"]["completed_at"]
        base = STAND_IN_EPOCH_MS // 1000
        assert base <= started <= completed <= base + 1, (started, completed)

    def test_a_seconds_stamp_beside_millisecond_stamps_is_at_the_scrub_s_fixed_point(self, tmp_path: Path) -> None:
        """A seconds stamp read back to a whole second lands in another gap on a second scrub.

        Sharing the millisecond ladder, it would then move the millisecond stamp that shared its gap,
        and a committed recording would fail the fixed-point gate (Codex's ``thread_opened``).
        """
        seconds = _ms("2026-03-03T20:17:41") // 1000
        thread = {"id": "t", "created_at": seconds, "recency_at": seconds}
        records = [
            _at("2026-03-03T20:17:40", {"method": "a", "params": {}}),
            _at("2026-03-03T20:17:40.100", {"method": "b", "params": {}}),
            _at("2026-03-03T20:17:40.200", {"method": "c", "params": {"thread": thread}}),
            _at("2026-03-03T20:17:41.500", {"method": "d", "params": {"at": _ms("2026-03-03T20:17:40.900")}}),
        ]
        once = _scrub(tmp_path, records)
        assert _scrub(tmp_path, [json.loads(text) for text in once]) == once
        assert _payloads(once)[2]["params"]["thread"]["recency_at"] == STAND_IN_EPOCH_MS // 1000

    def test_a_count_in_the_epoch_second_range_under_another_name_is_left_alone(self, tmp_path: Path) -> None:
        """The rule is the stamp's own name as well as its size: a large count is not a clock."""
        records = [_stdout({"method": "x", "params": {"size_bytes": 1772608238, "started_at": "not a number"}})]
        assert _payloads(_scrub(tmp_path, records))[0]["params"] == {
            "size_bytes": 1772608238,
            "started_at": "not a number",
        }

    def test_a_token_count_is_not_mistaken_for_an_epoch(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "assistant", "message": {"usage": {"input_tokens": 27362}}})]
        assert _payloads(_scrub(tmp_path, records))[0]["message"]["usage"]["input_tokens"] == 27362

    def test_the_cli_s_own_wall_clock_stamp_is_replaced(self, tmp_path: Path) -> None:
        """``t`` is respaced from a fixed basis, so an embedded stamp that kept the real clock disagreed."""
        records = [_stdout({"type": "assistant", "timestamp": "2026-03-03T21:22:32.550Z", "message": {}})]
        assert _payloads(_scrub(tmp_path, records))[0]["timestamp"] == STAND_IN_TIMESTAMP

    def test_a_calendar_date_in_a_path_becomes_the_stamp_s_date(self, tmp_path: Path) -> None:
        path = "/workspace/.codex/sessions/2031/04/05/rollout-2031-04-05T15-30-30-x.jsonl"
        stand_in = STAMP.strftime("/workspace/.codex/sessions/%Y/%m/%d/rollout-%Y-%m-%dT15-30-30-x.jsonl")
        records = [_stdout({"method": "thread", "params": {"path": path, "note": "due 2031-04-05"}})]
        params = _payloads(_scrub(tmp_path, records))[0]["params"]
        assert (params["path"], params["note"]) == (stand_in, STAMP.strftime("due %Y-%m-%d"))

    def test_a_date_that_ends_a_name_is_part_of_the_name(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "system", "anthropic_version": "bedrock-2023-05-31"})]
        assert _payloads(_scrub(tmp_path, records))[0]["anthropic_version"] == "bedrock-2023-05-31"

    def test_a_signature_streamed_in_fragments_is_replaced_as_the_text_it_joins_to(self, tmp_path: Path) -> None:
        """Each fragment is under the length floor, so only the joined value reaches the rule."""
        records = _block(3, "signature", "ErUBCkYIBRgCKkB" + "x" * 90)
        lines = _scrub(tmp_path, records)
        assert _rejoined(lines, "signature") == STAND_IN_SIGNATURE

    @pytest.mark.parametrize("field", ["signature", "thinkingSignature", "textSignature"])
    def test_a_signature_under_any_name_is_replaced(self, tmp_path: Path, field: str) -> None:
        """The rule is the field's SHAPE, not one literal spelling.

        Pi carries the provider's reasoning blob under ``thinkingSignature`` and its message
        identity under ``textSignature``. A rule that matched only ``signature`` let an
        account-scoped ``encrypted_content`` blob past the gate and into the tree.
        """
        block = {"type": "thinking", "thinking": "hmm", field: REASONING_BLOB}
        record = _stdout({"type": "message_end", "message": {"role": "assistant", "content": [block]}})
        payload = _payloads(_scrub(tmp_path, [record]))[0]
        assert payload["message"]["content"][0][field] == STAND_IN_SIGNATURE


class TestTheProviderIds:
    """A uuid is not the only id a CLI streams: both new kinds name theirs ``<prefix>_<base62>``."""

    def test_a_provider_prefixed_id_gets_one_stable_stand_in_and_two_get_two(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "part", "sessionID": SESSION_ID, "id": SESSION_ID, "callID": CALL_ID})]
        payload = _payloads(_scrub(tmp_path, records))[0]
        assert payload["sessionID"] == payload["id"]
        assert payload["sessionID"] != SESSION_ID
        assert payload["callID"] != CALL_ID
        assert payload["callID"] != payload["sessionID"]

    def test_the_stand_in_keeps_the_prefix_the_provider_stamped(self, tmp_path: Path) -> None:
        """A replayed stream still reads as the CLI's own, and a decoder keyed on the prefix works."""
        records = [_stdout({"type": "part", "sessionID": SESSION_ID, "metadata": {"itemId": ITEM_ID}})]
        payload = _payloads(_scrub(tmp_path, records))[0]
        assert payload["sessionID"].startswith(f"ses_{STAND_IN_ID_MARK}")
        assert payload["metadata"]["itemId"].startswith(f"fc_{STAND_IN_ID_MARK}")

    def test_an_id_inside_a_composite_value_is_replaced_too(self, tmp_path: Path) -> None:
        """Pi spells a tool call id as ``call_<id>|fc_<id>``; neither half may survive whole."""
        records = [_stdout({"type": "part", "id": f"{CALL_ID}|{ITEM_ID}"})]
        found = _payloads(_scrub(tmp_path, records))[0]["id"]
        assert CALL_ID not in found
        assert ITEM_ID not in found
        assert found.count("|") == 1

    def test_scrubbing_an_already_scrubbed_stream_leaves_the_id_stand_ins_alone(self, tmp_path: Path) -> None:
        """A stand-in must not be renumbered, or a re-scrub would rewrite every id it already wrote."""
        records = [_stdout({"type": "part", "sessionID": SESSION_ID, "callID": CALL_ID})]
        once = _scrub(tmp_path, records)
        twice = _scrub(tmp_path, [json.loads(text) for text in once])
        assert once == twice

    def test_an_id_whose_body_drew_no_digit_gets_a_stand_in_too(self, tmp_path: Path) -> None:
        records = [_stdout({"method": "item/started", "params": {"item": {"id": DIGITLESS_CALL_ID}}})]
        found = _payloads(_scrub(tmp_path, records))[0]["params"]["item"]["id"]
        assert found.startswith(f"call_{STAND_IN_ID_MARK}"), found

    def test_an_id_with_a_provider_segment_gets_a_stand_in(self, tmp_path: Path) -> None:
        """A model behind a cloud provider stamps ``toolu_vrtx_<base62>``: the segment does not hide the id."""
        records = [_stdout({"type": "event", "event": {"toolId": f"s-1/{VERTEX_TOOL_ID}"}})]
        found = _payloads(_scrub(tmp_path, records))[0]["event"]["toolId"]
        assert VERTEX_TOOL_ID not in found
        assert found.startswith(f"s-1/toolu_{STAND_IN_ID_MARK}"), found

    def test_a_camel_case_word_after_a_short_prefix_is_left_alone(self, tmp_path: Path) -> None:
        """An identifier the agent writes in its text is mixed case too, but not three capitals deep."""
        text = "set is_notificationSupported and use_backgroundRefresh before the run"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        assert _payloads(_scrub(tmp_path, records))[0]["message"]["content"][0]["text"] == text

    def test_a_name_three_capitals_deep_gets_one_stand_in_at_every_mention(self, tmp_path: Path) -> None:
        """The rule cannot tell such a name from a digitless id, so it replaces it consistently."""
        text = "run test_ParseHTMLDocumentFromURL, then run test_ParseHTMLDocumentFromURL again"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        found = _payloads(_scrub(tmp_path, records))[0]["message"]["content"][0]["text"]
        replaced = re.findall(rf"test_{STAND_IN_ID_MARK}\d{{12}}", found)
        assert "ParseHTML" not in found, found
        assert len(replaced) == 2, found
        assert len(set(replaced)) == 1, found

    def test_a_word_that_is_not_an_id_is_left_alone(self, tmp_path: Path) -> None:
        """``input_tokens`` and a plain sentence share the shape loosely; neither is an id."""
        text = "the run_limits say max_tool_calls is 4 and input_tokens came back measured"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        assert _payloads(_scrub(tmp_path, records))[0]["message"]["content"][0]["text"] == text


CREDENTIALS = [
    ("sk-ant-oat01-abcdefghijklmnop", "a credential name"),
    ("ghp_" + "a" * 36, "a vendor token"),
    ("github_pat_" + "b" * 30, "a vendor token"),
    ("xoxb-1234567890-abcdefghij", "a vendor token"),
    ("AKIA" + "Q" * 16, "a cloud key"),
    ("AIza" + "c" * 35, "a cloud key"),
    ("eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0", "a json web token"),
    ("-----BEGIN RSA PRIVATE KEY-----", "a private key"),
    ("someone@example.com", "an email address"),
    ("https://internal.example.com/v1", "a network endpoint"),
    ("git@github.com:owner/repo.git", "a git remote"),
    ("10.4.21.77:8080", "an ip address"),
    ("C:\\Users\\agent\\app.py", "a windows path"),
    ("~/notes/secret.txt", "a tilde-relative path"),
    ("sessions/%2FUsers%2Fsomeone%2Fwork/a.log", "a percent-encoded host path"),
    ("sessions/%2Fhome%2Fsomeone%2Fwork/a.log", "a percent-encoded host path"),
    ("sessions/%2Froot%2Fwork/a.log", "a percent-encoded host path"),
    ("sessions/%2Fvar%2Ffolders%2Fxy%2Fwork/a.log", "a percent-encoded host path"),
    ("sessions/%2Fprivate%2Fetc%2Fwork/a.log", "a percent-encoded host path"),
    ("sessions/%2fhome%2fsomeone%2fwork/a.log", "a percent-encoded host path"),
    ("/root/.config/token", "a home or root directory"),
    ("/workspace/claude-9911/tasks", "a per-user CLI directory"),
    ("AZURE_API_KEY=...", "a credential name"),
    ("AZURE_RESOURCE_NAME=...", "a credential name"),
]


class TestTheGate:
    @pytest.mark.parametrize(("text", "named"), CREDENTIALS, ids=[named for _, named in CREDENTIALS])
    def test_a_line_that_still_carries_one_fails_the_recording(self, tmp_path: Path, text: str, named: str) -> None:
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        with pytest.raises(LeakError, match=named):
            _scrub(tmp_path, records)

    def test_a_live_credentials_own_value_fails_the_recording(self, tmp_path: Path) -> None:
        """An Azure key is undelimited hex, so no pattern can name it — but the recorder can.

        The live suite knows which variables it handed the child, so it hands their values here
        and the gate refuses a recording that quotes one back.
        """
        text = f"the provider answered 401 for {HANDED_TO_THE_CHILD}"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        with pytest.raises(LeakError, match="a live credential's own value"):
            _scrub(tmp_path, records, secrets=(HANDED_TO_THE_CHILD,))

    def test_a_secret_quoted_back_in_another_case_still_fails_the_recording(self, tmp_path: Path) -> None:
        """`urlparse` lowercases the endpoint's host, and an error text quotes it as the URL spelled it."""
        text = "the provider at Fabricated-Resource.openai.azure.com refused the request"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        with pytest.raises(LeakError, match="a live credential's own value"):
            _scrub(tmp_path, records, secrets=("fabricated-resource.openai.azure.com",))

    def test_a_credential_that_never_reached_the_stream_passes(self, tmp_path: Path) -> None:
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": "all done"}]}})]
        assert len(_scrub(tmp_path, records, secrets=(HANDED_TO_THE_CHILD,))) == 1

    def test_a_codex_agent_tree_name_passes(self, tmp_path: Path) -> None:
        """Codex names a v2 sub-agent ``/root/<name>``: a name in its agent tree, not a host path."""
        item = {"agent_path": "/root/sum", "type": "subAgentActivity"}
        records = [_stdout({"method": "item/completed", "params": {"item": item}})]
        assert _payloads(_scrub(tmp_path, records))[0]["params"]["item"] == item

    def test_a_nested_agent_tree_name_passes(self, tmp_path: Path) -> None:
        item = {"agent_path": "/root/a/b_c-1"}
        records = [_stdout({"method": "item/completed", "params": {"item": item}})]
        assert _payloads(_scrub(tmp_path, records))[0]["params"]["item"] == item

    def test_an_agent_tree_name_in_rejoined_text_passes(self, tmp_path: Path) -> None:
        """A stored line escapes the ``agent_path`` key once; a content block rejoined from its fragments does not."""
        assert _scrub(tmp_path, _block(0, "text", '{"agent_path":"/root/sum"}'))

    def test_a_root_path_under_the_agent_path_key_still_fails_the_recording(self, tmp_path: Path) -> None:
        records = [_stdout({"method": "item/completed", "params": {"item": {"agent_path": "/root/.ssh"}}})]
        with pytest.raises(LeakError, match="a home or root directory"):
            _scrub(tmp_path, records)

    def test_a_root_path_under_the_agent_path_key_in_rejoined_text_still_fails_the_recording(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(LeakError, match="a home or root directory"):
            _scrub(tmp_path, _block(0, "text", '{"agent_path":"/root/.ssh"}'))

    def test_a_root_path_beside_an_agent_tree_name_still_fails_the_recording(self, tmp_path: Path) -> None:
        item = {"agent_path": "/root/sum", "text": "/root/.ssh"}
        records = [_stdout({"method": "item/completed", "params": {"item": item}})]
        with pytest.raises(LeakError, match="a home or root directory"):
            _scrub(tmp_path, records)

    def test_the_gate_reads_the_rejoined_text_too(self, tmp_path: Path) -> None:
        records = _block(2, "text", "my home is /Users/someone and that is that")
        with pytest.raises(LeakError, match="a home or root directory"):
            _scrub(tmp_path, records, paths={})

    @pytest.mark.skipif(os.name == "nt", reason="Claude Code's claude-<uid> directory exists on POSIX only")
    def test_the_running_uid_s_own_directory_is_masked_rather_than_refused(self, tmp_path: Path) -> None:
        text = f"/workspace/claude-{os.getuid()}/tasks/a.output"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        payload = _payloads(_scrub(tmp_path, records))[0]
        assert payload["message"]["content"][0]["text"] == "/workspace/claude-uid/tasks/a.output"

    def test_the_refusal_never_prints_the_secret_it_was_looking_for(self, tmp_path: Path) -> None:
        """A gate that protects a credential may not publish it while refusing.

        Two ways it did. The message quoted 300 characters of the offending line, which is
        where the value sits; and this suite ran under ``--showlocals``, so pytest printed the
        locals of every scrub frame — each of which holds every value the live session handed
        the child. The excerpt is masked now and those frames carry `__tracebackhide__`; a real
        run's whole OAuth token reached the terminal before either. The frames of this module
        are not the gate's and hold the fabricated value on purpose.
        """
        text = f"the provider answered 401 for {HANDED_TO_THE_CHILD}"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        with pytest.raises(LeakError) as raised:
            _scrub(tmp_path, records, secrets=(HANDED_TO_THE_CHILD,))
        assert HANDED_TO_THE_CHILD not in str(raised.value)
        assert SECRET_MARK in str(raised.value)
        gate = [frame for frame in _frames(raised.tb) if frame.f_code.co_filename != __file__]
        assert gate, "the traceback held no scrub frame, so this case proved nothing"
        for frame in gate:
            holds = any(HANDED_TO_THE_CHILD in _spelling(value) for value in frame.f_locals.values())
            assert not holds or frame.f_locals.get("__tracebackhide__"), frame.f_code.co_qualname

    def test_the_read_time_gate_masks_the_secret_it_quotes_too(self, tmp_path: Path) -> None:
        """`refuse_leaks_in` is the OTHER entry point, and the one a committed fixture is read by.

        `scrub_stream` learned to mask the excerpt; this one still called `_refuse_leaks` with no
        ``secrets=``, so its own 300-character quote printed the value raw — over every committed
        recording, on every unit run.
        """
        text = f"the provider answered 401 for {HANDED_TO_THE_CHILD}"
        fixture = tmp_path / "committed.jsonl"
        records = [_stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})]
        fixture.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
        with pytest.raises(LeakError) as raised:
            refuse_leaks_in(fixture, secrets=(HANDED_TO_THE_CHILD,))
        assert HANDED_TO_THE_CHILD not in str(raised.value)
        assert SECRET_MARK in str(raised.value)
        gate = [frame for frame in _frames(raised.tb) if frame.f_code.co_filename != __file__]
        assert gate, "the traceback held no gate frame, so this case proved nothing"
        for frame in gate:
            holds = any(HANDED_TO_THE_CHILD in _spelling(value) for value in frame.f_locals.values())
            assert not holds or frame.f_locals.get("__tracebackhide__"), frame.f_code.co_qualname

    def test_the_gate_raises_rather_than_asserts(self) -> None:
        """A bare ``assert`` is stripped under ``python -O``, which would make the scrub a copy."""
        assert issubclass(LeakError, RuntimeError)
        assert not issubclass(LeakError, AssertionError)


def test_the_platform_temp_root_is_masked_whatever_the_per_test_redirect_says() -> None:
    """The root sensor points `tempfile.tempdir` at a per-test directory; the real token must still go."""
    assert not PLATFORM_TEMP.is_relative_to(tempfile.gettempdir())
    assert str(PLATFORM_TEMP) in masked_paths()


@pytest.mark.parametrize("temp", scrub.TEMP_ROOTS)
def test_a_temp_root_at_the_top_masks_no_top_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp: str
) -> None:
    """On Linux the temp root is ``/tmp``, whose parent is ``/``; neither ``/`` nor ``/private`` is a host path."""
    monkeypatch.setattr(scrub, "PLATFORM_TEMP", Path(temp))
    assert {"/", "/private", "/private/"}.isdisjoint(masked_paths(tmp_path))
    records = [
        _stdout({"type": "assistant", "message": {"content": [{"type": "text", "text": "%2Fprivate%2Fetc%2Fx"}]}})
    ]
    with pytest.raises(LeakError, match="a percent-encoded host path"):
        _scrub(tmp_path, records)


def test_the_first_recording_of_a_new_kind_creates_its_directory(tmp_path: Path) -> None:
    source = tmp_path / "stream.jsonl"
    source.write_text(json.dumps({"src": "stdout", "line": "{}"}) + "\n", encoding="utf-8")
    destination = tmp_path / "harness" / "new_kind" / "live_smoke.jsonl"
    scrub_stream(source, destination, paths=masked_paths(tmp_path))
    assert destination.is_file()
