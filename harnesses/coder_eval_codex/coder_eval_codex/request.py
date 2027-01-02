"""When the main thread's open model request started, and when its first output item did.

The app-server marks neither, so `OpenRequest` reads both off the items: a request starts at the first
``userMessage`` before any output, or where the previous generation closed. A tool call still open at that
close leaves the start unmeasured. A retry does not restart it.
"""

from __future__ import annotations

from coder_eval.spi import Fact, FirstOutputSeen, RequestStarted, epoch_stamp


class OpenRequest:
    """The open request's two stamps, in the app-server's epoch milliseconds; ``None`` is unmeasured."""

    def __init__(self, start_ms: int | None = None) -> None:
        self._start_ms = start_ms
        self._from_user = False
        self._user_id: str | None = None
        self._sealed = False
        self._first_output_ms: int | None = None
        self._output_seen = False

    def prompt_started(self, item_id: str | None, started_ms: int | None) -> None:
        """The first ``userMessage`` before any output starts the request, whatever closed before it."""
        if self._sealed or self._from_user:
            return
        self._start_ms, self._from_user, self._user_id = started_ms, True, item_id

    def prompt_completed(self, item_id: str | None, completed_ms: int | None) -> None:
        """The completion of that same message is the better stamp, and no later message moves it."""
        if self._sealed:
            return
        if not self._from_user:
            self._start_ms, self._from_user, self._user_id = completed_ms, True, item_id
            self._sealed = True
        elif self._user_id is not None and item_id == self._user_id:
            self._start_ms = completed_ms if completed_ms is not None else self._start_ms
            self._sealed = True

    def seal(self) -> None:
        """Output arrived, so a later ``userMessage`` belongs to another request."""
        self._sealed = True

    def output(self, started_ms: int | None) -> None:
        """An output item started. Only the first one counts, also when it has no stamp."""
        self.seal()
        if not self._output_seen:
            self._output_seen, self._first_output_ms = True, started_ms

    def drop_output(self) -> None:
        """The output was empty and unbilled: the request is still open, and waits for its first output."""
        self._first_output_ms, self._output_seen = None, False
        self._sealed = self._from_user

    def facts(self) -> list[Fact]:
        """What is known of the request. A missing stamp says nothing, so the step stays unmeasured."""
        facts: list[Fact] = []
        if self._start_ms is not None:
            facts.append(RequestStarted(mark=epoch_stamp(self._start_ms)))
        if self._first_output_ms is not None:
            facts.append(FirstOutputSeen(mark=epoch_stamp(self._first_output_ms)))
        return facts
