"""The one correlation header an agent sends so the LiteLLM proxy can tag each call's real cost.

`CostTag.header` builds the header, refused when it could not travel as one line; `parse_cost_tag`
reads it back, the reference parse that `tools/litellm_proxy/cost_logger.py` is pinned against. The pipeline
builds the tag, the runner stamps its turn and attempt, and a harness renders it
(`CostTag.header`); the join that credits a turn with its tagged calls is
:mod:`coder_eval.pipeline.cost_join`.
"""

from __future__ import annotations

from dataclasses import dataclass

from coder_eval.schema.records.common import ReplicateKey


COST_HEADER = "x-ce-cost"
"""The one header the agent sends and the proxy reads: one line, so an env file can carry it."""


TAG_DELIMITERS = frozenset(";=/")
"""The grammar's own characters: a field separator, its assignment, and the key's slashes."""


@dataclass(frozen=True, slots=True)
class CostTag:
    """What one `COST_HEADER` value names: which execution, and which attempt of which turn."""

    run_id: str
    key: ReplicateKey
    nonce: str
    turn: int
    attempt: int

    def header(self) -> tuple[str, str]:
        """The ``(header, value)`` pair this attempt sends, refused when it could not travel as one line.

        Raises:
            ValueError: the value would hold CR, LF or a non-ASCII character, or an identifier holds
                one of `TAG_DELIMITERS` (a task id may hold ``/``, a dataset row's grouping, because
                the key's first and last parts are the variant and the replicate). Claude Code
                forwards the header block verbatim, so a newline would inject a second header into
                every request; a delimiter inside an identifier
                would build a tag neither parser reads, and the execution's real bill would fall
                silently back to the estimate. The run id and the key are authored text and are
                checked, never trusted.
        """
        key = self.key
        identifiers = (self.run_id, key.variant_id, key.task_id.replace("/", ""), self.nonce)
        if any(TAG_DELIMITERS & set(identifier) for identifier in identifiers):
            raise ValueError(
                f"a cost tag identifier cannot hold {''.join(sorted(TAG_DELIMITERS))!r} (got {identifiers!r})"
            )
        value = (
            f"run={self.run_id};key={key.variant_id}/{key.task_id}/{key.replicate};nonce={self.nonce};"
            f"turn={self.turn};attempt={self.attempt}"
        )
        if "\r" in value or "\n" in value or not value.isascii():
            raise ValueError(f"the cost tag must be single-line ASCII (got {value!r})")
        return COST_HEADER, value


def parse_cost_tag(value: str | None) -> CostTag | None:
    """The tag a header value spells, or ``None`` for anything that is not one."""
    if not value:
        return None
    fields = dict(part.split("=", 1) for part in value.split(";") if "=" in part)
    key = fields.get("key", "").split("/")
    try:
        if len(key) < 3 or not all(name in fields for name in ("run", "nonce", "turn", "attempt")):
            return None
        return CostTag(
            run_id=fields["run"],
            key=ReplicateKey(variant_id=key[0], task_id="/".join(key[1:-1]), replicate=int(key[-1])),
            nonce=fields["nonce"],
            turn=int(fields["turn"]),
            attempt=int(fields["attempt"]),
        )
    except ValueError:
        return None
