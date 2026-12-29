"""What one key has on disk: its resume status and every record stored for it.

`RunStore.status(key)` answers a :data:`StoreStatus`; resume reads nothing else. `RunStore.load(key)`
answers a :class:`coder_eval.schema.records.replicate.Replicate`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Pending:
    """Nothing readable has been written for this key yet."""


@dataclass(frozen=True)
class Executed:
    """The execution record parses; no grade has been appended."""


@dataclass(frozen=True)
class Graded:
    """``n`` grade lines parse. The last one is the current verdict."""

    n: int


type StoreStatus = Pending | Executed | Graded


def read_text(path: Path) -> str | None:
    """The file's text, or ``None`` when it is absent, unreadable or not valid UTF-8.

    A truncation that lands inside a multi-byte character raises ``UnicodeDecodeError``, a
    ``ValueError`` and not an ``OSError`` — and it is the same torn file as any other.
    """
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def first_line(error: Exception) -> str:
    """The first line of an error's text: the reason a record could not be read."""
    return str(error).split("\n")[0].strip()


def nonblank_lines(path: Path) -> list[str]:
    """Every non-blank line of a JSON Lines file, decoded with replacement, so a torn multi-byte
    fragment spoils only its own line; none when the file cannot be read.

    A line ends at a newline only: JSON holds U+0085, U+2028 and U+2029 unescaped, and
    ``str.splitlines`` splits on them too."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [line for line in text.split("\n") if line.strip()]
