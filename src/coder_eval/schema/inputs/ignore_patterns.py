"""One shape check for an ignore-pattern entry, shared by the sandbox and the agent config."""


def normalize_ignore_pattern_entry(raw: str) -> str:
    """Strip an ignore-pattern entry and reject a shape that cannot mean anything.

    Raises:
        ValueError: the entry is empty or whitespace-only, or a bare ``"!"`` with no target.
    """
    entry = raw.strip()
    if not entry:
        raise ValueError(f"ignore pattern entry is empty or whitespace-only: {raw!r}")
    if entry == "!":
        raise ValueError("ignore pattern entry '!' is bare negation with no target")
    return entry
