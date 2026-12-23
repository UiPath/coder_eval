"""`DelegateSettings`: the names it reads are the names the host's credentials line and options carry."""

from __future__ import annotations

import pytest

from coder_eval.schema.settings import credential_fields, environment_names
from coder_eval_uipath.delegate.contract import LIVE_CREDENTIAL_NAMES
from coder_eval_uipath.delegate.settings import DelegateSettings


def test_the_settings_read_exactly_the_delegate_names() -> None:
    """``DELEGATE_AUTH_TOKEN_FILE`` and ``DELEGATE_INTEROP_URL`` are read on the host, not by the Node host."""
    names = {name for field, info in DelegateSettings.model_fields.items() for name in environment_names(field, info)}
    assert names == {
        *LIVE_CREDENTIAL_NAMES,
        "DELEGATE_ENV",
        "DELEGATE_BACKEND_URL",
        "DELEGATE_AUTH_TOKEN_FILE",
        "DELEGATE_INTEROP_URL",
    }


def test_the_token_file_and_the_interop_url_reach_their_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DELEGATE_AUTH_TOKEN_FILE", "/a/.auth")
    monkeypatch.setenv("DELEGATE_INTEROP_URL", "http://localhost:5077")
    settings = DelegateSettings()
    assert (settings.delegate_auth_token_file, settings.delegate_interop_url) == ("/a/.auth", "http://localhost:5077")


def test_neither_new_name_is_a_credential() -> None:
    """A path and a URL: neither is a model credential of the registry."""
    assert credential_fields(DelegateSettings) == {"delegate_auth_token"}
