"""LiteLLM proxy success callback: one JSONL record per call, with the real cost and the cache buckets.

On the gateway backend an agent speaks Anthropic Messages (Claude Code) or Chat Completions (Grok
Build) to this proxy. On Messages, the OpenAI-to-Anthropic translation drops OpenRouter's real
per-call ``usage.cost`` and its cache tokens, so the host sees only an aggregate priced at list
rates; on Chat Completions there is no translation, but grok reports no cost. This callback runs
inside the proxy, where each response still carries the real numbers, and appends one record to
``$LITELLM_COST_LOG``. The harness joins the records back by the one ``x-ce-cost`` header the
agent sent, whose value is ``run=<run_id>;key=<variant>/<task>/<replicate>;nonce=<hex>;turn=<n>;attempt=<m>``.

Read ``response_obj.usage.cost`` (the routed provider's real price), never
``standard_logging_object.response_cost`` (LiteLLM's own map, ``0.0`` for a model it does not
price). Each ``openrouter/*`` model needs ``usage: {include: true}`` in ``litellm-config.yaml``.

Registered in ``litellm-config.yaml``::

    litellm_settings:
      callbacks: cost_logger.proxy_handler_instance

Self-contained on purpose: the proxy runs in its own ``uvx`` environment, so this module imports
nothing of the harness package. It logs a failed write through the standard library ``logging``
only.
"""

from __future__ import annotations

import json
import logging
import math
import os
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from litellm.integrations.custom_logger import CustomLogger
else:
    try:
        from litellm.integrations.custom_logger import CustomLogger
    except Exception:  # noqa: BLE001 — pragma: no cover; litellm is absent or broken here, never in the proxy or the dev extra

        class CustomLogger:
            """The base class LiteLLM provides; a stand-in so this module imports without it."""


logger = logging.getLogger(__name__)

COST_HEADER = "x-ce-cost"
"""The one correlation header the agent sends: Claude Code through ``ANTHROPIC_CUSTOM_HEADERS``,
Grok Build through the model's ``extra_headers``."""

_TAG_FIELDS = ("run", "nonce", "turn", "attempt")


def _num(value: Any) -> float | int | None:
    """A real, finite number, or ``None``: a bool, a string, a NaN and an Inf are all refused.

    A non-finite cost would serialize as a bare ``NaN`` token, which is not JSON, and would make
    a ``cost > limit`` gate silently never fire, so it is filtered at this boundary.
    """
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _to_dict(obj: Any) -> dict[str, Any]:
    """A dict, a pydantic model or a LiteLLM object as a plain dict; anything else is ``{}``.

    A dumper that raises on a quirky object falls through to the next one, then to ``{}``: a
    logging callback must never break the proxy's response path.
    """
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    for fn in (getattr(obj, "model_dump", None), getattr(obj, "dict", None)):
        if callable(fn):
            try:
                result = fn()
                if isinstance(result, dict):
                    return result
            except Exception:  # noqa: BLE001, S110 — a raising dumper falls through, never propagates
                pass
    return {}


def parse_tag(value: str | None) -> dict[str, Any] | None:
    """The fields of one ``x-ce-cost`` value, or ``None`` for anything that is not a tag.

    The same grammar the harness's ``parse_cost_tag`` reads: ``run``, a ``key`` of at least three parts,
    ``nonce``, and integer ``turn`` and ``attempt``.
    """
    if not value:
        return None
    fields = dict(part.split("=", 1) for part in value.split(";") if "=" in part)
    if len(fields.get("key", "").split("/")) < 3 or any(name not in fields for name in _TAG_FIELDS):
        return None
    try:
        turn, attempt = int(fields["turn"]), int(fields["attempt"])
    except ValueError:
        return None
    return {"run_id": fields["run"], "key": fields["key"], "nonce": fields["nonce"], "turn": turn, "attempt": attempt}


def build_cost_record(
    usage: dict[str, Any] | None,
    tag: str | None,
    *,
    model: str | None,
    call_id: str | None,
) -> dict[str, Any] | None:
    """One JSONL record from an OpenAI- or Anthropic-shaped ``usage`` and the forwarded tag.

    ``None`` when there is no usable signal — no tag and no cost — so the harness falls back to
    static pricing instead of reading a bogus ``$0`` row. A tag alone is recorded (the cost may
    be absent on this call); a cost alone is recorded (the row is still a spend, if unjoinable).
    """
    usage = usage or {}
    cost = _num(usage.get("cost"))
    parsed = parse_tag(tag)
    if parsed is None and cost is None:
        return None
    input_total, cache_read, cache_write, output = _extract_token_buckets(usage)
    fields = parsed or {"run_id": None, "key": None, "nonce": None, "turn": None, "attempt": None}
    return {
        **fields,
        "call_id": call_id,
        "model": model,
        "cost": cost,
        "input": input_total,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": output,
    }


def _extract_token_buckets(
    usage: dict[str, Any],
) -> tuple[int | float | None, int | float | None, int | float | None, int | float | None]:
    """``(input_total, cache_read, cache_write, output)`` from a usage dict of either shape.

    On the Anthropic-inbound path a call's usage comes back OpenAI-shaped (``prompt_tokens``,
    ``completion_tokens``, ``prompt_tokens_details.cached_tokens``) or Anthropic-shaped
    (``input_tokens``, ``output_tokens``, ``cache_read_input_tokens``,
    ``cache_creation_input_tokens``). ``input_total`` is the full prompt including the cached
    slices, so ``uncached = input - cache_read - cache_write`` holds for both: OpenAI's
    ``prompt_tokens`` already is the total; Anthropic's ``input_tokens`` is the uncached slice
    alone, so the cache buckets are added back.
    """
    details = usage.get("prompt_tokens_details") or {}
    cache_read = _num(details.get("cached_tokens"))
    if cache_read is None:
        cache_read = _num(usage.get("cache_read_input_tokens"))
    cache_write = _num(details.get("cache_write_tokens"))
    if cache_write is None:
        cache_write = _num(usage.get("cache_creation_input_tokens"))
    output = _num(usage.get("completion_tokens"))
    if output is None:
        output = _num(usage.get("output_tokens"))
    input_total = _num(usage.get("prompt_tokens"))
    if input_total is None:
        uncached = _num(usage.get("input_tokens"))
        if uncached is not None:
            input_total = uncached + (cache_read or 0) + (cache_write or 0)
    return input_total, cache_read, cache_write, output


def extract_cost_tag(kwargs: dict[str, Any]) -> str | None:
    """The ``x-ce-cost`` header value out of the LiteLLM call kwargs, whichever place it surfaces in.

    Headers land in different places across LiteLLM versions and paths; the four known locations
    are merged, later ones winning, and the header name is matched without case.
    """
    headers: dict[str, Any] = {}
    lp = kwargs.get("litellm_params") or {}
    for source in (
        (lp.get("metadata") or {}).get("headers"),
        (lp.get("proxy_server_request") or {}).get("headers"),
        (kwargs.get("proxy_server_request") or {}).get("headers"),
        (kwargs.get("metadata") or {}).get("headers"),
    ):
        if isinstance(source, dict):
            headers.update(source)
    for name, value in headers.items():
        if str(name).lower() == COST_HEADER:
            return str(value)
    return None


def append_record(record: dict[str, Any] | None) -> None:
    """Append one record as a JSONL line to ``$LITELLM_COST_LOG``; a no-op when it is unset.

    One ``write()`` of a small line in append mode is atomic on POSIX, so parallel tasks funneled
    through one proxy interleave lines safely.
    """
    path = os.environ.get("LITELLM_COST_LOG")
    if not path or record is None:
        return
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as fh:  # noqa: PTH123 — the proxy's own env has no pathlib convention to keep
        fh.write(line)


class CostLogger(CustomLogger):
    """LiteLLM success callback: one per-call JSONL cost record, and never an exception."""

    def _emit(self, kwargs: dict[str, Any], response_obj: Any) -> None:
        try:
            response = _to_dict(response_obj)
            slo = kwargs.get("standard_logging_object") or {}
            lp = kwargs.get("litellm_params") or {}
            model = (
                response.get("model")
                or kwargs.get("model")
                or lp.get("model")
                or (slo.get("model") if isinstance(slo, dict) else None)
            )
            record = build_cost_record(
                _to_dict(response.get("usage")),
                extract_cost_tag(kwargs),
                model=model,
                call_id=response.get("id"),
            )
            append_record(record)
        except Exception:
            logger.exception("the cost record could not be built or written; the call is not joined")

    async def async_log_success_event(
        self,
        kwargs: dict[str, Any],
        response_obj: Any,
        start_time: Any,  # noqa: ARG002 — LiteLLM's hook signature
        end_time: Any,  # noqa: ARG002 — LiteLLM's hook signature
    ) -> None:
        self._emit(kwargs, response_obj)

    def log_success_event(
        self,
        kwargs: dict[str, Any],
        response_obj: Any,
        start_time: Any,  # noqa: ARG002 — LiteLLM's hook signature
        end_time: Any,  # noqa: ARG002 — LiteLLM's hook signature
    ) -> None:
        self._emit(kwargs, response_obj)


proxy_handler_instance = CostLogger()
"""The instance ``litellm-config.yaml`` names: ``callbacks: cost_logger.proxy_handler_instance``."""
