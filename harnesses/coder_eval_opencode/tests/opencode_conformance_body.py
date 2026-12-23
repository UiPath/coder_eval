"""The fake ``opencode`` a conformance case launches, and the two turns it can script.

The child writes OpenCode's own envelope vocabulary and echoes the session its argv named, so a
probe reads what the CLI really received out of the audit rather than out of the launch the
adapter believed it built.

`OPENCODE_BODY` writes a complete turn and exits. `OPENCODE_TOOL_THEN_WAIT_BODY` stops after one
resolved tool call and waits, so a cap, a deadline or a stop has something live to end.
"""

from __future__ import annotations


SELF_DEADLINE_S = 30
"""How long `OPENCODE_TOOL_THEN_WAIT_BODY` waits before it fails the case by ending itself."""

_PREAMBLE = (
    f"SELF_DEADLINE_S = {SELF_DEADLINE_S}"
    + '''
argv = sys.argv[1:]
SESSION = "ses_conformance"
TOKENS = {"total": 120, "input": 100, "output": 20, "reasoning": 0, "cache": {"write": 0, "read": 0}}


def flag(name, default=""):
    return argv[argv.index(name) + 1] if name in argv else default


def session():
    return flag("--session", SESSION)


def stamp():
    """This instant in true epoch milliseconds, exactly as the real CLI writes it.

    It needs no shift: the runner stamps its own lines in naive UTC and a decoder converts an
    epoch stamp the same way, so the turn bracket and the generation windows share one basis on
    every host (arch#opencode-and-pi).

    Read fresh every time, never an offset from the first: a stamp in the future would push a
    generation window past the turn bracket, and the four wall-clock buckets would stop tiling.
    """
    return int(time.time() * 1000)


def envelope(kind, part):
    write(json.dumps({"type": kind, "timestamp": stamp(), "sessionID": session(), "part": part}))


def step_start():
    envelope("step_start", {"messageID": "msg_1"})


def text(body):
    envelope("text", {"messageID": "msg_1", "text": body})


def tool_use(call_id, name, args):
    started = stamp()
    state = {"status": "completed", "input": args, "output": "ok",
             "time": {"start": started, "end": stamp()}}
    envelope("tool_use", {"messageID": "msg_1", "tool": name, "callID": call_id, "state": state})


def step_finish():
    envelope("step_finish", {"messageID": "msg_1", "reason": "stop", "cost": 0.001, "tokens": TOKENS})
'''
)

OPENCODE_BODY = (
    _PREAMBLE
    + """
step_start()
text("hello from the fake")
step_finish()
exit(0)
"""
)
"""One scripted OpenCode step: the envelope that opens the window, one text part, and the finish."""

OPENCODE_TOOL_THEN_WAIT_BODY = (
    _PREAMBLE
    + """
step_start()
tool_use("call-1", "bash", {"command": "echo hi"})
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
