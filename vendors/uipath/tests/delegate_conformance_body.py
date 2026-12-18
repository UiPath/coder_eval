"""The fake ``node`` a conformance case launches, and the turns it can script.

The child reads its stdin to EOF (the credentials line, then the request), so its audit holds what
the host would have read, then writes the host's own line vocabulary in the order a live host
writes it.

`DELEGATE_BODY` writes one text reply and exits 0. `DELEGATE_TOOL_THEN_WAIT_BODY` stops after one
resolved call and waits, so a cap, a deadline or a stop has something live to end.
`DELEGATE_CONFIG_ERROR_BODY` is the host that found no SDK. `DELEGATE_AUTH_BODY` is the host whose
turn the backend refused with a 401. `DELEGATE_ORPHAN_BODY` is a turn whose only tool line is an
``interrupted`` result for a call that never started.
"""

from __future__ import annotations


SELF_DEADLINE_S = 30
"""How long `DELEGATE_TOOL_THEN_WAIT_BODY` waits to be stopped before it fails the case by ending itself."""

SESSION = "fake-delegate-session"
"""The session id the fake SDK reports."""

_PREAMBLE = (
    f"SELF_DEADLINE_S = {SELF_DEADLINE_S}\nSESSION = {SESSION!r}"
    + """
while read_line() is not None:
    pass
USAGE = {"promptTokens": 120, "promptTokensCached": 100, "cacheCreationTokens": 0, "completionTokens": 20,
         "turnTokenUnits": 140}


def event(**payload):
    write(json.dumps(payload))


def start():
    write("[DelegateAgent] Using model: gpt_5_6_luna")
    event(type="coder_eval/init", model="gpt_5_6_luna")
    event(type="session_start", sessionId=SESSION)
"""
)

DELEGATE_BODY = (
    _PREAMBLE
    + """
start()
event(type="message", content="hello from the fake")
event(type="coder_eval/usage", **USAGE)
event(type="done", sessionId=SESSION)
event(type="coder_eval/result", result="hello from the fake", sessionId=SESSION)
exit(0)
"""
)
"""One scripted turn: one model call that replies with text."""

DELEGATE_TOOL_THEN_WAIT_BODY = (
    _PREAMBLE
    + """
start()
event(type="coder_eval/usage", **USAGE)
event(type="tool_call", toolName="ExecuteBashCommand", toolId="call-1", toolArgs={"command": "echo hi"},
      toolStatus="pending")
event(type="tool_result", toolName="ExecuteBashCommand", toolId="call-1",
      toolResult={"content": "hi", "responseType": "text"}, toolStatus="completed")
deadline = time.monotonic() + SELF_DEADLINE_S
while time.monotonic() < deadline:
    time.sleep(0.05)
exit(97)
"""
)
"""One resolved tool call and then nothing: the turn never ends by itself.

The wait has its own deadline because nothing else bounds it: a cap or a stop that stopped
latching would hang the suite instead of failing it."""

DELEGATE_CONFIG_ERROR_BODY = (
    _PREAMBLE
    + """
event(type="coder_eval/error", kind="config", message="@uipath/delegate-sdk is not importable", killedGroups=[])
exit(1)
"""
)
"""The host that could not import the SDK: one ``config`` line, exit 1."""

DELEGATE_AUTH_BODY = (
    _PREAMBLE
    + """
start()
event(type="coder_eval/error", kind="crash", message="Request failed with status code 401", status=401,
      killedGroups=[])
exit(1)
"""
)
"""The host whose ``sendMessage`` rejected with a 401: a ``crash`` line whose ``status`` names the kind."""

DELEGATE_ORPHAN_BODY = (
    _PREAMBLE
    + """
start()
event(type="tool_result", toolName="ExecuteBashCommand", toolId="ghost", toolStatus="interrupted")
event(type="error", error="the backend dropped the turn")
exit(1)
"""
)
"""An orphan ``interrupted`` result, then an SDK error (V7): a crash with no started call."""
