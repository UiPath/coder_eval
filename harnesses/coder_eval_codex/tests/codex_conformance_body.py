"""The fake ``codex app-server`` a conformance case launches, and the two turns it can script.

The child speaks the JSON-RPC the 0.156.1 client sends over stdio — ``{"id","method","params"}``
requests, ``{"id","result"}`` replies and ``{"method","params"}`` notifications, with no
``jsonrpc`` key — and records every request it received through `record_stdin`, so a probe reads
the ``thread/start`` params the SDK really sent rather than the options the launch believed it
built.

`CODEX_BODY` writes a complete turn and exits. `CODEX_RETRIED_ERROR_BODY` writes the same turn
with an ``error`` that the server retries itself before the message. `CODEX_TOOL_THEN_WAIT_BODY` opens a command item
and waits for ``turn/interrupt``, so a cap, a deadline or a stop has something live to end.
`CODEX_TOOL_THEN_IGNORE_INTERRUPT_BODY` acknowledges that interrupt and never ends the turn.
"""

from __future__ import annotations

import json


SELF_DEADLINE_S = 30
"""How long `CODEX_TOOL_THEN_WAIT_BODY` waits before it fails the case by ending itself."""

REGISTER_GRACE_S = 0.3
"""How long the fake waits after answering ``turn/start`` before its first notification.

The SDK's router registers a turn's queue only once ``turn/start`` has RETURNED, and it DROPS a
``turn/completed`` that lands before that (``_message_router.py``); everything else it queues. A
real server has the same race and loses the same notification, which is why this is a constant
with a reason rather than a sleep."""

FAKE_VERSION = "0.156.1"
"""What the fake answers ``--version`` with, and what its ``serverInfo`` carries."""

ACCEPTED_ARGV = [
    "app-server",
    "--listen",
    "stdio://",
    "-c",
    "features.plugins=false",
    "-c",
    "tool_output_token_limit=10000",
    "-c",
    'web_search="disabled"',
]
"""The only argv the real 0.156.1 binary was checked to accept, spelled here and NOT imported.

Deriving it from `APP_SERVER_ARGV` would make the fake agree with the launch by construction, and
the point is the opposite: an argument the plugin grows without asking `codex app-server --help`
whether the binary knows it fails the whole conformance suite here."""

ACCEPTED_OVERRIDE_PREFIXES = ("model_provider=", "model_providers.custom.")
"""The ``-c`` overrides a custom endpoint adds after `ACCEPTED_ARGV`: the real binary routed a turn
through them (`test_codex_adapter.py::TestTheCustomProviderOnTheRealBinary`)."""

THREAD_ID = "thread-conformance"
TURN_ID = "turn-conformance"

CHILD_THREAD = "0199-child-thread"
"""The thread the sub-agent bodies spawn, whose rollout they write under ``CODEX_HOME``."""

CHILD_MODEL = "gpt-5.5"
"""The model that spawn names."""

CHILD_ROLLOUT = (
    "\n".join(
        json.dumps(entry)
        for entry in (
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "shell",
                    "arguments": '{"command": "ls"}',
                },
            },
            {
                "type": "event_msg",
                "payload": {"type": "token_count", "info": {"last_token_usage": {"output_tokens": 4}}},
            },
        )
    )
    + "\n"
)
"""The child's rollout: one shell call and one cut."""

CHILD_MINED_LINE = (
    '{"method": "coder_eval/rollout", "params": {"thread_id": "0199-child-thread", "model": "gpt-5.5", "items": '
    '[{"kind": "tool", "call_id": "c1", "tool_name": "Bash", "parameters": {"command": "ls"}, "result_summary": '
    '"", "status": "unknown"}], "tokens": {"output_tokens": 4}}}'
)
"""What the SDK-in-host drive stored for `CHILD_ROLLOUT`, recorded from it: the host's mining must store the same."""

SKILLS_SEEN_NAME = "skills_seen.json"
"""The file beside the audit where the fake writes, at ``thread/start``, each skill it finds in
``<cwd>/.agents/skills``: its ``SKILL.md`` text and whether the folder is a link."""

_PREAMBLE = (
    f"REGISTER_GRACE_S = {REGISTER_GRACE_S}\n"
    f"SKILLS_SEEN_NAME = {SKILLS_SEEN_NAME!r}\n"
    f"SELF_DEADLINE_S = {SELF_DEADLINE_S}\n"
    f"THREAD_ID = {THREAD_ID!r}\n"
    f"TURN_ID = {TURN_ID!r}\n"
    f"FAKE_VERSION = {FAKE_VERSION!r}\n"
    f"CHILD_THREAD = {CHILD_THREAD!r}\n"
    f"CHILD_MODEL = {CHILD_MODEL!r}\n"
    f"CHILD_ROLLOUT = {CHILD_ROLLOUT!r}\n"
    f"ACCEPTED_ARGV = {ACCEPTED_ARGV!r}\n"
    f"ACCEPTED_OVERRIDE_PREFIXES = {ACCEPTED_OVERRIDE_PREFIXES!r}"
    + '''

def stamp():
    """This instant in true epoch milliseconds, exactly as the real app-server writes it.

    It needs no shift: the runner stamps its own lines in naive UTC and a decoder converts an
    embedded epoch stamp the same way, so the turn bracket and the generation windows share one
    basis on every host (arch#values-records).

    Read fresh every time, never an offset from the first: a stamp in the future would push a
    generation window past the turn bracket, and the four wall-clock buckets would stop tiling.
    """
    return int(time.time() * 1000)


def send(obj):
    write(json.dumps(obj))


def reply(message, result):
    send({"id": message["id"], "result": result})


def notify(method, params):
    send({"method": method, "params": params})


def thread_response(thread_id, cwd):
    thread = {
        "id": thread_id, "sessionId": thread_id, "preview": "", "modelProvider": "openai",
        "createdAt": 0, "updatedAt": 0, "path": "/tmp/rollout.jsonl", "cwd": cwd,
        "cliVersion": FAKE_VERSION, "source": "appServer", "status": {"type": "idle"},
        "name": None, "gitInfo": None, "ephemeral": False, "turns": [],
    }
    return {
        "thread": thread, "model": "gpt-fake", "modelProvider": "openai", "cwd": cwd,
        "approvalPolicy": "never", "approvalsReviewer": "user",
        "sandbox": {"type": "dangerFullAccess"}, "reasoningEffort": None,
    }


def command_item(status, exit_code, output):
    return {
        "type": "commandExecution", "id": "cmd_1", "command": "echo hi", "cwd": "/tmp",
        "status": status, "commandActions": [], "aggregatedOutput": output,
        "exitCode": exit_code, "durationMs": None,
    }


def spawn_a_child():
    """A ``spawnAgent`` call that opens `CHILD_THREAD`, whose rollout lands under ``CODEX_HOME`` first."""
    spawn = {
        "type": "collabAgentToolCall", "id": "spawn_1", "tool": "spawnAgent", "status": "inProgress",
        "senderThreadId": THREAD_ID, "receiverThreadIds": [CHILD_THREAD], "model": CHILD_MODEL,
        "prompt": "count", "reasoningEffort": None,
        "agentsStates": {CHILD_THREAD: {"message": None, "status": "pendingInit"}},
    }
    notify("item/started", {"threadId": THREAD_ID, "turnId": TURN_ID, "item": spawn, "startedAtMs": stamp()})
    folder = os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "03")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "rollout-2026-03-03T09-00-00-" + CHILD_THREAD + ".jsonl"), "w") as handle:
        handle.write(CHILD_ROLLOUT)
    notify("item/completed", {"threadId": THREAD_ID, "turnId": TURN_ID,
                              "item": dict(spawn, status="completed"), "completedAtMs": stamp()})


def usage(counts):
    return {
        "inputTokens": counts[0], "cachedInputTokens": counts[1], "outputTokens": counts[2],
        "reasoningOutputTokens": 0, "totalTokens": counts[0] + counts[2],
    }


def see_skills(cwd):
    """What the real binary discovers at ``thread/start``: each skill folder under ``<cwd>/.agents/skills``."""
    root = os.path.join(cwd, ".agents", "skills")
    seen = {}
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            folder = os.path.join(root, name)
            if os.path.isfile(os.path.join(folder, "SKILL.md")):
                with open(os.path.join(folder, "SKILL.md"), encoding="utf-8") as handle:
                    seen[name] = {"text": handle.read(), "link": os.path.islink(folder)}
    with open(os.path.join(os.path.dirname(AUDIT), SKILLS_SEEN_NAME), "w", encoding="utf-8") as handle:
        json.dump(seen, handle)


def serve(on_turn, honour_interrupt=True):
    """Answer every request the client sends until its stdin closes.

    With ``honour_interrupt`` false the server acknowledges ``turn/interrupt`` and never ends the
    turn, which is what a vendor that ignores the cooperative stop looks like from the client."""
    for raw in sys.stdin:
        message = json.loads(raw)
        record_stdin(raw.rstrip("\\n"))
        method = message.get("method")
        if "id" not in message:
            continue
        if method == "initialize":
            reply(message, {"userAgent": "fake", "serverInfo": {"name": "codex-fake", "version": FAKE_VERSION}})
        elif method == "thread/start":
            see_skills(message["params"].get("cwd", "/tmp"))
            reply(message, thread_response(THREAD_ID, message["params"].get("cwd", "/tmp")))
        elif method == "thread/resume":
            reply(message, thread_response(message["params"]["threadId"], "/tmp"))
        elif method == "turn/start":
            reply(message, {"turn": {"id": TURN_ID, "items": [], "status": "inProgress"}})
            on_turn()
        elif method == "turn/interrupt":
            reply(message, {})
            if honour_interrupt:
                notify("turn/completed",
                       {"threadId": THREAD_ID, "turn": {"id": TURN_ID, "items": [], "status": "interrupted"}})
        else:
            reply(message, {})


def refuse_a_missing_home():
    """What the real 0.156.1 binary does before it answers anything: exit on a CODEX_HOME that
    is not a directory. A fake that started anyway let a launch that never created it pass."""
    home = os.environ.get("CODEX_HOME")
    if home is not None and not os.path.isdir(home):
        sys.stderr.write(f'Error: CODEX_HOME points to "{home}", but that path does not exist\\n')
        exit(1)


def refuse_an_unknown_argv():
    """What the real binary does with an argument it does not know: exit before it serves."""
    head, tail = sys.argv[1 : 1 + len(ACCEPTED_ARGV)], sys.argv[1 + len(ACCEPTED_ARGV) :]
    flags, overrides = tail[0::2], tail[1::2]
    known = all(flag == "-c" for flag in flags) and len(flags) == len(overrides)
    known = known and all(value.startswith(ACCEPTED_OVERRIDE_PREFIXES) for value in overrides)
    if head != ACCEPTED_ARGV or not known:
        sys.stderr.write(f"error: unexpected argument found in {sys.argv[1:]}\\n")
        exit(2)


refuse_an_unknown_argv()
refuse_a_missing_home()
'''
)


def _complete_turn(before_the_message: str = "") -> str:
    """The script of one complete turn, with ``before_the_message`` run after ``turn/started``."""
    return (
        _PREAMBLE
        + """
def turn():
    time.sleep(REGISTER_GRACE_S)
    notify("thread/started", {"thread": thread_response(THREAD_ID, os.getcwd())["thread"]})
    notify("turn/started", {"threadId": THREAD_ID,
                            "turn": {"id": TURN_ID, "items": [], "status": "inProgress"}})
"""
        + before_the_message
        + """
    item = {"type": "agentMessage", "id": "m1", "text": "hello from the fake", "phase": None}
    notify("item/started", {"threadId": THREAD_ID, "turnId": TURN_ID, "item": item, "startedAtMs": stamp()})
    notify("item/agentMessage/delta",
           {"threadId": THREAD_ID, "turnId": TURN_ID, "itemId": "m1", "delta": "hello from the fake"})
    notify("item/completed",
           {"threadId": THREAD_ID, "turnId": TURN_ID, "item": item, "completedAtMs": stamp()})
    notify("thread/tokenUsage/updated",
           {"threadId": THREAD_ID, "turnId": TURN_ID,
            "tokenUsage": {"total": usage((100, 8, 40)), "last": usage((100, 8, 40)),
                           "modelContextWindow": 200000}})
    notify("turn/completed",
           {"threadId": THREAD_ID, "turn": {"id": TURN_ID, "items": [item], "status": "completed"}})


serve(turn)
exit(0)
"""
    )


_RETRIED_ERROR = """
    notify("error", {"threadId": THREAD_ID, "turnId": TURN_ID, "willRetry": True,
                     "error": {"message": "stream disconnected",
                               "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 504}}}})
"""

CODEX_BODY = _complete_turn()
"""One scripted Codex turn: a thread, an agent message with its delta, a cut and the turn's end."""

CODEX_RETRIED_ERROR_BODY = _complete_turn(_RETRIED_ERROR)
"""`CODEX_BODY` with an ``error`` the server retries itself, sent on the wire as camelCase."""

_TOOL_AND_STDERR = """
    sys.stderr.write("fake app-server: one tool call\\n")
    sys.stderr.flush()
    tool = command_item("inProgress", None, "")
    notify("item/started", {"threadId": THREAD_ID, "turnId": TURN_ID, "item": tool, "startedAtMs": stamp()})
    notify("item/completed", {"threadId": THREAD_ID, "turnId": TURN_ID,
                              "item": command_item("completed", 0, "hi\\n"), "completedAtMs": stamp()})
"""

CODEX_SUBAGENT_BODY = _complete_turn("    spawn_a_child()\n")
"""`CODEX_BODY` with a ``spawnAgent`` call before the message, whose child's rollout is on disk."""

CODEX_TOOL_BODY = _complete_turn(_TOOL_AND_STDERR)
"""`CODEX_BODY` with one resolved tool call and one stderr line before the message: the turn the
stored-lines golden is recorded from."""

_TOOL_TURN = """
def turn():
    time.sleep(REGISTER_GRACE_S)
    notify("turn/started", {"threadId": THREAD_ID,
                            "turn": {"id": TURN_ID, "items": [], "status": "inProgress"}})
    item = command_item("inProgress", None, "")
    notify("item/started", {"threadId": THREAD_ID, "turnId": TURN_ID, "item": item, "startedAtMs": stamp()})
    notify("item/completed", {"threadId": THREAD_ID, "turnId": TURN_ID,
                              "item": command_item("completed", 0, "hi\\n"), "completedAtMs": stamp()})
"""


_SPAWN_TURN = """
def turn():
    time.sleep(REGISTER_GRACE_S)
    notify("turn/started", {"threadId": THREAD_ID,
                            "turn": {"id": TURN_ID, "items": [], "status": "inProgress"}})
    spawn_a_child()
"""


def _tool_then_silence(*, honour_interrupt: bool, turn: str = _TOOL_TURN) -> str:
    """One resolved tool call (``turn``), then a server that keeps answering and never ends the turn itself."""
    return (
        _PREAMBLE
        + turn
        + f"\nserve(turn, honour_interrupt={honour_interrupt})\n"
        + """deadline = time.monotonic() + SELF_DEADLINE_S
while time.monotonic() < deadline:
    time.sleep(0.05)
exit(97)
"""
    )


CODEX_TOOL_THEN_WAIT_BODY = _tool_then_silence(honour_interrupt=True)
"""One resolved tool call and then NOTHING more: the turn never ends by itself, so whatever the
runner was asked to enforce is what ends it. The `serve` loop keeps answering, which is what lets
the SDK's own ``turn/interrupt`` land and the fake's audit record it.

The silence after the tool item is the point. The runner's cap latches on that ``item/completed``,
and no further notification follows it — which is the shape a real turn has while the model
generates its next message. An adapter that only looked at the stop between notifications
would sit in the stream for ever and send no ``turn/interrupt``, and the audit is what says so.

The wait has its own deadline because nothing else bounds it: no ``pytest-timeout`` is configured,
so a cap or a stop that stopped latching would hang the suite instead of failing it."""

CODEX_SUBAGENT_THEN_WAIT_BODY = _tool_then_silence(honour_interrupt=True, turn=_SPAWN_TURN)
"""`CODEX_TOOL_THEN_WAIT_BODY` whose one call is the ``spawnAgent`` of `CODEX_SUBAGENT_BODY`."""

CODEX_TOOL_THEN_IGNORE_INTERRUPT_BODY = _tool_then_silence(honour_interrupt=False)
"""The same turn, from a vendor that acknowledges ``turn/interrupt`` and still never ends it.

The adapter's settle window then runs out and it cancels the turn while the turn is parked in
the stream, which is the path a vendor client has to survive without stranding a thread."""
