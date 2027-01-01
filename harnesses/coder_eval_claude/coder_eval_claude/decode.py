"""Claude Code's stream-json lines, folded into facts (arch#harness-what-plugin-implements).

One `assistant` line is one *emission* of one API message, and several emissions share a
``message.id``. The API bills per message: every emission repeats the same input snapshot, and
the real output count arrives on that message's ``message_delta``. An emission is therefore
buffered until its message settles, and only then becomes a `GenerationEnded` — the input
buckets booked on the first emission of an id and a measured zero after, the delta's output
split over the emissions by content weight. A message settles on its own delta, when
another id opens on its thread, on the main thread's next ``requesting`` status, on the `result`
line, or at `finish`. One that no ``message_start`` announced also settles on a `user` line and at
a ``compact_boundary``.

Pure: one line in, facts out, no clock and no I/O (R10). `lines.py` reads one payload's values.

Rationale: docs/adr/0017-the-claude-code-harness.md#third-authentication-failed-retry
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from coder_eval.spi import (
    AgentErrorCategory,
    Applied,
    AttemptOutcome,
    Block,
    ContextCompacted,
    CostReported,
    ErrorCategory,
    Fact,
    FactBlock,
    FirstOutputSeen,
    GenerationEnded,
    GenerationStarted,
    HarnessApplied,
    HarnessError,
    HarnessLine,
    JsonLineDecoder,
    ModelTurnStarted,
    ProviderRetried,
    ProviderRetry,
    Refusal,
    RequestStarted,
    SessionId,
    SubagentStarted,
    ToolEnded,
    TurnEnded,
    Usage,
    UsageTotal,
    permission_status,
    sum_usage,
    token_count,
)
from coder_eval_claude import lines


SUBAGENT_MESSAGE_PREFIX = "subagent-"
"""What names the terminal generation a sub-agent hands back through its Agent tool result."""


@dataclass(frozen=True, slots=True)
class _Delta:
    """A message's own ``message_delta``: the cumulative output it really billed."""

    output: int | None
    reasoning: int | None


@dataclass(frozen=True, slots=True)
class _Emission:
    """One `assistant` line's blocks, and the message snapshot it repeated.

    ``reported`` is whether the line carried a usage object at all, which is a different thing
    from a usage object that omits a bucket.
    """

    blocks: tuple[FactBlock, ...]
    proxy: int
    snapshot: Usage
    reported: bool
    first: bool
    stop_reason: str | None
    model: str | None


@dataclass
class _Group:
    """The emissions of one message id on one thread, still waiting for their token counts."""

    message_id: str | None
    thread: str | None
    emissions: list[_Emission] = field(default_factory=list)


class ClaudeDecoder(JsonLineDecoder):
    """One replicate's decoder. `finish` flushes what is buffered and resets every per-turn map.

    The session's last running totals outlive a turn, because a resumed CLI restores them. It
    reads the stored bytes and nothing else, so a replay of a run's own stream reproduces the
    run's own trajectory field for field.
    """

    def __init__(self) -> None:
        self._session: lines.SessionTotals | None = None
        super().__init__()

    def _reset(self) -> None:
        self._groups: dict[str | None, _Group] = {}
        self._stream_ids: dict[str | None, str] = {}
        self._deltas: dict[str, _Delta] = {}
        self._announced: set[str] = set()
        self._unsettled: dict[str | None, tuple[str | None, Usage]] = {}
        self._booked: set[str] = set()
        self._threads: set[str] = set()
        self._thread_models: dict[str, str] = {}
        self._resolved: set[str] = set()
        self._main_model: str | None = None
        self._assistant_lines = 0
        self._surfaced = False
        self._api_error: AgentErrorCategory | None = None
        self._api_request_id: str | None = None
        self._ended_attempt = False

    def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
        """The facts one stdout line of stream-json carries."""
        del line
        match event.get("type"):
            case "system":
                return self._system(event)
            case "stream_event":
                return self._stream_event(event)
            case "assistant":
                return self._assistant(event)
            case "user":
                return self._user(event)
            case "result":
                return self._result(event)
            case _:
                return []

    def flush(self, outcome: AttemptOutcome) -> list[Fact]:
        """Whatever is still buffered.

        It never reads ``outcome``: the runner passes the finalize table's value and a replay
        passes the one the stream recorded, and a turn must decode the same either way.
        """
        del outcome
        return self._flush_all()

    def _system(self, data: dict[str, Any]) -> list[Fact]:
        """``init``, ``status``, ``api_retry`` and ``compact_boundary`` say something; the hook, task and
        thinking subtypes say nothing.

        Each ``api_retry`` before the end of the attempt is a `ProviderRetried`. The third
        ``authentication_failed`` retry of one request instead ends the attempt with ``agent_auth_error``: the
        line carries the CLI's own retry number, so recovered 401s of other requests never add up.
        After that, an ``api_retry`` says nothing. A ``task_*`` subtype carries a lossy
        per-sub-agent total that the Agent tool result reports exactly, so reading it would book the
        same tokens twice.
        """
        if (retry := lines.provider_retry(data)) is not None:
            return self._retried(data, retry)
        if data.get("subtype") == "compact_boundary":
            return self._compacted(data)
        if data.get("subtype") == "status":
            return self._status(data)
        if data.get("subtype") != "init":
            return []
        facts: list[Fact] = []
        session = lines.text_value(data.get("session_id"))
        if session is not None:
            facts.append(SessionId(session))
        facts.append(HarnessApplied(_applied(data)))
        return facts

    def _status(self, data: dict[str, Any]) -> list[Fact]:
        """``requesting`` starts a main-thread request; the end of a compaction restarts the one it delayed.

        A status of a sub-agent says nothing: it must not close the main message or restart its request.
        By ``requesting`` the last main message is over, so one that broke off with no
        ``message_delta`` closes here. At ``compact_result`` an open message still waits for its own, and
        keeps the request it answers.
        """
        if lines.thread_of(data) is not None:
            return []
        if data.get("status") == "requesting":
            return [*self._flush(None), RequestStarted()]
        return [RequestStarted()] if "compact_result" in data and None not in self._groups else []

    def _retried(self, data: dict[str, Any], retry: ProviderRetry) -> list[Fact]:
        if self._ended_attempt:
            return []
        number = lines.auth_retry_number(data)
        if number is None or number < lines.AUTH_RETRY_LIMIT:
            return [ProviderRetried(retry)]
        self._ended_attempt = True
        return [HarnessError(kind=ErrorCategory.AGENT_AUTH_ERROR, message=lines.REFUSED_CREDENTIAL, end_attempt=True)]

    def _compacted(self, data: dict[str, Any]) -> list[Fact]:
        """The thread's compaction, after its message that no ``message_start`` announced.

        An announced message keeps waiting for its own delta, so its real counts still arrive.
        """
        thread = lines.thread_of(data)
        metadata = data.get("compact_metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        return [
            *self._register(thread),
            *self._settle_unannounced(thread),
            ContextCompacted(
                trigger=lines.text_value(metadata.get("trigger")),
                pre_tokens=token_count(metadata.get("pre_tokens"), absent=None),
                post_tokens=token_count(metadata.get("post_tokens"), absent=None),
                thread=thread,
            ),
        ]

    def _stream_event(self, data: dict[str, Any]) -> list[Fact]:
        """``message_start`` opens a window; ``message_delta`` settles the message it belongs to.

        A ``message_delta`` names no message of its own, so the id is the last ``message_start``
        on its thread. A main-thread ``content_block_start`` is an output item. Every other event says
        nothing the completed `assistant` line does not repeat.
        """
        event = data.get("event")
        if not isinstance(event, dict):
            return []
        thread = lines.thread_of(data)
        if event.get("type") == "message_start":
            return self._message_start(event, thread)
        if event.get("type") == "message_delta":
            return self._message_delta(event, thread)
        if event.get("type") == "content_block_start" and thread is None:
            return [FirstOutputSeen()]
        return []

    def _message_start(self, event: dict[str, Any], thread: str | None) -> list[Fact]:
        message = event.get("message")
        if not isinstance(message, dict):
            return []
        message_id = lines.text_value(message.get("id"))
        if message_id is None:
            return []
        group = self._groups.get(thread)
        facts = self._flush(thread) if group is not None and group.message_id != message_id else []
        self._stream_ids[thread] = message_id
        self._announced.add(message_id)
        self._unsettled[thread] = (lines.text_value(message.get("model")), lines.snapshot(message.get("usage")))
        return [*facts, *self._register(thread), GenerationStarted(thread=thread)]

    def _message_delta(self, event: dict[str, Any], thread: str | None) -> list[Fact]:
        message_id = self._stream_ids.get(thread)
        if message_id is None:
            return []
        self._unsettled.pop(thread, None)
        usage = event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        self._deltas[message_id] = _Delta(
            output=lines.measured(usage, "output_tokens"), reasoning=lines.thinking_tokens(usage)
        )
        group = self._groups.get(thread)
        return self._flush(thread) if group is not None and group.message_id == message_id else []

    def _assistant(self, data: dict[str, Any]) -> list[Fact]:
        if lines.is_api_error(data):
            self._api_error = lines.api_error_kind(data)
            self._api_request_id = lines.api_request_id(data)
        message = data.get("message")
        message = message if isinstance(message, dict) else {}
        thread = lines.thread_of(data)
        message_id = lines.text_value(message.get("id"))
        model = lines.text_value(message.get("model"))
        facts = self._register(thread)
        facts += self._open(thread, message_id, model)
        self._note_model(thread, model)
        blocks, proxy, block_facts = lines.content_blocks(message.get("content"), thread)
        facts += block_facts
        first = message_id is None or message_id not in self._booked
        if message_id is not None:
            self._booked.add(message_id)
        usage = message.get("usage")
        self._groups[thread].emissions.append(
            _Emission(
                blocks=blocks,
                proxy=proxy,
                snapshot=lines.snapshot(usage),
                reported=isinstance(usage, dict),
                first=first,
                stop_reason=lines.text_value(message.get("stop_reason")),
                model=model,
            )
        )
        return facts

    def _note_model(self, thread: str | None, model: str | None) -> None:
        """The main thread counts its own emissions; a nested one only remembers its model."""
        if thread is None:
            self._assistant_lines += 1
            self._main_model = model or self._main_model
        elif model is not None:
            self._thread_models[thread] = model

    def _open(self, thread: str | None, message_id: str | None, model: str | None) -> list[Fact]:
        """Start a group for this message, closing whichever one this thread still had open.

        A main-thread message that no ``message_start`` announced opens its own window here: a
        stream recorded without partial messages would otherwise measure no generation at all. A
        nested thread never does: its first generation has no window. A message the CLI wrote
        itself (`lines.SYNTHETIC_MODEL`) starts no model turn; its step keeps that model name.
        """
        group = self._groups.get(thread)
        if group is not None and group.message_id == message_id:
            return []
        facts: list[Fact] = self._flush(thread) if group is not None else []
        if thread is None and (message_id is None or message_id not in self._announced):
            facts.append(GenerationStarted())
        self._groups[thread] = _Group(message_id=message_id, thread=thread)
        if model != lines.SYNTHETIC_MODEL:
            facts.append(ModelTurnStarted(turn_id=message_id, model=model or self._model_of(thread), thread=thread))
        return facts

    def _user(self, data: dict[str, Any]) -> list[Fact]:
        """A tool result closes the message that asked for it, then the calls it resolves."""
        thread = lines.thread_of(data)
        facts = self._settle_unannounced(thread)
        facts += self._register(thread)
        facts += self._subagent(data)
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "tool_result":
                    facts += self._tool_result(item, thread)
        return facts

    def _settle_unannounced(self, thread: str | None) -> list[Fact]:
        """Close the open message only when no ``message_start`` promised it a `message_delta`.

        An announced message still has its own delta to come, and that delta carries the real
        output and thinking counts; the snapshot every emission repeats undercounts them roughly
        tenfold. The `user` line of a fast in-process tool comes before that delta. A stream recorded
        without partial messages announces nothing, which is the case this trigger exists for.
        """
        group = self._groups.get(thread)
        if group is not None and group.message_id is not None and group.message_id in self._announced:
            return []
        return self._flush(thread)

    def _tool_result(self, item: dict[str, Any], thread: str | None) -> list[Fact]:
        call_id = lines.text_value(item.get("tool_use_id"))
        if call_id is None or call_id in self._resolved:
            return []
        self._resolved.add(call_id)
        content = item.get("content")
        failed = bool(item.get("is_error"))
        text = lines.result_text(content)
        status = (
            "error"
            if failed and lines.TOOL_RAN.match(text)
            else permission_status(failed, text, lines.PERMISSION_PHRASES)
        )
        return [
            ToolEnded(
                call_id,
                status,
                output=text or None,
                result_data=lines.parse_json_value(content),
                error=text if failed else None,
                thread=thread,
            )
        ]

    def _subagent(self, data: dict[str, Any]) -> list[Fact]:
        """A sub-agent's terminal generation, which is delivered as its Agent tool result.

        The nested thread's intermediate generations bubble up as ``parent_tool_use_id`` lines;
        the last one never streams, so its own breakdown rides on the result and is unmeasured.
        """
        result = data.get("tool_use_result")
        if not isinstance(result, dict) or "agentId" not in result:
            return []
        usage = result.get("usage")
        if not isinstance(usage, dict):
            return []
        call_id, text = lines.terminal_call(data)
        if call_id is None:
            return []
        handed_back = lines.snapshot(usage)
        self._surfaced = self._surfaced or any(handed_back.billed())
        facts = self._register(call_id)
        facts.append(
            GenerationEnded(
                message_id=f"{SUBAGENT_MESSAGE_PREFIX}{call_id}",
                blocks=_text_block(text),
                usage_delta=handed_back,
                model=lines.text_value(result.get("resolvedModel")) or self._model_of(call_id),
                thread=call_id,
            )
        )
        return facts

    def _result(self, data: dict[str, Any]) -> list[Fact]:
        """The turn's own line: the totals, the price, the label, and every buffer flushed.

        A message the CLI aborted is added to the total, and its cost is left to the rate card.
        """
        aborted = self._aborted()
        self._backfill(data.get("usage"))
        facts = self._flush_all()
        own = self._own_share(data)
        total, split = self._turn_total(own, aborted)
        if total is not None:
            facts.append(UsageTotal(total, by_model=split or None))
        cost = lines.reported_cost(own)
        if cost is not None and not aborted:
            facts.append(CostReported(cost, by_model=lines.reported_cost_by_model(own)))
        stop_reason = lines.text_value(data.get("stop_reason"))
        if stop_reason == "refusal":
            facts.append(Refusal(stop_reason))
        failure = lines.harness_error(data, api_error=self._api_error, request_id=self._api_request_id)
        if failure is not None and not self._ended_attempt:
            facts.append(failure)
        facts.append(
            TurnEnded(
                stop_reason=stop_reason,
                harness_reported_turns=lines.int_value(data.get("num_turns")),
                assistant_turns=self._assistant_lines,
                result_subtype=lines.text_value(data.get("subtype")),
                is_error=bool(data["is_error"]) if data.get("is_error") is not None else None,
            )
        )
        return facts

    def _own_share(self, data: dict[str, Any]) -> dict[str, Any]:
        """``data`` reduced to this turn's share of its session's running totals.

        A resumed CLI reports the totals of every turn of its session so far, so the same
        session's previous `result` line is subtracted. Without one, or when the totals do not
        continue it, the line is booked whole. Either way it becomes the next baseline, unless it
        names no session or no ``modelUsage``.
        """
        earlier = self._session
        self._session = lines.session_totals(data) or earlier
        if earlier is None or earlier.session != lines.text_value(data.get("session_id")):
            return data
        return lines.since(data, earlier) or data

    def _aborted(self) -> list[tuple[str | None, Usage]]:
        """Each thread's last started message that no delta settled: its model and start snapshot.

        The CLI's own total and cost leave such a message out. The snapshot is a lower bound of what it billed.
        """
        return [(model or self._model_of(thread), started) for thread, (model, started) in self._unsettled.items()]

    def _turn_total(
        self, data: dict[str, Any], aborted: list[tuple[str | None, Usage]]
    ) -> tuple[Usage | None, dict[str, Usage] | None]:
        """The `result` line's total and split, with each aborted message added in each bucket they measure."""
        split = self._split(data)
        total = sum_usage(*split.values()) if split is not None else self._total(data)
        if not aborted or total is None:
            return total, split
        merged = _with_aborted(split, aborted) if split is not None else None
        if merged is not None:
            return sum_usage(*merged.values()), merged
        for _, started in aborted:
            total = _add_measured(total, started)
        return total, None

    def _backfill(self, usage: object) -> None:
        """An emission the CLI gave no message id gets the result's own snapshot instead.

        Its per-message counts were never sent, and with no id nothing can double-count it.
        """
        group = self._groups.get(None)
        if group is None or group.message_id is not None or not group.emissions or not isinstance(usage, dict):
            return
        last = group.emissions[-1]
        group.emissions[-1] = _Emission(
            blocks=last.blocks,
            proxy=last.proxy,
            snapshot=lines.snapshot(usage),
            reported=True,
            first=last.first,
            stop_reason=last.stop_reason,
            model=last.model,
        )

    def _total(self, data: dict[str, Any]) -> Usage | None:
        """With no ``modelUsage``, the turn's total, or ``None`` when the emissions already are it.

        ``usage`` is a snapshot, so it stands only for a turn whose emissions surfaced no tokens.
        """
        if self._surfaced:
            return None
        usage = data.get("usage")
        return lines.snapshot(usage) if isinstance(usage, dict) else None

    @staticmethod
    def _split(data: dict[str, Any]) -> dict[str, Usage] | None:
        """``modelUsage`` by model, when the line has one: the turn's authoritative total and split,
        except a message the CLI aborted.

        It covers the sub-agents the stream under-reports. The CLI's own figure counts the whole
        session; `_result` passes the turn's share (`_own_share`).
        """
        model_usage = data.get("modelUsage")
        return lines.model_usage_split(model_usage) if isinstance(model_usage, dict) and model_usage else None

    def _flush_all(self) -> list[Fact]:
        facts: list[Fact] = []
        for thread in list(self._groups):
            facts += self._flush(thread)
        return facts

    def _flush(self, thread: str | None) -> list[Fact]:
        """Settle one thread's open message: every emission becomes a `GenerationEnded`."""
        group = self._groups.pop(thread, None)
        if group is None:
            return []
        delta = self._deltas.pop(group.message_id, None) if group.message_id is not None else None
        outputs = _outputs(group.emissions, delta)
        facts: list[Fact] = []
        for index, emission in enumerate(group.emissions):
            thinking = delta.reasoning if delta is not None and index == 0 else None
            usage = _booked(emission, outputs[index], thinking)
            self._surfaced = self._surfaced or any(usage.billed())
            facts.append(
                GenerationEnded(
                    message_id=group.message_id,
                    blocks=emission.blocks,
                    usage_delta=usage,
                    stop_reason=emission.stop_reason,
                    model=emission.model or self._model_of(thread),
                    thread=thread,
                )
            )
        return facts

    def _register(self, thread: str | None) -> list[Fact]:
        """A sub-agent's steps hang off the call that spawned it, so the kernel is told once."""
        if thread is None or thread in self._threads:
            return []
        self._threads.add(thread)
        return [SubagentStarted(thread=thread, parent_call_id=thread)]

    def _model_of(self, thread: str | None) -> str | None:
        return self._main_model if thread is None else self._thread_models.get(thread, self._main_model)


def _applied(data: dict[str, Any]) -> Applied:
    """What the CLI said it started with: its model, its skills, the built-in tools and the MCP tools it listed.

    ``system_prompt_semantics`` stays unset: no CLI line reads the regime back, and `Applied` is
    what the harness reported it used. The regime the run asked for is in ``plan.json``.
    """
    tools = data.get("tools")
    skills = data.get("skills")
    names = [str(name) for name in tools] if isinstance(tools, list) else None
    return Applied(
        model=lines.text_value(data.get("model")),
        skills_listed=[str(name) for name in skills] if isinstance(skills, list) else None,
        tools_listed=None if names is None else [name for name in names if not name.startswith("mcp__")],
        mcp_tools=None if names is None else [name for name in names if name.startswith("mcp__")],
    )


def _with_aborted(split: dict[str, Usage], aborted: list[tuple[str | None, Usage]]) -> dict[str, Usage] | None:
    """``modelUsage`` by model with each aborted snapshot added to its model's entry, or ``None``
    when a snapshot's model is not a key: the split is then unsound."""
    merged = dict(split)
    for model, snapshot in aborted:
        if model not in merged:
            return None
        merged[model] = _add_measured(merged[model], snapshot)
    return merged


def _add_measured(usage: Usage, snapshot: Usage) -> Usage:
    """``usage`` with ``snapshot`` added to each bucket it measured; one it left ``None`` stays so (R04)."""
    return Usage(
        **{
            bucket: None if (value := getattr(usage, bucket)) is None else value + (getattr(snapshot, bucket) or 0)
            for bucket in Usage.model_fields
        }
    )


def _text_block(text: str) -> tuple[FactBlock, ...]:
    """The one block a sub-agent's hand-back carries, or none when it answered with nothing."""
    return (FactBlock(Block(kind="text", sequence=0), text),) if text else ()


def _outputs(emissions: list[_Emission], delta: _Delta | None) -> list[int | None]:
    """Each emission's output: the delta split by weight, else the snapshot each one repeated.

    The snapshot is one message-level figure every emission carries again, so it is booked like
    the input buckets — on the first emission only, or two emissions of one message would bill
    twice what the message really billed.
    """
    if delta is None or delta.output is None:
        return [_once(emission.snapshot.output, emission.first) for emission in emissions]
    return list(lines.distribute_output(delta.output, [emission.proxy for emission in emissions]))


def _booked(emission: _Emission, output: int | None, reasoning: int | None) -> Usage:
    """One emission's delta: the input buckets once per message, the output share, the thinking.

    ``uncached_input`` and ``output`` are what the ``GENERATION`` contract promises a budget can
    be enforced on, so an emission whose line carried NO usage object books a measured zero for
    the two of them: an older CLI's stream still folds, and the `result` line's total is what
    reconciles the turn. A usage object that merely omits a bucket leaves it unmeasured (R04), so
    a decoder that stopped reading one is still sensed — by `assert_buckets` for the cache pair,
    and by that same refusal for the two the contract promises.
    """
    snapshot = emission.snapshot
    return Usage(
        uncached_input=_required(_once(snapshot.uncached_input, emission.first), emission.reported),
        output=_required(output, emission.reported),
        cache_creation=_once(snapshot.cache_creation, emission.first),
        cache_read=_once(snapshot.cache_read, emission.first),
        reasoning=reasoning,
    )


def _once(value: int | None, first: bool) -> int | None:
    """A bucket the message reported, booked on its first emission and a measured zero after."""
    if value is None:
        return None
    return value if first else 0


def _required(value: int | None, reported: bool) -> int | None:
    """A bucket the contract promises, completed only where the line measured nothing at all."""
    if value is not None or reported:
        return value
    return 0
