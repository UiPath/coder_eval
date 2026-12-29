"""Scripted stand-ins for the two things a `DialogDriver` is given: a user, and a grader.

Neither calls a model. The simulator hands back canned utterances in order and the grader hands
back canned answers, so every dialog case is about the loop rather than about a completion.
These live here, not in `coder_eval.testing`: a plugin never simulates, and what the kit gained
for dialog mode is only `UserTurn` — the user steps a recorded dialog has to be replayed with.
"""

from __future__ import annotations

from collections.abc import Sequence

from coder_eval.harness.simulator import STOP_ONLY_PLACEHOLDER, DialogHistory, SimulatorResult, strip_stop_token
from coder_eval.kernel.ports import ChatMessage, CompletionResult
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.extension import SimulatorInfo


SCRIPTED_MODEL = "scripted/user"
"""What a scripted simulator reports as the model behind its utterances."""

SCRIPTED_TOKENS = (5, 7)
"""The ``(input, output)`` counts every scripted utterance reports."""

type TokenPair = tuple[int | None, int | None]
"""Two counts of one scripted call; ``None`` is a count that the provider did not report."""

NO_CACHE: TokenPair = (None, None)
"""The ``(cache_creation, cache_read)`` of a call that reported no cache bucket."""


class ScriptedUserSimulator:
    """Canned utterances, in order. Past the end it raises, like a simulator whose call failed."""

    def __init__(
        self,
        utterances: Sequence[str],
        *,
        stop_token: str = "<<<DONE>>>",  # noqa: S107 — a sentinel, not a credential
        tokens: TokenPair = SCRIPTED_TOKENS,
        cache: TokenPair = NO_CACHE,
        raises: bool | Exception = False,
        model: str | None = SCRIPTED_MODEL,
        cut: str | None = None,
    ) -> None:
        self._utterances = list(utterances)
        self._cut = cut
        self._model = model
        self._stop_token = stop_token
        self._tokens = tokens
        self._cache = cache
        self._raises = raises
        self.histories: list[list[tuple[str, str]]] = []

    @property
    def model(self) -> str | None:
        return self._model

    @property
    def calls(self) -> int:
        """How many utterances were asked for, failures included."""
        return len(self.histories)

    async def next_user_message(self, history: DialogHistory) -> SimulatorResult:
        """The next canned utterance, with the stop-token rules applied to it.

        Raises:
            RuntimeError: this simulator was built to fail, or the script ran out.
        """
        self.histories.append(list(history))
        if isinstance(self._raises, Exception):
            raise self._raises
        if self._raises:
            raise RuntimeError("this simulator always fails")
        if len(self.histories) > len(self._utterances):
            raise RuntimeError(f"the script holds {len(self._utterances)} utterance(s) and a {self.calls}th was asked")
        return self._result(self._utterances[len(self.histories) - 1])

    def _result(self, raw: str) -> SimulatorResult:
        stop_requested = self._stop_token in raw
        text = strip_stop_token(raw, self._stop_token) if stop_requested else raw.strip()
        if stop_requested and not text:
            text = STOP_ONLY_PLACEHOLDER
        return SimulatorResult(
            text=text,
            raw_text=raw,
            cut=self._cut,
            info=SimulatorInfo(
                model=self._model,
                input_tokens=self._tokens[0],
                output_tokens=self._tokens[1],
                cache_creation=self._cache[0],
                cache_read=self._cache[1],
                stop_requested=stop_requested,
            ),
        )


class ScriptedGrader:
    """Canned criteria answers, in order. The last one repeats once the script runs out."""

    def __init__(self, answers: Sequence[bool | None] = (None,), *, raises: bool = False) -> None:
        self._answers = list(answers) or [None]
        self._raises = raises
        self.checks = 0

    async def check(self) -> bool | None:
        """The next canned answer.

        Raises:
            RuntimeError: this grader was built to fail.
        """
        self.checks += 1
        if self._raises:
            raise RuntimeError("this grader cannot reach the workspace")
        return self._answers[min(self.checks, len(self._answers)) - 1]


class ScriptedCompletion:
    """A `Completion` that answers from a script and records every request it was given."""

    def __init__(
        self,
        replies: Sequence[str],
        *,
        tokens: TokenPair = SCRIPTED_TOKENS,
        cache: TokenPair = NO_CACHE,
        cut: str | None = None,
    ) -> None:
        self._replies = list(replies)
        self._cut = cut
        self._tokens = tokens
        self._cache = cache
        self.requests: list[tuple[str, list[ChatMessage], int]] = []
        self.thinking: list[int | None] = []
        self.efforts: list[str | None] = []

    @property
    def systems(self) -> list[str]:
        """The system prompt of every request, in order."""
        return [system for system, _messages, _max_tokens in self.requests]

    @property
    def sent(self) -> list[list[ChatMessage]]:
        """The message list of every request, in order."""
        return [messages for _system, messages, _max_tokens in self.requests]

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
        """The next scripted reply.

        Raises:
            RuntimeError: the script ran out.
        """
        self.requests.append((system, list(messages), max_tokens))
        self.thinking.append(thinking_tokens)
        self.efforts.append(effort)
        if len(self.requests) > len(self._replies):
            raise RuntimeError(f"the script holds {len(self._replies)} reply(ies) and a {len(self.requests)}th ran")
        return CompletionResult(
            text=self._replies[len(self.requests) - 1],
            usage=Usage(
                uncached_input=self._tokens[0],
                output=self._tokens[1],
                cache_creation=self._cache[0],
                cache_read=self._cache[1],
            ),
            model=model,
            cut=self._cut,
        )
