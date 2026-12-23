"""The environment variables the Delegate harness reads, as its own `HarnessSettings`.

The session builds one instance from the environment (after ``.env``); the launch reads it with
`DelegateSettings.of`. The credential reaches the host on its first stdin line and the backend in
the request's options, so the host reads neither from its environment.
"""

from __future__ import annotations

from pydantic import Field

from coder_eval.spi import CREDENTIAL, HarnessSettings


class DelegateSettings(HarnessSettings):
    """The SDK's credential, tenant and backend."""

    delegate_auth_token: str | None = Field(default=None, json_schema_extra=CREDENTIAL)
    """The user token, the SDK's ``auth.accessToken``."""

    delegate_auth_token_file: str | None = None
    """A file that holds the token (``DELEGATE_AUTH_TOKEN_FILE``), read again at each turn's launch; it wins
    over ``delegate_auth_token``."""

    delegate_tenant_id: str | None = None
    """The tenant id, the SDK's ``auth.tenantId``."""

    delegate_org_id: str | None = None
    """The organization id, the SDK's ``auth.organizationId``."""

    delegate_org_slug: str | None = None
    """The organization's name, the SDK's ``auth.organizationName``."""

    delegate_tenant_slug: str | None = None
    """The tenant's name, the SDK's ``auth.tenantName``."""

    delegate_env: str | None = None
    """The backend environment, the SDK option ``environment``."""

    delegate_backend_url: str | None = None
    """A backend that overrides the environment's, the SDK option ``backendUrl``."""

    delegate_interop_url: str | None = None
    """An interop the SDK connects to instead of starting its own, on a local environment only
    (``DELEGATE_INTEROP_URL``)."""
