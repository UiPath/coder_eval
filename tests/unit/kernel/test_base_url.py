"""`base_url_problem` and `url_shape_problem`: the one check of an endpoint URL that a setting names."""

from __future__ import annotations

import pytest

from coder_eval.kernel.base_url import base_url_problem, url_shape_problem


CREDENTIAL = "X_BASE_URL carries a user name or password: put the key in X_API_KEY"
QUERY = "X_BASE_URL carries a query or fragment: set X_VERSION, and put the key in X_API_KEY"
MALFORMED = "X_BASE_URL has a malformed host or port"
NOT_HTTP = "X_BASE_URL must be an http(s) URL with a host"


def problem(url: str) -> str | None:
    return base_url_problem(url, variable="X_BASE_URL", key_variable="X_API_KEY", query_hint="set X_VERSION, and ")


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("https://user:pw@h/v1", CREDENTIAL),
        ("https://token@h/v1", CREDENTIAL),
        ("https://h/v1?k=v", QUERY),
        ("https://h/v1#f", QUERY),
        ("https://h:notaport/v1", MALFORMED),
        ("https://h:99999/v1", MALFORMED),
        ("https://h:0/v1", MALFORMED),
        ("http://[::1/v1", MALFORMED),
        ("h/v1", NOT_HTTP),
        ("ftp://h/v1", NOT_HTTP),
        ("https://", NOT_HTTP),
    ],
    ids=[
        "user-and-password",
        "user-only",
        "query",
        "fragment",
        "port-not-a-number",
        "port-out-of-range",
        "port-zero",
        "unclosed-ipv6",
        "no-scheme",
        "not-http",
        "no-host",
    ],
)
def test_a_url_that_cannot_reach_the_endpoint_is_refused(url: str, message: str) -> None:
    assert problem(url) == message


@pytest.mark.parametrize("url", ["https://example-resource.openai.azure.com/openai/v1", "http://[::1]:4000/v1"])
def test_a_real_endpoint_passes(url: str) -> None:
    assert problem(url) is None


def test_the_shape_check_accepts_a_gateway_url_with_a_user_and_password() -> None:
    assert url_shape_problem("http://user:pw@h:4000", variable="X_BASE_URL") is None


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("https://user:pw@h/v1", "pw"),
        ("https://token@h/v1", "token"),
        ("https://h/v1?k=v", "k=v"),
        ("https://h:notaport/v1", "notaport"),
    ],
)
def test_no_message_repeats_the_url(url: str, secret: str) -> None:
    found = problem(url)
    assert found is not None
    assert secret not in found
