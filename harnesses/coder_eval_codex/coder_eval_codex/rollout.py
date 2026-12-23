"""A sub-agent's on-disk rollout, read back into the generations it recorded.

Codex bills a child thread separately and streams nothing of its inner work to the parent, so the
rollout file the app-server writes under ``$CODEX_HOME/sessions`` is the only place a child's own
tool calls and token counts survive. The harness's `after` reads the file through the environment and notifies
each generation; everything here is pure parsing over the text it read.

Rationale: a record's command is stored as Codex reports it, wrapper included, and the unwrapped
command only chooses the script that wrote it (ADR 0018#codex-command-text-as-reported). A record
with no exit code is ``unknown`` here and an app-server command with none is an ``error`` in
`items`. The two rules differ on purpose: the record's command still ran when its script yielded,
and the command statistics count an ``error`` as a failed command but an ``unknown`` as neither a
success nor a failure. A declined command or file change is ``permission_denied`` on both paths,
before an exit code is read.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from coder_eval.spi import ObservationStatus, as_object, json_object
from coder_eval_codex.contract import (
    COMMAND_RECORD,
    EXEC_TOOL,
    FILE_CHANGE_RECORD,
    FORK_SETTINGS_EVENT,
    RECORD_EVENT,
    ROLLOUT_FN_NAMES,
    ROLLOUT_TOOL_CALL_TYPES,
    ROLLOUT_TOOL_OUTPUT_TYPES,
    SCRIPT_COMPLETED,
    SCRIPT_STOPPED,
    WAIT_TOOL,
)
from coder_eval_codex.items import DECLINED_COMMAND, ended_status, file_change_end


_SHELL_RESULT_LINE = re.compile(
    r"^(?:(?:Exit code: |Process exited with code )(?P<exit_code>-?\d+)|Process running with session ID \d+)",
    re.MULTILINE,
)
"""The result line in a direct shell call's output header: `shell_command` writes ``Exit code: N``,
`exec_command` and `write_stdin` write ``Process exited with code N``, or that the command still runs."""

_ABORTED_CALL = re.compile(r"(?:Wall time: [\d.]+ seconds\n)?aborted by user(?: after [\d.]+s)?")
"""The whole output of a call an interrupt cut off."""

_CALL_FAILED = re.compile(r"\w+ failed:")
"""A direct call that did not run at all, such as ``write_stdin failed: Unknown process id 7``."""

_SHELL_PROGRAM = re.compile(r"(?:.*[\\/])?(?:[a-z]*sh|powershell|cmd)(?:\.exe)?", re.IGNORECASE)
"""The first argv part of a shell wrapper: sh, bash, zsh, pwsh, powershell or cmd."""

_SHELL_SCRIPT_FLAG = re.compile(r"-[a-z]*c|-command|/c", re.IGNORECASE)
"""The flag before a wrapped command: a ``-c`` cluster such as ``-lc``, ``-Command`` or ``/c``."""

_JS_ESCAPE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.DOTALL)
"""A JavaScript string escape: ``\\n``, ``\\u00e9``, ``\\u{1F600}``, ``\\x41`` or any escaped character."""

_JS_CHAR_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0", "\n": ""}
"""What each one-character escape decodes to; an escaped line break is a line continuation."""


def rollout_pattern(thread_id: str) -> re.Pattern[str]:
    """What a thread's own rollout file is called. The id is embedded verbatim, so this is exact."""
    return re.compile(rf"(?:^|/)rollout-.*-{re.escape(thread_id)}\.jsonl$")


def find_rollout(paths: list[str], thread_id: str) -> str | None:
    """The last path naming this thread's rollout, or ``None`` when none does.

    The last rather than the first: a thread resumed inside one session writes a second file, and
    the later one holds the work the parent has just waited for.
    """
    pattern = rollout_pattern(thread_id)
    matches = sorted(path for path in paths if pattern.search(path))
    return matches[-1] if matches else None


def parse_rollout_generations(text: str) -> list[dict[str, Any]]:
    """Reconstruct a child thread's generations from its rollout JSONL.

    A ``token_count`` event marks each boundary. A tool CALL is paired with its OUTPUT by
    ``call_id``, because the output can arrive a generation later. A ``token_count`` whose
    ``total_token_usage`` did not move on from the one before repeats it and closes nothing (Codex
    writes one twice before ``turn_aborted``). Trailing items that no ``token_count`` closed flush
    as one last, unbilled generation, and a line that is not JSON is skipped rather than failing
    the whole file.

    A forked child is read from its own ``thread_settings_applied`` on. A code-mode ``exec``
    script's row is replaced, in its own generation, by the ``item_completed`` records it wrote;
    a script that wrote none stays one ``exec`` row.
    """
    objects = _objects(text)
    objects = objects[_fork_start(objects) :]
    walk = _Walk(
        outputs={
            str(payload.get("call_id") or ""): payload
            for payload in _payloads(objects, "response_item")
            if payload.get("type") in ROLLOUT_TOOL_OUTPUT_TYPES
        }
    )
    generations: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []

    def close(tokens: dict[str, Any] | None) -> None:
        nonlocal current
        if not current and tokens is None:
            return
        generations.append({"tokens": tokens, "items": current})
        current = []

    total: object = None
    for entry in objects:
        kind = entry.get("type")
        payload = as_object(entry.get("payload"))
        if kind == "response_item":
            item = _response_item(payload, walk)
            if item is not None:
                current.append(item)
        elif kind == "event_msg" and payload.get("type") == RECORD_EVENT:
            walk.record(payload.get("item"))
        elif kind == "event_msg" and payload.get("type") == "token_count":
            info = as_object(payload.get("info"))
            moved = info.get("total_token_usage")
            if moved is not None and moved == total:
                continue
            total = moved
            close(as_object(info.get("last_token_usage")))
    close(None)
    for generation in generations:
        generation["items"] = [row for item in generation["items"] for row in walk.rows(item)]
    return generations


@dataclass(slots=True)
class _Walk:
    """What one pass over a rollout keeps: the outputs, the scripts read so far, and their records."""

    outputs: dict[str, dict[str, Any]]
    calls: int = 0
    scripts: list[tuple[dict[str, Any], str]] = field(default_factory=list[tuple[dict[str, Any], str]])
    direct_call_ids: set[str] = field(default_factory=set[str])
    records: dict[str, list[dict[str, Any]]] = field(default_factory=dict[str, list[dict[str, Any]]])

    def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One tool call's row; a script is kept with its decoded source, for its records to find."""
        call_id = str(payload.get("call_id") or payload.get("id") or f"call_{self.calls}")
        self.calls += 1
        name = payload.get("name")
        summary, status = _output(self.outputs.get(call_id), script=name in (EXEC_TOOL, WAIT_TOOL))
        arguments = parameters(payload)
        row = _tool_row(call_id, tool_name(payload), arguments, summary, status)
        if name == EXEC_TOOL:
            self.scripts.append((row, _js_unescaped(str(arguments.get("input", ""))).replace("\\", "")))
        else:
            self.direct_call_ids.add(call_id)
        return row

    def record(self, item: Any) -> None:
        """One ``item_completed`` record, kept under the script that wrote it."""
        row = _record_call(item, f"call_{self.calls}")
        if row is None or row["call_id"] in self.direct_call_ids:
            return
        owner = _record_owner(_script_command(as_object(item).get("command")), self.scripts)
        if owner is None:
            return
        self.calls += 1
        self.records.setdefault(owner["call_id"], []).append(row)

    def rows(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        """An item's rows: a script's records in its place when it wrote any, else the item itself."""
        own = self.records.get(item["call_id"]) if item["kind"] == "tool" else None
        return own or [item]


def _response_item(payload: dict[str, Any], walk: _Walk) -> dict[str, Any] | None:
    kind = payload.get("type")
    if kind in ROLLOUT_TOOL_CALL_TYPES:
        return walk.call(payload)
    if kind == "message" and payload.get("role") == "assistant":
        text = message_text(payload.get("content"))
        return {"kind": "text", "text": text} if text else None
    return None


def _tool_row(
    call_id: str, name: str, arguments: dict[str, Any], summary: str, status: ObservationStatus
) -> dict[str, Any]:
    return {
        "kind": "tool",
        "call_id": call_id,
        "tool_name": name,
        "parameters": arguments,
        "result_summary": summary,
        "status": status,
    }


def _fork_start(objects: list[dict[str, Any]]) -> int:
    """Where a forked child's own history starts: its own ``thread_settings_applied``.

    A fork copies the parent's history, its tool calls included, ahead of the child's own. ``0``
    for a rollout that is not a fork, and for a fork with no such event, which is read whole.
    """
    meta = next((as_object(entry.get("payload")) for entry in objects if entry.get("type") == "session_meta"), {})
    own = meta.get("id")
    if not own or not meta.get("forked_from_id"):
        return 0
    for index, entry in enumerate(objects):
        payload = as_object(entry.get("payload"))
        if (
            entry.get("type") == "event_msg"
            and payload.get("type") == FORK_SETTINGS_EVENT
            and payload.get("thread_id") == own
        ):
            return index
    return 0


def _record_call(item: Any, fallback_id: str) -> dict[str, Any] | None:
    """The row of one record: a ``CommandExecution`` is a `Bash` call, a ``FileChange`` a `Write`.

    A declined command is ``permission_denied``; any other command's exit code decides.
    """
    record = as_object(item)
    call_id = str(record.get("id") or fallback_id)
    if record.get("type") == COMMAND_RECORD:
        command = {"command": _reported_command(record.get("command"))}
        if ended_status(record.get("status")) == "permission_denied":
            return _tool_row(call_id, "Bash", command, DECLINED_COMMAND, "permission_denied")
        exit_code = record.get("exit_code")
        status: ObservationStatus = "unknown" if exit_code is None else "success" if exit_code == 0 else "error"
        return _tool_row(call_id, "Bash", command, str(record.get("aggregated_output") or ""), status)
    if record.get("type") == FILE_CHANGE_RECORD:
        changes = record.get("changes")
        paths = [str(path) for path in changes] if isinstance(changes, dict) else []
        end = file_change_end(paths, record.get("status"))
        return _tool_row(call_id, "Write", {"paths": paths}, end.output or "", end.status)
    return None


def _record_owner(command: str, scripts: list[tuple[dict[str, Any], str]]) -> dict[str, Any] | None:
    """The script a record came from, among the scripts read before it.

    The newest whose decoded source holds ``command``, backslashes removed; else the newest.
    ``None`` only when no script was read yet.
    """
    text = command.replace("\\", "")
    owner = next((script for script, source in reversed(scripts) if text and text in source), None)
    if owner is None and scripts:
        return scripts[-1][0]
    return owner


def _reported_command(argv: Any) -> str:
    """A record's command as Codex reports it: a string unchanged, an argv joined with shell quoting."""
    if isinstance(argv, str):
        return argv
    return shlex.join(str(part) for part in argv) if isinstance(argv, list) else ""


def _script_command(argv: Any) -> str:
    """A record's command as its script wrote it, without the shell wrapper: ``["/bin/zsh", "-lc", "ls"]`` is ``ls``.

    An argv that is not a shell wrapper is its reported command.
    """
    if isinstance(argv, list):
        parts = [str(part) for part in argv]
        if len(parts) >= 3 and _SHELL_PROGRAM.fullmatch(parts[0]) and _SHELL_SCRIPT_FLAG.fullmatch(parts[-2]):
            return parts[-1]
    return _reported_command(argv)


def _js_unescaped(source: str) -> str:
    """A script source with its string escapes decoded: a ``"a\\nb"`` literal is the two-line command it runs."""

    def decode(match: re.Match[str]) -> str:
        escape = match[1]
        if len(escape) == 1:
            return _JS_CHAR_ESCAPES.get(escape, escape)
        try:
            return chr(int(escape.strip("ux{}"), 16))
        except ValueError:
            return match[0]

    return _JS_ESCAPE.sub(decode, source)


def message_text(content: Any) -> str:
    """The joined text of a rollout ``message`` item's content parts."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))


def tool_name(payload: dict[str, Any]) -> str:
    """The canonical tool name for a rollout tool-call item, falling back to its own name."""
    name = payload.get("name")
    if isinstance(name, str) and name:
        return ROLLOUT_FN_NAMES.get(name, name)
    if payload.get("type") == "local_shell_call":
        return "Bash"
    return "Tool"


def parameters(payload: dict[str, Any]) -> dict[str, Any]:
    """The arguments a rollout tool call recorded, normalised to name the command where it has one."""
    arguments = payload.get("arguments")
    if isinstance(arguments, str) and arguments:
        parsed = json_object(arguments)
        if parsed is None:
            return {"arguments": arguments}
        if "cmd" in parsed and "command" not in parsed:
            parsed["command"] = parsed["cmd"]
        return parsed
    action = payload.get("action")
    if isinstance(action, dict):
        command = action.get("command")
        if isinstance(command, list):
            return {"command": " ".join(str(part) for part in command)}
        return {"command": str(command)} if command is not None else as_object(action)
    if isinstance(payload.get("input"), str | dict):
        return {"input": payload["input"]}
    return {}


def _output(payload: dict[str, Any] | None, *, script: bool) -> tuple[str, ObservationStatus]:
    """``(summary, status)`` of a call from its output item, or ``("", "unknown")`` when none arrived.

    An interrupted call is ``unknown``; a script, or a `wait` on one, takes its status from its
    first line; any other call from the result line in its output header.
    """
    if payload is None:
        return "", "unknown"
    output = payload.get("output")
    text = _output_text(output)
    if _ABORTED_CALL.fullmatch(text.strip()):
        return text, "unknown"
    if script:
        return text, _script_status(text)
    if as_object(output).get("success") is False:
        return text, "error"
    return text, _shell_status(text)


def _output_text(output: Any) -> str:
    if isinstance(output, list):
        return "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in output)
    if found := as_object(output):
        return str(found.get("content") or found.get("output") or json.dumps(found))
    return "" if output is None else str(output)


def _script_status(text: str) -> ObservationStatus:
    """A script's status from the first line of its output, or of the `wait` output that resumed it."""
    output = text.lstrip()
    if output.startswith(SCRIPT_COMPLETED):
        return "success"
    if output.startswith(SCRIPT_STOPPED):
        return "unknown"
    return "error"


def _shell_status(text: str) -> ObservationStatus:
    """A direct call's status from the result line in its output header.

    Without one the call succeeded, unless the output says the call itself failed.
    """
    header, has_body, _ = text.partition("\nOutput:")
    result = _SHELL_RESULT_LINE.search(header) if has_body else None
    if result is None:
        return "error" if _CALL_FAILED.match(text.lstrip()) else "success"
    if result["exit_code"] is None:
        return "unknown"
    return "success" if result["exit_code"] == "0" else "error"


def _objects(text: str) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        found = json_object(stripped)
        if found is not None:
            parsed.append(found)
    return parsed


def _payloads(objects: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [as_object(entry.get("payload")) for entry in objects if entry.get("type") == kind]
