"""The kernel's ports: protocols whose implementations a layer above supplies.

`Workspace` is what a checker may do to the files the agent left
(arch#workspace-builder-workspace-protocol). The environment layer implements it, and a checker
reads the workspace through it, never through a driver. Every method is `async`: the docker
implementation of each reader is one `docker exec`.

`LiveVerdict` is a criterion that can answer mid-run (arch#turnmonitor). The pipeline builds one and
injects it into the monitor, so the kernel depends on no criterion implementation.

`Completion` is the one text completion a simulated user and an LLM judge make: no tools, no
streaming, no session. Its implementations are the transports in ``kernel/llm/``, so no vendor
SDK or HTTP library enters ``coder_eval`` (arch#package-layout).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal, Protocol, runtime_checkable

from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.execution import CommandResult


@runtime_checkable
class Workspace(Protocol):
    """Read-only access to the agent's files, plus one way to run something against them."""

    @property
    def root(self) -> PurePosixPath:
        """Where the agent's files live, as the environment sees them."""
        ...

    async def read_text(self, path: str) -> str:
        """One file's contents.

        Raises:
            FileNotFoundError: no such file.
            ValueError: ``path`` is a pattern and more than one file matched.
        """
        ...

    async def exists(self, path: str) -> bool:
        """Whether the path is there at all."""
        ...

    async def label(self, path: str) -> str:
        """The workspace-relative path a glob resolved to when exactly one file matched.

        Otherwise ``path`` as it was written, so a record names what the task asked for.
        """
        ...

    async def run(
        self, cmd: str, *, timeout_seconds: float, env: Mapping[str, str], path_prepend: Sequence[str] = ()
    ) -> CommandResult:
        """Run one command against the workspace and collect what it produced.

        ``env`` is explicit over the environment's own base; never the caller's ``os.environ``
        (R06). ``path_prepend`` puts directories ahead of the environment's PATH, because an
        overlay carrying PATH would replace a value only the environment knows. A timeout comes
        back as ``exit_code=None`` with ``error`` set, never as an exception — a criterion that
        times out has a result, like any other. A command that could not start is an environment
        fault, not a result.

        Raises:
            EnvError: the command could not start.
        """
        ...


Verdict = Literal["pass", "fail", "undecided"]
"""What a live criterion can say so far. ``undecided`` is not a failure: it is "not yet"."""


@runtime_checkable
class LiveVerdict(Protocol):
    """One armed criterion, asked repeatedly as a run goes on.

    Deterministic and monotonic: the same trajectory gives the same answer, and once a criterion
    says ``pass`` or ``fail`` it never goes back to ``undecided``. ``coder_eval.testing.contract``'s
    ``assert_contract_cases`` is how an implementation proves both.
    """

    @property
    def criterion(self) -> LiveSuccessCriterion:
        """The criterion this verdict decides, with its weight and its stop-early policy."""
        ...

    def decide(self, trajectory: Trajectory) -> Verdict:
        """The verdict over the run so far. Never reads the workspace: the agent is still running."""
        ...


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """One turn of the conversation the caller hands the model.

    ``assistant`` is what the model itself said last time and ``user`` is what it is answering.
    A simulator plays the user, so its own utterances are the ``assistant`` ones.
    """

    role: Literal["user", "assistant"]
    text: str


@dataclass(frozen=True, slots=True)
class CompletionResult:
    """What one completion produced.

    ``usage`` is ``None`` when the provider reported none; a bucket it did not report is ``None`` (R04).
    ``cut`` is the provider's stop reason when that reason can end a reply before its last word, else ``None``.
    """

    text: str
    usage: Usage | None = None
    model: str | None = None
    cut: str | None = None


class Completion(Protocol):
    """One text completion. The whole protocol."""

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[ChatMessage],
        max_tokens: int,
        thinking_tokens: int | None = None,
        effort: str | None = None,
    ) -> CompletionResult:
        """Answer ``messages`` under ``system``, spending at most ``max_tokens`` without thinking.

        ``thinking_tokens`` asks for extended thinking, where the transport supports it: then one call
        spends at most ``max_tokens + thinking_tokens`` over the thinking and the text together. The
        thinking spends at most ``thinking_tokens`` only on a model that takes a fixed budget; on another
        it can spend the whole sum and leave the text empty. ``effort`` is sent as given, where the
        transport supports it: the caller checks that ``model`` takes it.

        Raises:
            Exception: whatever the transport raises. A caller that must not fail for a failed
                call catches it and says so in its own record.
        """
        ...
