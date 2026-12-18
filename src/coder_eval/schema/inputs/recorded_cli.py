"""``record_cli``: the executables a task shadows with a generated recording shim.

Split from :mod:`coder_eval.schema.inputs.sandbox` for the module cap. The environment's
recorder writes the shims; this module is the authoring surface.
"""

from __future__ import annotations

from pydantic import Field, field_validator, model_validator

from coder_eval.schema.inputs.argv_match import ResponseRule, select_rule
from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.cli_match import CliMatch


RECORD_CLI_DIR = "cli_mocks"
"""The workspace directory the final grade writes the recorder log into, at `RECORD_CLI_LOG`, for
a criterion command that opens it. The shims stay under the environment's scratch directory, so
a checker's glob never sees them, and `cli_called` reads the recorder's lines off the run's
stream rather than any path at all."""
RECORD_CLI_LOG_NAME = "calls.jsonl"
RECORD_CLI_LOG = f"{RECORD_CLI_DIR}/{RECORD_CLI_LOG_NAME}"

RECORD_CLI_RESERVED_TOOLS = frozenset(
    {"python", "python3", "py", "env", "sh", "bash", "zsh", "cmd", "node", "uv", "git"}
)
"""Shadowing one of these breaks the harness rather than the tool under test: ``tool: python3``
made the shim re-resolve its own interpreter to itself."""


class CliResponse(Input):
    """One canned response, served when an invocation matches ``when``.

    The reason a shadowed tool can answer `uip ixp dummy1` and `uip ixp dummy2`
    differently instead of returning one fixed pair of streams for everything an
    agent types. Rules are tried in declaration order and the FIRST match wins,
    so the specific rule goes above the general one; an invocation matching no
    rule falls back to the entry's own ``exit_code`` / ``stdout`` / ``stderr``.

    ``exit_code`` defaults to 0 here, the opposite of :class:`RecordedCli`: a rule
    exists because the author described this exact invocation, so the natural
    reading is "and this is what it answers", whereas an undescribed one should
    look like a tool that failed rather than a silent success.
    """

    when: CliMatch = Field(
        description=(
            'Pattern the invocation must match, e.g. {verb: "ixp dummy1"}. Always a mapping -- same '
            "facets and same matching semantics as the cli_called criterion, so the pattern that "
            "serves a response is the pattern that grades it"
        )
    )
    exit_code: int = Field(
        default=0,
        ge=0,
        le=255,
        description="Exit status the shim returns for a matching invocation. Defaults to 0 (success)",
    )
    stdout: str = Field(default="", description="Text the shim writes to stdout for a matching invocation")
    stderr: str = Field(default="", description="Text the shim writes to stderr for a matching invocation")


class RecordedCli(Input):
    """One executable to shadow with a generated recording shim.

    The shim records the invocation, writes the configured output, and exits --
    nothing is executed, so there is no network, no auth and no side effect. Each
    invocation becomes a JSON Lines record in the live log beside the shim, under
    ``<scratch>/recorder/``; the run turns each record into a ``recorder`` line of the
    stream, which the ``cli_called`` criterion reads. The final grade writes those
    records into the workspace at :data:`RECORD_CLI_LOG`.

    The fields below are what every invocation gets; ``responses`` overrides them
    per invocation, so one shadowed ``uip`` can answer two verbs differently.

    It stubs a tool; it does not proxy one.
    """

    tool: str = Field(
        pattern=r"^[A-Za-z0-9._+-]+$",
        description=(
            "Executable name to shadow on PATH (e.g. 'uip', 'curl', 'git'). Constrained to "
            "executable-name characters: the value is interpolated into generated shim source, so a "
            "quote or newline would emit a broken script"
        ),
    )
    exit_code: int = Field(
        default=1,
        ge=0,
        le=255,
        description=(
            "Exit status the shim returns. Defaults to 1 so an unconfigured tool looks like a failing "
            "one rather than silently succeeding"
        ),
    )
    stdout: str = Field(default="", description="Text the shim writes to stdout")
    stderr: str = Field(
        default="",
        description=(
            "Text the shim writes to stderr. Use it to explain the failure the way the real tool "
            "would, so an agent reads a plausible error rather than silence"
        ),
    )
    responses: list[CliResponse] = Field(
        default_factory=list,
        description=(
            "Per-invocation responses, tried in order until one matches; the fields above are the "
            "fallback for an invocation none of them claim. Use it when the agent's next step "
            "depends on what the tool answered -- `ixp projects list` returning a project the agent "
            "then acts on, say -- instead of one fixed reply to everything. A config layer that sets "
            "record_cli replaces the whole list of entries, this one included"
        ),
    )

    @model_validator(mode="after")
    def _validate_responses_are_reachable(self) -> RecordedCli:
        """Reject a rule an earlier rule already claims.

        First-match-wins means a rule below a more general one can never answer.
        Silence there would be out of step with the rest of this authoring
        surface, which hard-errors on every declaration that cannot take effect:
        a `verb_any_of` entry prefixed by another, a predicate on an ignored
        flag, an empty `positional`, two entries writing the same shim filename.

        Deliberately narrow, because "A matches everything B matches" is not
        decidable in general. Two sound cases only: an exact duplicate, and a
        verb-only A whose verb prefixes B's under the same flag parsing.
        """
        specs = [response.when.match_spec for response in self.responses]
        for later, spec in enumerate(specs):
            for earlier, prior in enumerate(specs[:later]):
                if prior == spec:
                    reason = "is an exact duplicate of"
                elif (
                    prior["positional"] is None
                    and prior["flags"] is None
                    # BOTH sides free of flag predicates: a predicate makes its
                    # flag known and value-bearing in that rule's parse only, so a
                    # later rule declaring one is genuinely reachable.
                    and spec["flags"] is None
                    and prior["value_flags"] == spec["value_flags"]
                    and prior["ignore_flags"] == spec["ignore_flags"]
                    and spec["verb_spellings"]
                    and all(
                        any(tokens[: len(prefix)] == prefix for prefix in prior["verb_spellings"])
                        for tokens in spec["verb_spellings"]
                    )
                ):
                    reason = "is already claimed by the more general"
                else:
                    continue
                msg = (
                    f"record_cli tool {self.tool!r}: responses[{later}] {reason} responses[{earlier}], "
                    "so it can never answer -- the first matching rule wins. Put the specific rule "
                    "above the general one, or drop the duplicate."
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_responses_are_evaluable(self) -> RecordedCli:
        """Prove every rule can actually be MATCHED, not merely parsed.

        The shim catches a matcher fault so a broken rule cannot turn the stub into
        a crashing executable, and books ``rule_error`` on the record. But
        ``cli_called`` can only score that 0.0 -- the log lives in the sandbox the
        agent writes to, so a fault there cannot be attributed to the task author
        and must not escalate (see the comment in ``criteria/cli_called.py``).

        So the attribution has to happen HERE, before a sandbox exists and where
        nothing the agent does can participate: run the real matcher over each rule
        and let an unevaluable spec be a load-time ValidationError. Exercises both
        branches -- an argv rebuilt from the rule's own pattern (so the rule
        matches) and an empty argv (so it does not) -- because a predicate can raise
        on one path and not the other.
        """

        if not self.responses:
            return self
        # INSIDE the guard: building the probes reads the same spec the matcher
        # will, and a spec malformed enough to break it must surface as a clean
        # authoring error rather than a TypeError escaping a validator.
        try:
            specs = [response.when.match_spec for response in self.responses]
            rules: list[ResponseRule] = [
                {"when": spec, "exit": response.exit_code, "stdout": "", "stderr": ""}
                for spec, response in zip(specs, self.responses, strict=True)
            ]
            probes: list[list[str]] = [[]]
            for spec in specs:
                for spelling in spec["verb_spellings"] or [[]]:
                    probes.append([*spelling, *(spec["positional"] or [])])
            for argv in probes:
                select_rule(rules, argv)
        except Exception as exc:
            msg = (
                f"record_cli tool {self.tool!r}: a response rule cannot be evaluated "
                f"({type(exc).__name__}: {exc}). The generated shim would swallow this and serve "
                "the entry fallback for every invocation, so the agent would never see the "
                "responses this task describes. Fix the `when:` pattern."
            )
            raise ValueError(msg) from exc
        return self

    @field_validator("tool")
    @classmethod
    def validate_tool_name(cls, v: str) -> str:
        """Reject names that are not a bare filename, after the field's pattern refused every other character.

        The shim is written as ``<scratch>/recorder/<tool>``; a traversal segment would place it
        outside that directory.
        """
        if v in {".", ".."}:
            raise ValueError(f"record_cli tool {v!r} must be a bare executable name, not a path")
        stem = v.lower().removesuffix(".exe")
        if stem in RECORD_CLI_RESERVED_TOOLS:
            reserved = ", ".join(sorted(RECORD_CLI_RESERVED_TOOLS))
            msg = (
                f"record_cli tool {v!r} is reserved: shadowing it breaks the harness itself (the "
                + "shim's own interpreter, or the shell run_command criteria use). "
                + f"Reserved: {reserved}"
            )
            raise ValueError(msg)
        # Case-folded: on a case-insensitive filesystem `CALLS.JSONL` is the
        # seeded log.
        if v.lower() == RECORD_CLI_LOG_NAME:
            raise ValueError(f"record_cli tool {v!r} would overwrite the invocation log criteria read")
        if v.lower().endswith((".cmd", ".bat")):
            raise ValueError(f"record_cli tool {v!r} collides with the generated Windows twin; declare the bare name")
        return v
