"""The fake ``freehand`` a conformance case launches, and the turns it can script.

The child writes Freehand's own ``--json`` vocabulary and names the session its ``--resume=`` value
gives, else `SESSION`. It reads its prompt from stdin to EOF, as ``-p -`` does. It reads
``config.json`` out of the ``FREEHAND_HOME`` it was given, and it writes what each entry of
``$FREEHAND_HOME/skills`` is to `SKILL_COPIES` beside its audit, which the audit then reads back. So a
probe reads what the CLI really received, not the launch the adapter believed it built. It appends
Freehand's journal records to ``$FREEHAND_HOME/sessions/<session>/log/journal.jsonl`` through
`coder_eval.testing.FOLLOW_WRITER`, each before the stdout line that Freehand writes after it.

`FREEHAND_BODY` writes a complete turn and exits. `FREEHAND_TOOL_THEN_WAIT_BODY` stops after one
resolved ``bash`` call and waits, so a cap, a deadline or a stop has something live to end.
`FREEHAND_JOURNAL_BODY` writes a turn of two generations whose ``bash`` call runs longer than one
poll of the follower.
"""

from __future__ import annotations

from coder_eval.testing import FOLLOW_WRITER


SELF_DEADLINE_S = 30
"""How long `FREEHAND_TOOL_THEN_WAIT_BODY` waits to be stopped before it fails the case by ending itself."""

SESSION = "freehand-conformance-session"
"""The session the fake names in its ``session`` line when its argv resumes none."""

SKILL_COPIES = "skill_copies.json"
"""The file beside the audit that holds ``{name: the text of its SKILL.md}`` for each folder in
``$FREEHAND_HOME/skills`` (``"link to <target>"`` for an entry that is a link), or ``null`` when that
folder does not exist."""

TOOL_SECONDS = 0.8
"""How long the ``bash`` call of `FREEHAND_JOURNAL_BODY` runs: more than one poll of the follower."""

_PREAMBLE = (
    FOLLOW_WRITER
    + f"SELF_DEADLINE_S = {SELF_DEADLINE_S}\nSESSION = {SESSION!r}\nSKILL_COPIES = {SKILL_COPIES!r}"
    + f"\nTOOL_SECONDS = {TOOL_SECONDS}"
    + """
argv = sys.argv[1:]
home = os.environ.get("FREEHAND_HOME", "")


def flag(name, default=""):
    for token in argv:
        if token.startswith(name + "="):
            return token[len(name) + 1:]
    return default


def offered(path):
    if os.path.islink(path):
        return "link to " + os.readlink(path)
    with open(os.path.join(path, "SKILL.md"), encoding="utf-8") as handle:
        return handle.read()


skills = os.path.join(home, "skills")
copies = None
if os.path.isdir(skills):
    copies = {name: offered(os.path.join(skills, name)) for name in sorted(os.listdir(skills))}
copies_file = os.path.join(os.path.dirname(AUDIT), SKILL_COPIES)
with open(copies_file, "w", encoding="utf-8") as handle:
    handle.write(json.dumps(copies))
os.environ[CONFIG_FILES_VAR] = os.pathsep.join([os.path.join(home, "config.json"), copies_file])
record_stdin(sys.stdin.read())


journal_file = os.path.join(home, "sessions", flag("--resume") or SESSION, "log", "journal.jsonl")


def event(**payload):
    write(json.dumps(payload))


def journal(turn, kind, **fields):
    append(journal_file, json.dumps({"ts": time.time(), "turn": turn, "kind": kind, **fields}))


def model_call(turn):
    journal(turn, "model_call", request_model=flag("--model", "claude-haiku-4-5-20251001"), input_tokens=50,
            cached_tokens=0, cache_write_tokens=0, output_tokens=10, reasoning_tokens=0, cost_usd=None)


def bash(turn, command, output, *, seconds=0.0):
    journal(turn, "tool_call", tool="bash", args=json.dumps({"command": command}))
    event(type="tool_start", name="bash", args={"command": command})
    time.sleep(seconds)
    journal(turn, "tool_result", tool="bash", exit_code=0, killed=False, duration_s=seconds)
    event(type="tool_end", name="bash", result=f"{output}\\n[exit 0, {seconds:.1f}s]")


def session():
    resumed = flag("--resume")
    event(type="session", schema=1, id=resumed or SESSION, path=os.path.join(home, "sessions"), version="0.1.5",
          resumed=bool(resumed))


def result(calls):
    usage = {"model_calls": calls, "tool_calls": calls - 1, "input_tokens": 50 * calls, "cached_tokens": 0,
             "cache_write_tokens": 0, "output_tokens": 10 * calls, "cost_usd": 0.0}
    event(type="result", status="done", summary="hello from the fake", session=os.path.join(home, "sessions"),
          model=flag("--model", "claude-haiku-4-5-20251001"), usage=usage)
"""
)

FREEHAND_BODY = (
    _PREAMBLE
    + """
session()
event(type="model_call", turn=1)
event(type="text", delta="hello from the fake")
model_call(1)
journal(1, "finish", status="done", summary="hello from the fake")
result(1)
exit(0)
"""
)
"""One scripted Freehand turn: the session, one text generation, its journal record and the ``result`` line."""

FREEHAND_JOURNAL_BODY = (
    _PREAMBLE
    + """
session()
event(type="model_call", turn=1)
model_call(1)
bash(1, "echo hi", "hi", seconds=TOOL_SECONDS)
event(type="model_call", turn=2)
event(type="text", delta="hello from the fake")
model_call(2)
journal(2, "finish", status="done", summary="hello from the fake")
result(2)
exit(0)
"""
)
"""Two generations, the first with one ``bash`` call: the poll reads the journal while the call runs, and
the final read after the exit reads the rest."""

FREEHAND_TOOL_THEN_WAIT_BODY = (
    _PREAMBLE
    + """
session()
event(type="model_call", turn=1)
model_call(1)
bash(1, "echo hi", "hi")
deadline = time.monotonic() + SELF_DEADLINE_S
while time.monotonic() < deadline:
    time.sleep(0.05)
exit(97)
"""
)
"""One resolved ``bash`` call and then nothing: the turn never ends by itself, so whatever the runner was
asked to enforce is what ends it.

The wait has its own deadline because nothing else bounds it: no ``pytest-timeout`` is configured,
so a cap or a stop that stopped latching would hang the suite instead of failing it."""
