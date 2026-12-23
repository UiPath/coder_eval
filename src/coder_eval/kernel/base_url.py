"""The one check of an endpoint URL that a setting names. No message holds the URL, because a URL
can carry a credential."""

from __future__ import annotations

from urllib.parse import urlsplit


def url_shape_problem(url: str, *, variable: str) -> str | None:
    """Why ``url`` is not an http(s) URL with a host and a valid port (1 to 65535 when it is set),
    or ``None``. ``variable`` names the setting in the message."""
    malformed = f"{variable} has a malformed host or port"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return malformed
    if port == 0:
        return malformed
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return f"{variable} must be an http(s) URL with a host"
    return None


def base_url_problem(url: str, *, variable: str, key_variable: str, query_hint: str = "") -> str | None:
    """Why ``url`` cannot go on an argv or into a file that the agent's CLI saves, or ``None``.

    It is `url_shape_problem`, then a user name or a password, then a query or a fragment.
    ``key_variable`` names the setting that holds the key. The query message puts ``query_hint``
    in front of "put the key in", so a hint ends with a space. A token in the path cannot be told
    from a path, so it is not caught.
    """
    if (shape := url_shape_problem(url, variable=variable)) is not None:
        return shape
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        return f"{variable} carries a user name or password: put the key in {key_variable}"
    if parts.query or parts.fragment:
        return f"{variable} carries a query or fragment: {query_hint}put the key in {key_variable}"
    return None
