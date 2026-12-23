"""What one Claude Code stream-json line says, read value by value.

Everything here is a pure reading of one payload: the four token buckets of an Anthropic usage
object, the content blocks of a message, the totals and the failure a `result` reports, and the
Agent hand-back a sub-agent's terminal generation rides on. The fold ACROSS lines — which
emissions belong to which message, and when a message settles — is `decode.py`'s.

A bucket the CLI names as ``null`` is the API saying zero; a bucket it does not name at all, or
names with anything but a whole number that is not negative, is unmeasured and stays ``None``
(R04).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from coder_eval.spi import (
    AgentErrorCategory,
    Block,
    ErrorCategory,
    Fact,
    FactBlock,
    HarnessError,
    ProviderRetry,
    TextDelta,
    ToolStarted,
    Usage,
    kind_for_http_status,
    token_count,
    usd_amount,
)


PERMISSION_PHRASES = ("permission", "not allowed", "requires approval", "denied", "blocked", "no such tool available")
"""What a tool error says when the run refused it rather than the tool failing."""

TOOL_RAN = re.compile(r"Exit code \d+(?:\n|\Z)|E[A-Z]+: ")
"""How a failure of a tool that ran starts (CLI 2.1.346 and 2.1.356): the Bash tool's exit status (the
CLI's own pattern), or Node's file error such as ``EACCES: permission denied, open '…'``. Such a text is
never a refusal."""

COMPLETED_SUBTYPES = frozenset({"error_max_turns", "error_max_budget_usd"})
"""Result subtypes that report a cap the SDK enforced, not a failure: the turn completed."""

NOT_FOUND = 404
"""The status of a model id the API does not know: a config error here, on top of the shared table.
On the direct API, a bad model id is a `result` with ``subtype: "success"``, ``is_error: true`` and
``api_error_status: 404``."""


def kind_for_status(status: int) -> AgentErrorCategory | None:
    """``result.api_error_status`` to the kind it names: the shared table, plus 404. The retry is the kernel's."""
    return ErrorCategory.AGENT_CONFIG_ERROR if status == NOT_FOUND else kind_for_http_status(status)


ERROR_KIND_FOR_API_ERROR: dict[str, AgentErrorCategory] = {
    "authentication_failed": ErrorCategory.AGENT_AUTH_ERROR,
    "billing_error": ErrorCategory.AGENT_BILLING_ERROR,
    "rate_limit": ErrorCategory.AGENT_RATE_LIMIT,
    "model_not_found": ErrorCategory.AGENT_CONFIG_ERROR,
}
"""An API-error assistant line's ``error`` code to the kind it names. It wins over the status:
the API sends a billing refusal, and Bedrock an unknown model id, as a 400."""

SYNTHETIC_MODEL = "<synthetic>"
"""The model of a message the CLI writes itself, such as an API error: no model generated it."""

JSON_SEARCH_LIMIT = 200
"""How far into a tool result a structured payload may start: a few warning lines, no more."""

_JSON_OPENS = re.compile(r"(?:^|\n)[^\S\n]*[{\[]")


def thread_of(data: dict[str, Any]) -> str | None:
    """Which thread the line belongs to: the Agent call that spawned it, or the main thread."""
    return text_value(data.get("parent_tool_use_id"))


def content_blocks(content: object, thread: str | None) -> tuple[tuple[FactBlock, ...], int, list[Fact]]:
    """The message's blocks in emission order, its content-length proxy, and its own facts.

    The proxy is what the output delta is split by, so it weighs what the model actually wrote:
    a tool call by its name and arguments, a thinking or text block by its own length.
    """
    if not isinstance(content, list):
        return (), 0, []
    blocks: list[FactBlock] = []
    facts: list[Fact] = []
    proxy = 0
    for item in content:
        if not isinstance(item, dict):
            continue
        match item.get("type"):
            case "tool_use":
                proxy += _tool_use(item, len(blocks), thread, blocks, facts)
            case "thinking":
                proxy += _thinking_block(item, len(blocks), blocks)
            case "text":
                proxy += _text_block(item, len(blocks), thread, blocks, facts)
            case _:
                continue
    return tuple(blocks), proxy, facts


def snapshot(usage: object) -> Usage:
    """The four buckets an Anthropic usage object carries, plus the thinking it reports.

    ``reasoning`` is read for the sub-agent hand-back, whose own ``usage`` is the only account of
    the thinking a nested thread did. An `assistant` line's reasoning comes from its
    ``message_delta`` instead, which is the count the message really billed.
    """
    if not isinstance(usage, dict):
        return Usage()
    return Usage(
        uncached_input=measured(usage, "input_tokens"),
        output=measured(usage, "output_tokens"),
        cache_creation=measured(usage, "cache_creation_input_tokens"),
        cache_read=measured(usage, "cache_read_input_tokens"),
        reasoning=thinking_tokens(usage),
    )


def measured(usage: dict[str, Any], key: str) -> int | None:
    """A key the object names as ``null`` is zero; one it omits, or writes as anything but a
    whole number that is not negative, is unmeasured (R04)."""
    return token_count(usage[key], absent=0) if key in usage else None


def thinking_tokens(usage: dict[str, Any]) -> int | None:
    details = usage.get("output_tokens_details")
    return token_count(details.get("thinking_tokens"), absent=None) if isinstance(details, dict) else None


def model_usage_split(model_usage: dict[str, Any]) -> dict[str, Usage]:
    """``modelUsage`` by model, in the camelCase the CLI writes. An entry that is not an object is skipped.

    Each bucket follows `measured`'s rule (R04): one an entry omits is ``None``, one it writes as
    zero is zero. This is the turn's AUTHORITATIVE split, so a zero fabricated for a bucket nobody
    reported — and a real zero hidden as unmeasured — both price a run wrong. It leaves out a
    message the CLI aborted.
    """
    return {
        model: Usage(
            uncached_input=measured(entry, "inputTokens"),
            output=measured(entry, "outputTokens"),
            cache_creation=measured(entry, "cacheCreationInputTokens"),
            cache_read=measured(entry, "cacheReadInputTokens"),
            reasoning=measured(entry, "thinkingTokens"),
        )
        for model, entry in model_usage.items()
        if isinstance(entry, dict)
    }


def reported_cost_by_model(data: dict[str, Any]) -> dict[str, float] | None:
    """Each model's own ``costUSD``, or ``None`` when no entry prices itself."""
    model_usage = data.get("modelUsage")
    if not isinstance(model_usage, dict):
        return None
    priced = {
        model: usd
        for model, entry in model_usage.items()
        if isinstance(entry, dict) and (usd := usd_amount(entry.get("costUSD"))) is not None
    }
    return priced or None


PRICED_TOKEN_KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
"""The ``modelUsage`` counts a ``costUSD`` prices: an entry with one above 0 burned tokens."""


def reported_cost(data: dict[str, Any]) -> float | None:
    """What the turn cost: the per-model breakdown when every entry that burned tokens prices
    itself, else the top line.

    A sum that leaves out one model that burned tokens is a partial total, not the bill.
    """
    per_model = reported_cost_by_model(data)
    model_usage = data.get("modelUsage")
    if per_model is not None and isinstance(model_usage, dict) and _burned(model_usage) <= per_model.keys():
        return sum(per_model.values())
    return usd_amount(data.get("total_cost_usd"))


CUMULATIVE_KEYS = (
    "inputTokens",
    "outputTokens",
    "cacheReadInputTokens",
    "cacheCreationInputTokens",
    "thinkingTokens",
    "webSearchRequests",
    "costUSD",
)
"""The ``modelUsage`` counters a resumed session keeps adding to; any other key is copied as it is."""

COUNTER_TOLERANCE = 1e-9
"""How far below its baseline a float counter may read and still count as unchanged, not reset."""


@dataclass(frozen=True, slots=True)
class SessionTotals:
    """The running totals a `result` line reported for its session."""

    session: str
    model_usage: dict[str, Any]
    cost: float | None


def session_totals(data: dict[str, Any]) -> SessionTotals | None:
    """The session's running totals, or ``None`` without a session id or a non-empty ``modelUsage``."""
    session = text_value(data.get("session_id"))
    model_usage = data.get("modelUsage")
    if session is None or not isinstance(model_usage, dict) or not model_usage:
        return None
    return SessionTotals(session, model_usage, usd_amount(data.get("total_cost_usd")))


def model_usage_since(cumulative: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any] | None:
    """``cumulative`` minus ``baseline`` in each `CUMULATIVE_KEYS` counter, model by model.

    ``None`` when the snapshot does not continue ``baseline``: a model of ``baseline`` is missing, or a
    counter moved backwards. A model new this turn, and a counter ``baseline`` lacks, are whole.
    """
    if any(model not in cumulative for model in baseline):
        return None
    sliced: dict[str, Any] = {}
    for model, entry in cumulative.items():
        prev = baseline.get(model)
        if not isinstance(entry, dict) or not isinstance(prev, dict):
            sliced[model] = entry
            continue
        turn: dict[str, Any] = dict(entry)
        for key in CUMULATIVE_KEYS:
            now, before = entry.get(key), prev.get(key)
            if not isinstance(now, int | float) or not isinstance(before, int | float):
                continue
            if now < before - COUNTER_TOLERANCE:
                return None
            turn[key] = max(now - before, 0)
        sliced[model] = turn
    return sliced


def since(data: dict[str, Any], earlier: SessionTotals) -> dict[str, Any] | None:
    """``data`` with ``modelUsage`` and ``total_cost_usd`` reduced to what came after ``earlier``.

    The cost key is dropped when either side of it is unmeasured, and when ``data`` has no
    non-empty ``modelUsage``: its top line is then the session's, split by no model, and the next
    line's slice books that spend. ``None`` when ``data`` does not continue ``earlier``
    (`model_usage_since`).
    """
    model_usage = data.get("modelUsage")
    if not isinstance(model_usage, dict) or not model_usage:
        return {key: value for key, value in data.items() if key != "total_cost_usd"}
    sliced = model_usage_since(model_usage, earlier.model_usage)
    if sliced is None:
        return None
    own = {key: value for key, value in data.items() if key != "total_cost_usd"} | {"modelUsage": sliced}
    cost = usd_amount(data.get("total_cost_usd"))
    if cost is not None and earlier.cost is not None:
        own["total_cost_usd"] = max(cost - earlier.cost, 0.0)
    return own


AUTH_RETRY_LIMIT = 3
"""The CLI retries a refused credential, and numbers the retries of each request: an OAuth token
gets 2, an API key 10 over about three minutes. A request on its 3rd retry carries an API
key that the API will keep refusing."""

REFUSED_CREDENTIAL = (
    f"Failed to authenticate: the API refused the credential (HTTP 401) on {AUTH_RETRY_LIMIT} tries; "
    "coder-eval ended the attempt instead of waiting for the CLI's remaining retries"
)
"""The message of that error. A constant, so the end of a run groups its rows."""


def auth_retry_number(data: dict[str, Any]) -> int | None:
    """The CLI's own retry number on this ``system`` line when it retries a request the API refused
    to authenticate; ``None`` for any other line."""
    if data.get("subtype") != "api_retry" or data.get("error") != "authentication_failed":
        return None
    return int_value(data.get("attempt"))


def provider_retry(data: dict[str, Any]) -> ProviderRetry | None:
    """The retry this ``system/api_retry`` line announces, or ``None`` for any other line.

    The kind comes from the error code, then from the HTTP status, as a final API error's does.
    The line carries no text, so the message is the CLI's own retry number.
    """
    if data.get("subtype") != "api_retry":
        return None
    status = int_value(data.get("error_status"))
    number = int_value(data.get("attempt"))
    by_status = kind_for_status(status) if status is not None else None
    return ProviderRetry(
        kind=api_error_kind(data) or by_status or ErrorCategory.AGENT_CRASH,
        code=text_value(data.get("error")),
        message=f"retry {number if number is not None else '?'}",
        http_status=status,
    )


def is_api_error(data: dict[str, Any]) -> bool:
    """Whether this assistant line is the CLI's report of a refused API call."""
    return data.get("is_api_error_message") is True


def api_error_kind(data: dict[str, Any]) -> AgentErrorCategory | None:
    """The kind an API-error line's ``error`` code names, or ``None`` for a code the table does not name."""
    return ERROR_KIND_FOR_API_ERROR.get(text_value(data.get("error")) or "")


def api_request_id(data: dict[str, Any]) -> str | None:
    """The provider's id of the request an API-error line reports, when the CLI names one."""
    return text_value(data.get("request_id"))


def harness_error(
    data: dict[str, Any], *, api_error: AgentErrorCategory | None, request_id: str | None = None
) -> HarnessError | None:
    """The vendor failure this result reports, read from its structure and never from its text.

    ``api_error`` is the kind the attempt's last API-error line named; it wins over the status, and
    ``None``, for a code that names no kind, leaves the status to decide.
    ``request_id`` is that line's request id; every error this returns carries it.
    """
    if not data.get("is_error"):
        return None
    subtype = text_value(data.get("subtype"))
    if subtype in COMPLETED_SUBTYPES:
        return None
    message = text_value(data.get("result")) or f"the harness reported an error result ({subtype or 'unknown'})"
    if api_error is not None:
        kind = api_error
    elif (status := int_value(data.get("api_error_status"))) is not None:
        kind = kind_for_status(status) or ErrorCategory.AGENT_CRASH
    elif subtype == "error_during_execution":
        kind = ErrorCategory.AGENT_INVALID_OUTPUT
    else:
        kind = ErrorCategory.AGENT_CRASH
    return HarnessError(kind=kind, message=message, request_id=request_id)


def terminal_call(data: dict[str, Any]) -> tuple[str | None, str]:
    """The Agent call a sub-agent handed back through, and the text it returned."""
    message = data.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return None, ""
    for item in content:
        if isinstance(item, dict) and item.get("type") == "tool_result":
            return text_value(item.get("tool_use_id")), result_text(item.get("content"))
    return None, ""


def parse_json_value(content: object) -> dict[str, Any] | list[Any] | None:
    """The JSON object or array a tool printed, or ``None`` when it printed something else.

    A brace must open a line, so an incidental one inside prose does not read as a payload, and
    an empty object or array is indistinguishable from an accidental match. A value that nests
    past the parser's depth is not a payload either.
    """
    text = content if isinstance(content, str) else result_text(content)
    if not text:
        return None
    match = _JSON_OPENS.search(text[:JSON_SEARCH_LIMIT])
    if match is None:
        return None
    try:
        parsed, _ = json.JSONDecoder().raw_decode(text, match.end() - 1)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict | list) and parsed else None


def distribute_output(total: int, weights: list[int]) -> list[int]:
    """Split one message's output tokens over its emissions by a content-length proxy.

    Largest-remainder, so the shares sum EXACTLY to ``total`` and the turn still reconciles. An
    all-zero set of weights splits evenly, because the message did bill those tokens somewhere.
    """
    count = len(weights)
    if count == 0:
        return []
    if total <= 0:
        return [0] * count
    weighed = sum(weights)
    if weighed <= 0:
        base, shares = divmod(total, count)
        return [base + (1 if index < shares else 0) for index in range(count)]
    raw = [total * weight / weighed for weight in weights]
    floors = [int(value) for value in raw]
    order = sorted(range(count), key=lambda index: (raw[index] - floors[index], weights[index]), reverse=True)
    for index in order[: total - sum(floors)]:
        floors[index] += 1
    return floors


def result_text(content: object) -> str:
    """The text of a tool result, which the CLI writes as a string or a list of blocks.

    A list that carries no ``text`` at all is still what the tool answered — a reference block,
    an image — so it is rendered rather than dropped: a failed tool's error text is the only
    account of why it failed.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text = "".join(item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str))
        return text if text or not content else str(content)
    return ""


def text_value(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def int_value(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _tool_use(
    item: dict[str, Any], sequence: int, thread: str | None, blocks: list[FactBlock], facts: list[Fact]
) -> int:
    name = text_value(item.get("name")) or ""
    call_id = text_value(item.get("id")) or ""
    raw = item.get("input")
    args = raw if isinstance(raw, dict) else {"raw": raw}
    blocks.append(FactBlock(Block(kind="tool_use", sequence=sequence, tool_use_id=call_id)))
    facts.append(ToolStarted(call_id, canonical=name, native=name, args=args, thread=thread, generation_completed=True))
    return len(name) + len(json.dumps(args, default=str))


def _thinking_block(item: dict[str, Any], sequence: int, blocks: list[FactBlock]) -> int:
    thinking = item.get("thinking")
    text = str(thinking) if thinking else None
    blocks.append(
        FactBlock(Block(kind="thinking", sequence=sequence, signature=text_value(item.get("signature")), content=text))
    )
    return len(text) if text else 0


def _text_block(
    item: dict[str, Any], sequence: int, thread: str | None, blocks: list[FactBlock], facts: list[Fact]
) -> int:
    text = str(item.get("text") or "")
    blocks.append(FactBlock(Block(kind="text", sequence=sequence), text))
    facts.append(TextDelta(text, thread=thread))
    return len(text)


def _burned(model_usage: dict[str, Any]) -> set[str]:
    """The models of ``modelUsage`` whose entry reports a `PRICED_TOKEN_KEYS` count above 0."""
    return {
        model
        for model, entry in model_usage.items()
        if isinstance(entry, dict) and any((measured(entry, key) or 0) > 0 for key in PRICED_TOKEN_KEYS)
    }
