"""The fake ``pi`` a conformance case launches, and the turns it can script.

The child writes Pi's own event vocabulary, so a probe reads what the CLI really received out of
the audit rather than out of the launch the adapter believed it built.

`PI_BODY` writes a complete turn and exits. `PI_TOOL_THEN_WAIT_BODY` stops after one resolved
tool call and waits, so a cap, a deadline or a stop has something live to end.
`PI_RECOVERED_ERROR_BODY` and `PI_TERMINAL_ERROR_BODY` close a step with a provider error, then
recover from it or exit on it.
"""

from __future__ import annotations


SELF_DEADLINE_S = 30
"""How long `PI_TOOL_THEN_WAIT_BODY` waits to be stopped before it fails the case by ending itself."""

_PREAMBLE = (
    f"SELF_DEADLINE_S = {SELF_DEADLINE_S}"
    + """
argv = sys.argv[1:]
USAGE = {"input": 100, "output": 20, "cacheRead": 0, "cacheWrite": 0, "reasoning": 0,
         "totalTokens": 120, "cost": {"total": 0.001}}


def flag(name, default=""):
    return argv[argv.index(name) + 1] if name in argv else default


def event(**payload):
    write(json.dumps(payload))


def session():
    event(type="session", sessionId=flag("--session-id", "unknown-session"))


def turn_start():
    event(type="agent_start")
    event(type="turn_start")


def text(body):
    event(type="message_update", assistantMessageEvent={"type": "text_delta", "delta": body})


def tool(call_id, name, args):
    event(type="tool_execution_start", toolCallId=call_id, toolName=name, args=args)
    event(type="tool_execution_end", toolCallId=call_id, result={"content": [{"type": "text", "text": "ok"}]})


def turn_end(stop_reason="stop", will_retry=False):
    event(type="turn_end", message={"role": "assistant", "usage": USAGE, "stopReason": stop_reason})
    event(type="agent_end", willRetry=will_retry)
"""
)

PI_BODY = (
    _PREAMBLE
    + """
session()
turn_start()
text("hello from the fake")
turn_end()
event(type="agent_settled")
exit(0)
"""
)
"""One scripted Pi turn: the session line, one agent cycle with text, and the settle."""

PI_TOOL_THEN_WAIT_BODY = (
    _PREAMBLE
    + """
session()
turn_start()
tool("call-1", "bash", {"command": "echo hi"})
deadline = time.monotonic() + SELF_DEADLINE_S
while time.monotonic() < deadline:
    time.sleep(0.05)
exit(97)
"""
)
"""One resolved tool call and then nothing: the turn never ends by itself, so whatever the runner
was asked to enforce is what ends it.

The wait has its own deadline because nothing else bounds it: no ``pytest-timeout`` is configured,
so a cap or a stop that stopped latching would hang the suite instead of failing it."""

PI_RECOVERED_ERROR_BODY = (
    _PREAMBLE
    + """
session()
turn_start()
turn_end("error", will_retry=True)
turn_start()
text("recovered")
turn_end()
event(type="agent_settled")
exit(0)
"""
)
"""A provider error Pi retried itself, then a step that succeeded."""

PI_TERMINAL_ERROR_BODY = (
    _PREAMBLE
    + """
session()
turn_start()
turn_end("error")
event(type="agent_settled")
exit(0)
"""
)
"""A provider error on the last step: ``pi -p`` exits 0 anyway."""
