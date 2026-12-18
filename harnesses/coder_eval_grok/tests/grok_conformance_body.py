"""The fake ``grok`` a conformance case launches, and the turns it can script.

The child writes grok's own ``streaming-json`` vocabulary and echoes the session its argv named.
It reads its argv as grok's parser (clap) does: a flag's value is the next element or the part after
``=`` in ``--name=value``, and a next element that starts with '-' is a usage error, exit 2.
It reads ``config.toml`` and the prompt file out of the ``GROK_HOME`` it was given, so the audit
holds the files as the child saw them, and a probe reads what the CLI really received rather than
the launch the adapter believed it built.

`GROK_BODY` writes a complete turn and exits. `GROK_TOOL_THEN_WAIT_BODY` stops after one resolved
tool call and waits, so a cap, a deadline or a stop has something live to end. `GROK_AUTH_ERROR_BODY`
writes grok's 401 line and exits 1. `GROK_SUBAGENT_BODY` runs one foreground sub-agent.
"""

from __future__ import annotations


SELF_DEADLINE_S = 30
"""How long `GROK_TOOL_THEN_WAIT_BODY` waits to be stopped before it fails the case by ending itself."""

SESSION = "grok-conformance-session"
"""The session the fake names in its ``end`` line when its argv resumes none."""

_PREAMBLE = (
    f"SELF_DEADLINE_S = {SELF_DEADLINE_S}\nSESSION = {SESSION!r}"
    + """
argv = sys.argv[1:]
USAGE = {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 0,
         "cache_creation_input_tokens": 0, "reasoning_tokens": 5}


VALUED = ("--prompt-file", "--output-format", "--cwd", "-m", "--model", "--reasoning-effort", "--rules", "--tools",
          "--disallowed-tools", "--deny", "--permission-mode", "-r", "--resume")


def flag(name, default=""):
    for index, token in enumerate(argv):
        if token.startswith(name + "="):
            return token[len(name) + 1:]
        if token == name:
            return argv[index + 1]
    return default


os.environ[CONFIG_FILES_VAR] = os.pathsep.join(
    [os.path.join(os.environ.get("GROK_HOME", ""), "config.toml"), flag("--prompt-file")]
)
for index, token in enumerate(argv[:-1]):
    if token in VALUED and argv[index + 1].startswith("-"):
        sys.stderr.write("error: unexpected argument '%s' found\\n" % argv[index + 1])
        exit(2)


def event(**payload):
    write(json.dumps(payload))


def tools_listed():
    event(type="available_commands", tools=["run_terminal_command", "read_file", "write"], commands=[])


def text(body):
    event(type="text", data=body)


def usage():
    event(type="usage", usage=USAGE)


def tool_call(call_id, name, raw_input):
    event(type="tool_call", toolCallId=call_id, toolName=name, status="pending", rawInput=raw_input)


def tool_done(call_id, output):
    content = [{"type": "content", "content": {"type": "text", "text": output}}]
    event(type="tool_call_update", toolCallId=call_id, status="completed", content=content)


def end():
    total = dict(USAGE, total_tokens=120)
    event(type="end", stopReason="end_turn", sessionId=flag("--resume", SESSION), usage=total, num_turns=1,
          modelUsage={flag("--model", "grok-4.7"): {"inputTokens": 100, "outputTokens": 20}})
"""
)

GROK_BODY = (
    _PREAMBLE
    + """
tools_listed()
text("hello from the fake")
usage()
end()
exit(0)
"""
)
"""One scripted grok turn: the tool list, one text generation, its usage and the ``end`` line."""

GROK_TOOL_THEN_WAIT_BODY = (
    _PREAMBLE
    + """
tools_listed()
usage()
tool_call("call-1", "run_terminal_command", {"command": "echo hi"})
tool_done("call-1", "hi\\n")
deadline = time.monotonic() + SELF_DEADLINE_S
while time.monotonic() < deadline:
    time.sleep(0.05)
exit(97)
"""
)
"""One resolved tool call and then nothing: the turn never ends by itself, so whatever the runner was asked
to enforce is what ends it.

The wait has its own deadline because nothing else bounds it: no ``pytest-timeout`` is configured,
so a cap or a stop that stopped latching would hang the suite instead of failing it."""

GROK_AUTH_ERROR_BODY = (
    _PREAMBLE
    + """
tools_listed()
body = {"message": "Unauthorized (401) from the endpoint: Access denied", "http_status": 401}
event(type="error", message="Internal error: " + json.dumps(body, indent=2))
exit(1)
"""
)
"""grok's line for a key the endpoint refuses, and its exit code."""

GROK_SUBAGENT_BODY = (
    _PREAMBLE
    + """
tools_listed()
usage()
tool_call("spawn-1", "spawn_subagent", {"prompt": "run echo", "background": False})
usage()
tool_call("call-1", "run_terminal_command", {"command": "echo sub"})
tool_done("call-1", "sub\\n")
text("sub done")
usage()
tool_done("spawn-1", "sub done")
text("main done")
usage()
end()
exit(0)
"""
)
"""One foreground sub-agent: a spawn call, the sub-agent's generation with a resolved tool call and its text, then
main's reply."""
