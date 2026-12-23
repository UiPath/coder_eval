"""One lint finding, the value every ``Rnn`` rule returns."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Violation:
    """``end_line`` is the last line the offending node spans; ``0`` means single-line."""

    rule_id: str
    file: str
    line: int
    col: int
    message: str
    end_line: int = 0

    def __str__(self) -> str:
        return f"{self.file}:{self.line}:{self.col}: {self.rule_id} {self.message}"
