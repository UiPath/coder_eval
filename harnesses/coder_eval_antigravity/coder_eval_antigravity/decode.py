"""Antigravity steps, stored as ``{"method", "params"}`` lines, folded into facts.

The SDK yields each step again every time it changes, so a call is keyed by the SDK's own id and,
when it names none, by its ``(trajectory_id, step_index)`` and its place in the step; a call is
opened once and closed once, whatever the step says later. One generation opens at the first
model step that brings new content or a new call, and a usage report cuts it: its blocks are the
thinking, the reply and every call first seen since the last cut, in order. A usage report is a
rise between two ``coder_eval/usage`` readings of the conversation's cumulative usage.

Pure: one stored line in, facts out, no clock and no I/O (R10). The runner stamps every fact under
``TURN_CLOCK``, so none here carries a stamp.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from coder_eval.spi import (
    AttemptOutcome,
    Block,
    BucketExpectation,
    ErrorCategory,
    Fact,
    FactBlock,
    GenerationEnded,
    GenerationStarted,
    HarnessError,
    HarnessLine,
    JsonLineDecoder,
    ModelTurnStarted,
    SessionId,
    TextDelta,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    Usage,
    as_object,
    renamed_args,
    sequenced,
    text_field,
    token_count,
)
from coder_eval_antigravity.contract import (
    ARG_RENAME,
    AUTH_HTTP_CODES,
    IDLE_NOTIFICATION,
    NATIVE_TO_CANONICAL,
    RESULT_ARG_KEYS,
    SESSION_NOTIFICATION,
    SOURCE_MODEL,
    SOURCE_SYSTEM,
    STATUS_ACTIVE,
    STATUS_DONE,
    STATUS_ERROR,
    STEP_NOTIFICATION,
    TARGET_USER,
    TYPE_TEXT_RESPONSE,
    TYPE_THINKING,
    USAGE_NOTIFICATION,
)


RESULT_TEXT_KEYS = ("combined_output", "diff_block", "output", "results", "summary")
"""Where a finished call's result text is read from, in order; the step's own content is last."""

COMPLETED = "completed"
"""The label a turn the SDK ended on an idle conversation carries."""

UNBILLED = Usage()
"""What the blocks no usage report closed cost: nothing measured them (R04)."""

BACKGROUNDED_TOOL = NATIVE_TO_CANONICAL["run_command"]
"""The canonical tool whose call can be a backgrounded job: ``Bash``, the harness's ``run_command``."""

TOOL_FAILED = "tool failed"
"""A failed call's error when its step names none."""

AUTH_FAILED = "the Gemini API refused the credential"
"""A refused credential's message when its step names none."""


class AntigravityDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` flushes the turn and resets every per-turn buffer."""

    def _reset(self) -> None:
        self._turn = 1
        self._generations = 0
        self._generation_open = False
        self._blocks: list[FactBlock] = []
        self._seen: set[str] = set()
        self._closed: set[str] = set()
        self._input_keys: dict[str, frozenset[str]] = {}
        self._canonical: dict[str, str] = {}
        self._last_status: dict[str, str] = {}
        self._replied = False
        self._reading: dict[str, int | None] | None = None
        self._reply_active = False
        self._held: dict[str, Any] | None = None

    @property
    def has_orphaned_tool_call(self) -> bool:
        """Whether a ``run_command`` nobody closed was last seen ACTIVE: a job the model backgrounded.

        An allowlist on ACTIVE: a call left WAITING_FOR_USER, CANCELED or UNKNOWN will never
        finish on its own, so the host's close must not wait for it. An allowlist on the tool as
        well: only a ``run_command`` is a process left running on purpose; a subagent left ACTIVE is
        work the root resumes when it is notified, so its turn is not finished.
        A closed call is never an orphan, whatever a later step said. Read-only, so the decoder
        stays pure (R10).
        """
        return any(
            cid not in self._closed and status == STATUS_ACTIVE and self._canonical.get(cid) == BACKGROUNDED_TOOL
            for cid, status in self._last_status.items()
        )

    @property
    def ended_on_a_reply(self) -> bool:
        """Whether the last step was the model's finished reply to the user: its turn is over.

        Any later step, the model's or the harness's, clears it, except a step that only updates
        calls already seen: the SDK re-sends a running call's step while its job runs. Read-only (R10).
        """
        return self._replied

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stored notification carries."""
        method = event.get("method")
        if not isinstance(method, str):
            return []
        self._turn = line.turn
        params = as_object(event.get("params"))
        if method == STEP_NOTIFICATION:
            return self._step(params)
        if method == SESSION_NOTIFICATION:
            found = params.get("conversation_id")
            return [SessionId(found)] if isinstance(found, str) and found else []
        if method == IDLE_NOTIFICATION:
            return [*self._release(), TurnEnded(result_subtype=COMPLETED, is_error=False)]
        if method == USAGE_NOTIFICATION:
            return self._reading_line(params)
        return []

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """A rise still held for the reply, then the blocks no usage report cut, as one unmeasured generation.

        It never reads ``outcome``: the idle line is what says the turn ended, because the
        adapter's turn also ends cleanly when the binary hung up mid-turn.
        """
        del outcome
        facts = self._release()
        if self._blocks:
            facts += self._cut(UNBILLED)
        return facts

    def _step(self, step: dict[str, Any]) -> list[Fact]:
        kind, status, source = text_field(step, "type"), text_field(step, "status"), text_field(step, "source")
        reply = kind == TYPE_TEXT_RESPONSE and source == SOURCE_MODEL and text_field(step, "target") == TARGET_USER
        done = status in (STATUS_DONE, STATUS_ERROR)
        if reply or not self._only_updates_seen_calls(step):
            self._replied = reply and status == STATUS_DONE
        starts = self._starts_generation(step, source)
        facts = self._release() if starts and not reply else []
        facts += self._open_generation() if starts else []
        delta = text_field(step, "content_delta")
        if reply and delta:
            facts.append(TextDelta(delta))
        for index, call in enumerate(_calls(step)):
            facts += self._call(call, step, index, status=status, done=done)
        if done:
            self._record_content(step, kind, reply=reply)
        if reply and status == STATUS_ACTIVE:
            self._reply_active = True
        elif reply:
            facts += self._release()
        facts += _refused_credential(step, source, status)
        return facts

    def _only_updates_seen_calls(self, step: dict[str, Any]) -> bool:
        calls = _calls(step)
        return bool(calls) and all(_call_id(call, step, index) in self._seen for index, call in enumerate(calls))

    def _starts_generation(self, step: dict[str, Any], source: str) -> bool:
        """Whether this step is the model speaking: new content, or a call not seen before.

        A DONE step for a call already open is its result landing, not a model turn, and a
        SYSTEM or USER step never opens one.
        """
        if source != SOURCE_MODEL:
            return False
        calls = _calls(step)
        if calls:
            return any(_call_id(call, step, index) not in self._seen for index, call in enumerate(calls))
        content = ("thinking", "thinking_delta", "content", "content_delta")
        return any(text_field(step, key) for key in content)

    def _open_generation(self) -> list[Fact]:
        """Open the inner turn and the window for the generation now arriving; nothing while one is open."""
        if self._generation_open:
            return []
        self._generation_open = True
        return [ModelTurnStarted(turn_id=self._message_id()), GenerationStarted()]

    def _message_id(self) -> str:
        return f"antigravity-{self._turn}-msg-{self._generations}"

    def _call(self, call: dict[str, Any], step: dict[str, Any], index: int, *, status: str, done: bool) -> list[Fact]:
        """Open a call the first time it is seen, and close it the first time a step says it finished.

        The ``tool_use`` block joins the generation that first names the call. The rise that
        bills a model call can land one step late, after the NEXT call's first step, and then
        the block is cut with the earlier call's tokens (measured on a refused call).
        """
        cid = _call_id(call, step, index)
        native = str(call.get("name") or "")
        args = as_object(call.get("args"))
        self._last_status[cid] = status
        facts: list[Fact] = []
        if cid not in self._seen:
            self._seen.add(cid)
            self._canonical[cid] = NATIVE_TO_CANONICAL.get(native, native)
            self._input_keys[cid] = frozenset(args)
            facts.append(ToolStarted(cid, self._canonical[cid], native, args=self._parameters(cid, args)))
            self._blocks.append(FactBlock(Block(kind="tool_use", sequence=0, tool_use_id=cid)))
        if done and cid not in self._closed:
            self._closed.add(cid)
            facts.append(self._ended(cid, args, step, errored=status == STATUS_ERROR))
        return facts

    def _ended(self, cid: str, args: dict[str, Any], step: dict[str, Any], *, errored: bool) -> ToolEnded:
        """How a call ended: an ERROR step or a non-zero exit code fails it; the result is stored whole."""
        failed = errored or args.get("exit_code") not in (None, 0)
        result = (
            next((args[key] for key in RESULT_TEXT_KEYS if args.get(key)), None) or text_field(step, "content") or None
        )
        return ToolEnded(
            cid,
            "error" if failed else "success",
            output=str(result) if result is not None else None,
            error=(text_field(step, "error") or TOOL_FAILED) if failed else None,
            args=self._parameters(cid, args),
        )

    def _parameters(self, cid: str, args: dict[str, Any]) -> dict[str, Any]:
        """The model's own inputs, renamed to the canonical keys.

        A key is the harness's result payload, and dropped, when it is a known result key or when
        it was not among the keys the call carried when it was first seen.
        """
        inputs = self._input_keys[cid]
        kept = {key: value for key, value in args.items() if key in inputs and key not in RESULT_ARG_KEYS}
        return renamed_args(kept, ARG_RENAME.get(self._canonical[cid], {}))

    def _record_content(self, step: dict[str, Any], kind: str, *, reply: bool) -> None:
        thinking, content = text_field(step, "thinking"), text_field(step, "content")
        if kind == TYPE_THINKING and thinking:
            self._blocks.append(FactBlock(Block(kind="thinking", sequence=0), thinking))
        elif reply and content:
            self._blocks.append(FactBlock(Block(kind="text", sequence=0), content))

    def _reading_line(self, reading: dict[str, Any]) -> list[Fact]:
        """A rise of the cumulative usage since the last reading, booked as one usage report.

        A rise that lands while the model's reply is still ACTIVE bills that reply, so it is held
        until the reply leaves ACTIVE, or another model step opens a generation (`_release`). A
        later reading replaces it and covers it; one in which a count fell books it first.

        The turn's first reading is its baseline and books nothing. A count the earlier reading
        left ``None`` counts from ``0``: a new conversation's baseline counts nothing yet. A count
        the current reading leaves ``None`` stays ``None`` (R04), and the next rise is measured
        from the last number it had. A reading in which any count fell is the new baseline and
        books nothing, never a negative delta.
        """
        if not self._reply_active or self._reading is None:
            return self._book(reading)
        held, self._held = self._held, reading
        if held is None or not _fell(held, reading):
            return []
        self._held = None
        return self._book(held) + self._book(reading)

    def _book(self, reading: dict[str, Any]) -> list[Fact]:
        now = {key: token_count(reading.get(key), absent=None) for key in COUNT_KEYS}
        earlier = self._reading
        if earlier is None:
            self._reading = now
            return []
        self._reading = {key: earlier[key] if count is None else count for key, count in now.items()}
        delta = {key: None if count is None else count - (earlier[key] or 0) for key, count in now.items()}
        if any(count is not None and count < 0 for count in delta.values()) or not _names_traffic(delta):
            return []
        return self._cut(breakdown(delta))

    def _release(self) -> list[Fact]:
        """The held rise, booked now that the reply it bills settled, another generation opens or
        the turn is flushing."""
        held, self._held, self._reply_active = self._held, None, False
        return self._book(held) if held is not None else []

    def _cut(self, usage: Usage) -> list[Fact]:
        facts = self._open_generation()
        facts.append(
            GenerationEnded(
                message_id=self._message_id(),
                blocks=sequenced(self._blocks),
                usage_delta=usage,
            )
        )
        self._generations += 1
        self._blocks = []
        self._generation_open = False
        return facts


COUNT_KEYS = ("prompt_token_count", "cached_content_token_count", "candidates_token_count", "thoughts_token_count")
"""The counts a Gemini ``UsageMetadata`` reports that a bucket is built from.

``total_token_count`` is prompt + candidates + thoughts, the prompt holding the cached count
(ADR 0018#antigravity-fresh-input-excludes-cache), and no bucket reads it. Named once, because
`breakdown` maps them onto buckets while `_names_traffic` asks whether any of them moved, and a name
that drifted between the two would make an all-zero report open a generation it should not. Both
readers are order- and length-insensitive, so a fifth key added here costs neither of them a change."""


REPORTED_BUCKETS: Mapping[str, BucketExpectation] = {
    "uncached_input": "reported",
    "output": "reported",
    "cache_read": "reported",
    "reasoning": "reported",
    "cache_creation": "absent",
}
"""What `breakdown` fills on every billed generation, in `coder_eval.testing.assert_buckets` terms.

`cache_creation` is absent: Gemini charges no cache-write fee, so the decoder leaves it unmeasured
rather than booking a zero (R04). The recorded-stream replay and the live suite both assert it."""


def breakdown(usage: dict[str, Any]) -> Usage:
    """One Gemini ``UsageMetadata`` as the buckets a record holds.

    The binary's ``prompt_token_count`` holds the cached tokens, so the fresh input is the prompt
    less the cached count, and is unmeasured when that count is unmeasured or larger
    (ADR 0018#antigravity-fresh-input-excludes-cache). Gemini bills thinking as output, so
    ``output`` adds the two. It charges no cache-write fee, so ``cache_creation`` is absent, never
    ``0`` (R04).
    """
    counted = {key: token_count(usage.get(key), absent=None) for key in COUNT_KEYS}
    prompt, cached = counted["prompt_token_count"], counted["cached_content_token_count"]
    candidates, thoughts = counted["candidates_token_count"], counted["thoughts_token_count"]
    return Usage(
        uncached_input=None if prompt is None or cached is None or cached > prompt else prompt - cached,
        output=None if candidates is None or thoughts is None else candidates + thoughts,
        cache_read=cached,
        reasoning=thoughts,
    )


def _fell(earlier: dict[str, Any], later: dict[str, Any]) -> bool:
    """Whether any count the two readings both measured is lower in the later one."""
    counts = [
        (token_count(earlier.get(key), absent=None), token_count(later.get(key), absent=None)) for key in COUNT_KEYS
    ]
    return any(before is not None and after is not None and after < before for before, after in counts)


def _names_traffic(usage: dict[str, Any]) -> bool:
    """Whether a usage report says any token moved; an all-zero one needs no generation of its own."""
    return any(token_count(usage.get(key), absent=None) for key in COUNT_KEYS)


def _refused_credential(step: dict[str, Any], source: str, status: str) -> list[Fact]:
    """A SYSTEM error step that names a refused credential, which the SDK then raises on.

    Classified by the step's structured HTTP code and never by its message. Any other SYSTEM
    error is the runner's to read: the SDK logs it and the harness may still recover.
    """
    code = step.get("http_code")
    if source != SOURCE_SYSTEM or status != STATUS_ERROR or not isinstance(code, int) or code not in AUTH_HTTP_CODES:
        return []
    kind = ErrorCategory.AGENT_AUTH_ERROR
    return [HarnessError(kind=kind, message=text_field(step, "error") or AUTH_FAILED)]


def _call_id(call: dict[str, Any], step: dict[str, Any], index: int) -> str:
    """The SDK's own id for a call, or one scoped by trajectory, step index and position.

    A step index is only unique within a trajectory, which is why the SDK keys its own step
    tracking on ``(trajectory_id, step_index)``: a sub-agent reuses the main trajectory's low
    indices. The position tells two id-less calls of one step apart.
    """
    found = call.get("id")
    if isinstance(found, str) and found:
        return found
    trajectory = text_field(step, "trajectory_id")
    position = f"{trajectory}:{step.get('step_index')}" if trajectory else str(step.get("step_index"))
    return f"{call.get('name')}_{position}_{index}"


def _calls(step: dict[str, Any]) -> list[dict[str, Any]]:
    found = step.get("tool_calls")
    return [as_object(call) for call in found] if isinstance(found, list) else []
