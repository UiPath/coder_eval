"""The fake ``claude`` a conformance case launches, and the three turns it can script.

The child answers the SDK's ``initialize`` control request, then reports back what its own argv
asked for — the model, the permission mode, the allowed tools and the skills the staged plugin
directories carry. A probe therefore reads the value out of the child's audit rather than out of
the options the adapter believed it built.

`CLAUDE_BODY` writes a complete turn and exits. `TOOL_THEN_WAIT_BODY` stops after one resolved
tool call and waits, so a cap, a deadline or a stop has something live to end.
`TOOL_THEN_IGNORE_SIGINT_BODY` is that child with the interrupt ignored, so a turn deadline fires
while the interrupt budget runs and the finalize table answers ``timeout`` over a latched cap.
`RELAY_BODY` calls one in-process tool over the SDK's MCP control channel, as the CLI does.
"""

from __future__ import annotations

import os
import signal

from coder_eval_claude.contract import SERVER_NAME


INTERRUPTED_EXIT = 128 + signal.SIGINT if os.name != "nt" else 1
"""The CLI's exit after the interrupt: its SIGINT handler's code, or the code of ``taskkill /F`` on Windows."""

INTERRUPT_SIGNALS = ("SIGINT",) if os.name != "nt" else ()
"""The signals the interrupted fake logs: on Windows the interrupt is a tree kill, and no handler runs."""

SELF_DEADLINE_S = 30
"""How long `TOOL_THEN_WAIT_BODY` waits to be stopped before it fails the case by ending itself."""

SESSION = "conformance-session"
"""The session id every fake turn names, which the record must carry."""

_PREAMBLE = (
    f"SELF_DEADLINE_S = {SELF_DEADLINE_S}\nSESSION = {SESSION!r}"
    + """
argv = sys.argv[1:]
USAGE = {"input_tokens": 11, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 5}


def values(name):
    return [item.split("=", 1)[1] for item in argv if item.startswith(name + "=")]


def flag(name, default=""):
    return next(iter(values(name)), default)


def listed(name):
    return [item for item in flag(name).split(",") if item]


CLI_TOOLS = ["Agent", "Bash", "Edit", "Glob", "Grep", "Read", "Skill", "Write"]


def offered_tools():
    return listed("--tools") if values("--tools") else CLI_TOOLS


def plugin_skills():
    return [os.path.basename(path) for path in values("--plugin-dir")]


def serve_until_the_user_turn():
    while True:
        text = read_line()
        if text is None:
            return None
        try:
            message = json.loads(text)
        except ValueError:
            continue
        if message.get("type") == "control_request":
            reply = {"subtype": "success", "request_id": message.get("request_id"), "response": {}}
            write(json.dumps({"type": "control_response", "response": reply}))
        elif message.get("type") == "user":
            return message


def write_init():
    write(json.dumps({
        "type": "system",
        "subtype": "init",
        "session_id": SESSION,
        "model": flag("--model", "fake-model"),
        "tools": offered_tools() + ["mcp__fake__ping"],
        "skills": plugin_skills(),
        "permissionMode": flag("--permission-mode", "default"),
    }))


def write_assistant(blocks):
    write(json.dumps({
        "type": "assistant",
        "message": {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": flag("--model", "fake-model"),
            "content": blocks,
            "stop_reason": None,
            "usage": USAGE,
        },
        "parent_tool_use_id": None,
        "session_id": SESSION,
    }))


def write_tool_result(call_id, content):
    block = {"type": "tool_result", "tool_use_id": call_id, "content": content, "is_error": False}
    write(json.dumps({
        "type": "user",
        "message": {"content": [block]},
        "tool_use_result": content,
        "parent_tool_use_id": None,
        "session_id": SESSION,
    }))


def write_result():
    model = flag("--model", "fake-model")
    write(json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "session_id": SESSION,
        "total_cost_usd": 0.001,
        "usage": USAGE,
        "modelUsage": {model: {"inputTokens": 11, "outputTokens": 5, "costUSD": 0.001}},
        "stop_reason": "end_turn",
        "result": "hello from the fake",
        "duration_ms": 1,
        "duration_api_ms": 1,
    }))
"""
)

CLAUDE_BODY = (
    _PREAMBLE
    + """
if serve_until_the_user_turn() is None:
    exit(0)
write_init()
write_assistant([{"type": "text", "text": "hello from the fake"}])
write_result()
"""
)
"""One scripted Claude turn over the SDK's own control protocol: the ``initialize`` reply, then
`system/init`, one `assistant` emission and the `result`."""

TOOL_THEN_WAIT_BODY = (
    _PREAMBLE
    + """
if serve_until_the_user_turn() is None:
    exit(0)
write_init()
write_assistant([{"type": "tool_use", "id": "call-1", "name": "Bash", "input": {"command": "echo hi"}}])
write_tool_result("call-1", "hi")
deadline = time.monotonic() + SELF_DEADLINE_S
while time.monotonic() < deadline:
    time.sleep(0.05)
exit(97)
"""
)
"""One resolved tool call and then nothing: the turn never ends by itself, so whatever the runner
was asked to enforce is what ends it.

The wait has its own deadline because nothing else bounds it: no ``pytest-timeout`` is configured,
so a cap or a stop that stopped latching would hang the suite instead of failing it. Past the
deadline the child exits non-zero and the case reports a crash."""

TOOL_THEN_IGNORE_SIGINT_BODY = TOOL_THEN_WAIT_BODY.replace(
    "if serve_until_the_user_turn() is None:",
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\nif serve_until_the_user_turn() is None:",
    1,
)
"""`TOOL_THEN_WAIT_BODY` with SIGINT ignored, so only the SIGKILL of the reap ends the child.

The deadline then expires while the interrupt budget runs, and the runner's finalize table ranks
the deadline above the stop it had already latched — the one shape in which ``attempt_ended`` names
no ``stop_reason`` although a cap latched."""

RELAYED_TOOL = "echo"
"""The in-process tool `RELAY_BODY` lists and calls, with ``{"marker": RELAYED_MARKER}``."""

RELAYED_MARKER = 7

RELAYED_SCHEMA = {"type": "object", "properties": {"marker": {"type": "integer"}}}
"""The relayed tool's argument schema, which the CLI lists back."""

RELAY_BODY = (
    _PREAMBLE
    + f"SERVER = {SERVER_NAME!r}\nTOOL = {RELAYED_TOOL!r}\nMARKER = {RELAYED_MARKER!r}\n"
    + """

def mcp(request_id, message):
    request = {"subtype": "mcp_message", "server_name": SERVER, "message": message}
    write(json.dumps({"type": "control_request", "request_id": request_id, "request": request}))
    while True:
        text = read_line()
        if text is None:
            exit(96)
        reply = json.loads(text)
        if reply.get("type") == "control_response" and reply["response"].get("request_id") == request_id:
            return reply["response"]


if serve_until_the_user_turn() is None:
    exit(0)
write_init()
hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake", "version": "0"}}
mcp("mcp-0", {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": hello})
mcp("mcp-1", {"jsonrpc": "2.0", "method": "notifications/initialized"})
mcp("mcp-2", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
call = {"name": TOOL, "arguments": {"marker": MARKER}}
called = mcp("mcp-3", {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": call})
answer = called["response"]["mcp_response"]["result"]["content"][0]["text"]
write_assistant([{"type": "text", "text": answer}])
write_result()
"""
)
"""One turn that lists the relayed tools and calls `RELAYED_TOOL` as the CLI does: each JSON-RPC
message in an ``mcp_message`` control request, each answer read back from stdin, which the audit
records. The reply is the tool's text."""
