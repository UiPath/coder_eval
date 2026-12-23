"""A Codex sub-agent's work, folded onto its own thread.

Codex bills a child thread separately and streams none of its inner work to the parent. Two
things carry it back: the `collabAgentToolCall` item, whose `agents_states` holds the message the
child returned, and the rollout `after` mines and notifies as a ``coder_eval/rollout`` line. Both
are read here, and exactly one of them may book a thread — the fallback is flushed at the end of
the turn, where the decoder knows whether a rollout covered it (arch#codex).

Pure: items and stored notifications in, facts out (R10).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, get_args

from coder_eval.spi import (
    Block,
    Fact,
    FactBlock,
    GenerationEnded,
    ModelTurnStarted,
    ObservationStatus,
    SubagentStarted,
    ToolEnded,
    ToolStarted,
    as_object,
    sequenced,
)
from coder_eval_codex import items as read
from coder_eval_codex.contract import COLLAB_SPAWN_TOOL, CONTENT_ITEM_TYPES
from coder_eval_codex.usage import UNBILLED, breakdown, names_traffic


CALL_PREFIX = "sub"
"""What a recovered inner call id opens with, so it cannot collide with the parent's own ids."""

type Mint = Callable[[], str]
"""What the decoder hands in to name the next generation: the ids are the decoder's own count."""

_STATUSES: dict[str, ObservationStatus] = {status: status for status in get_args(ObservationStatus)}
"""Each status a mined rollout item may carry, as the `ToolEnded` status it is."""


@dataclass(slots=True)
class Subagents:
    """One turn's child threads: who spawned each, what it returned, and what was mined for it."""

    parent_call: dict[str, str] = field(default_factory=dict)
    model: dict[str, str | None] = field(default_factory=dict)
    results: dict[str, str] = field(default_factory=dict)
    mined: set[str] = field(default_factory=set)

    @property
    def pending(self) -> tuple[tuple[str, str | None], ...]:
        """Each child thread a spawn opened, with the model it ran, for the driver that mines it."""
        return tuple((thread, self.model.get(thread)) for thread in self.parent_call)

    def collab_completed(self, item: dict[str, Any], call_id: str) -> list[Fact]:
        """A spawn registers its children; any collab call may carry a child's reply.

        Only ``spawnAgent`` opens a thread: ``wait`` and messaging act on one already open, so
        they are not new sub-agents and register nothing.
        """
        facts: list[Fact] = []
        if read.status_value(item.get("tool")) == COLLAB_SPAWN_TOOL:
            model = item.get("model")
            for thread in read.spawned_threads(item):
                self.parent_call[thread] = call_id
                self.model[thread] = str(model) if model else None
                facts.append(SubagentStarted(thread=thread, parent_call_id=call_id))
        for thread, message in read.collab_results(item).items():
            if thread in self.parent_call:
                self.results[thread] = message
        return facts

    def rollout(self, params: dict[str, Any], mint: Mint) -> list[Fact]:
        """One generation mined out of a child's on-disk rollout, read off a stored line.

        A billed generation with no blocks is still booked, as a cut on the main thread is; one
        with neither blocks nor traffic is nothing, and does not count as the child's rollout, so
        the child's returned message still reaches `fallback`.
        """
        thread = params.get("thread_id")
        if not isinstance(thread, str) or not thread:
            return []
        blocks: list[FactBlock] = []
        facts: list[Fact] = []
        found = params.get("items")
        for item in found if isinstance(found, list) else []:
            entry = item if isinstance(item, dict) else {}
            facts += _rollout_item(entry, thread, blocks)
        if not blocks and not names_traffic(as_object(params.get("tokens"))):
            return facts
        self.mined.add(thread)
        facts.append(
            GenerationEnded(
                message_id=mint(),
                blocks=sequenced(blocks),
                usage_delta=breakdown(params.get("tokens")),
                model=params.get("model") if isinstance(params.get("model"), str) else None,
                thread=thread,
            )
        )
        return facts

    def fallback(self, mint: Mint) -> list[Fact]:
        """A spawned child's returned message, for every thread no mined rollout covered."""
        facts: list[Fact] = []
        for thread in self.parent_call:
            message = self.results.get(thread)
            if thread in self.mined or not message:
                continue
            facts.append(
                GenerationEnded(
                    message_id=mint(),
                    blocks=(FactBlock(Block(kind="text", sequence=0), message),),
                    model=self.model.get(thread),
                    thread=thread,
                )
            )
        return facts


def _rollout_item(entry: dict[str, Any], thread: str, blocks: list[FactBlock]) -> list[Fact]:
    """One recovered item: a nested call with its result, or a block of the child's own text."""
    if entry.get("kind") == "tool":
        call_id = f"{CALL_PREFIX}:{thread}:{entry.get('call_id')}"
        name = str(entry.get("tool_name") or "Tool")
        arguments = entry.get("parameters")
        blocks.append(FactBlock(Block(kind="tool_use", sequence=0, tool_use_id=call_id)))
        return [
            ToolStarted(call_id, name, name, args=arguments if isinstance(arguments, dict) else {}, thread=thread),
            ToolEnded(
                call_id,
                _rollout_status(entry),
                output=str(entry.get("result_summary") or "") or None,
                thread=thread,
            ),
        ]
    if entry.get("kind") == "text":
        blocks.append(FactBlock(Block(kind="text", sequence=0), str(entry.get("text") or "")))
    return []


def _rollout_status(entry: dict[str, Any]) -> ObservationStatus:
    """A mined call's status: its own `status`, ``unknown`` when that is no status at all.

    An item with no `status` key reads ``is_error``: true is ``error``, else ``success``, so a
    re-derive of a stored run keeps its grades (ADR 0004#replay-rederive-read-stream).
    """
    if "status" not in entry:
        return "error" if entry.get("is_error") else "success"
    status = entry["status"]
    return _STATUSES.get(status, "unknown") if isinstance(status, str) else "unknown"


def rebuilt_generations(items: list[dict[str, Any]], mint: Mint) -> list[Fact]:
    """The terminal `Turn.items`, when the stream carried no generation of its own.

    Items carry no per-item stamp, so each rebuilt generation is unmeasured in time and unbilled
    in tokens; an agent message ends the group it belongs to, as 0.12.7's fallback does.
    """
    facts: list[Fact] = []
    group: list[FactBlock] = []
    for item in items:
        item_type = item.get("type")
        if not isinstance(item_type, str):
            continue
        if item_type not in CONTENT_ITEM_TYPES:
            group.append(FactBlock(Block(kind="tool_use", sequence=0, tool_use_id=str(item.get("id") or ""))))
        elif item_type == "reasoning":
            text = joined_text(item)
            if text:
                group.append(FactBlock(Block(kind="thinking", sequence=0), text))
        elif item_type == "agentMessage":
            body = item.get("text")
            if isinstance(body, str) and body:
                group.append(FactBlock(Block(kind="text", sequence=0), body))
            facts += _group(group, mint)
            group = []
    return facts + _group(group, mint)


def _group(group: list[FactBlock], mint: Mint) -> list[Fact]:
    if not group:
        return []
    message_id = mint()
    return [
        ModelTurnStarted(turn_id=message_id),
        GenerationEnded(message_id=message_id, blocks=sequenced(group), usage_delta=UNBILLED),
    ]


def joined_text(item: dict[str, Any]) -> str:
    """A reasoning item's own text: its content parts, or its summary, joined in order."""
    parts = item.get("content") or item.get("summary") or []
    if not isinstance(parts, list):
        return ""
    return "\n".join(part for part in parts if isinstance(part, str) and part)
