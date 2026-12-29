"""The fakes more than one suite needs: a judge transport, a `docker` client and a live verdict."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from coder_eval.env.docker_args import GRADER_SH
from coder_eval.env.docker_files import EXIT_TRAILER
from coder_eval.kernel.llm.transport import ToolCallReply, ToolSpec
from coder_eval.kernel.ports import ChatMessage, CompletionResult, Verdict
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.execution import CommandResult


class FakeJudgeTransport:
    """A `JudgeTransport` that answers ``reply`` (a canned pass when ``None``) and records each ask.

    A sequence is answered in order, and its last item repeats; an exception item is raised.
    """

    def __init__(self, reply: ToolCallReply | Exception | Sequence[ToolCallReply | Exception] | None = None) -> None:
        self.replies: list[ToolCallReply | Exception | None] = list(reply) if isinstance(reply, Sequence) else [reply]
        self.calls: list[dict[str, Any]] = []

    async def verdict(
        self, *, model: str, system: str, user: str, temperature: float | None, max_tokens: int, tool: ToolSpec
    ) -> ToolCallReply:
        answer = self.replies[min(len(self.calls), len(self.replies) - 1)]
        self.calls.append(
            {
                "model": model,
                "system": system,
                "user": user,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "tool": tool,
            }
        )
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            return ToolCallReply(
                arguments={"score": 1.0, "rationale": "canned", "findings": ["gate"]},
                error=None,
                usage=None,
                model=model,
            )
        return answer

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[ChatMessage],
        max_tokens: int,
        thinking_tokens: int | None = None,
        effort: str | None = None,
    ) -> CompletionResult:
        return CompletionResult(text="canned")


OK = CommandResult(command="docker", exit_code=0)


class FakeDocker:
    """The `docker` client, recorded: each call's argv, environment and timeout.

    ``answers`` is a script: a mapping answers the first key the argv contains, and a sequence
    answers in order; past it, every call succeeds. A read script that carries the exit trailer
    ran: its answer's exit code becomes the trailer, as the grader shell prints it.
    """

    def __init__(self, answers: Mapping[str, CommandResult] | Sequence[CommandResult] | None = None) -> None:
        self.answers = dict(answers) if isinstance(answers, Mapping) else {}
        self.queue = [] if isinstance(answers, Mapping) else list(answers or [])
        self.calls: list[tuple[str, ...]] = []
        self.envs: list[object] = []
        self.timeouts: list[float] = []

    async def __call__(
        self, *args: str, env: object = None, timeout_seconds: float = 30, stdin: int = 0
    ) -> CommandResult:
        _ = stdin
        self.calls.append(args)
        self.envs.append(env)
        self.timeouts.append(timeout_seconds)
        if self.queue:
            return self.queue.pop(0)
        answer = next(
            (answer for key, answer in self.answers.items() if key in args or any(key in arg for arg in args)), OK
        )
        if args and EXIT_TRAILER in args[-1] and answer.exit_code is not None:
            return answer.model_copy(
                update={"exit_code": 0, "stdout": f"{answer.stdout}\n{EXIT_TRAILER}{answer.exit_code}"}
            )
        return answer

    def scripts(self) -> list[str]:
        """The shell scripts the driver asked the grader layer to run."""
        return [call[-1] for call in self.calls if GRADER_SH in call]


class StubVerdict:
    """A ``LiveVerdict`` that answers from a list, one answer per time it is asked.

    The last answer stands once the list runs out, which makes the stub monotonic the way the
    protocol requires. ``asked`` is what proves a latched verdict is never polled again.
    """

    def __init__(self, criterion: LiveSuccessCriterion, answers: Sequence[Verdict], *, raises: bool = False) -> None:
        self._criterion = criterion
        self._answers = list(answers)
        self._raises = raises
        self.asked = 0

    @property
    def criterion(self) -> LiveSuccessCriterion:
        return self._criterion

    def decide(self, trajectory: Trajectory) -> Verdict:
        if self._raises:
            self.asked += 1
            raise RuntimeError("this verdict is broken")
        answer = self._answers[min(self.asked, len(self._answers) - 1)] if self._answers else "undecided"
        self.asked += 1
        return answer
