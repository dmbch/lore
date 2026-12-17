"""Adapter-layer config models: server identity, OIDC credentials, payload limits.

Owned by the adapter layer (Protocols-live-with-their-layer) and composed into
``LoreSettings`` by ``lore.config``.
"""

from typing import Annotated

from pydantic import Field, PositiveInt, SecretStr

from lore._pydantic import ConfigModel, Duration


class OidcConfig(ConfigModel):
    """Parsed OIDC credentials. `client_secret` is `SecretStr` so accidental
    serialisation prints `'**********'`; callers unwrap via `.get_secret_value()`.
    """

    discovery_url: str
    client_id: str
    client_secret: SecretStr
    extra_authorize_params: dict[str, str] = Field(default_factory=dict)


class LimitsConfig(ConfigModel):
    question: PositiveInt
    hypothesis: PositiveInt
    context: PositiveInt
    reasoning: PositiveInt


class AuthConfig(ConfigModel):
    """Authentication policy. ``required`` is the operator-controlled fail-fast:
    when true, bootstrap refuses to start without OIDC. ``verify_id_token`` selects
    the token the OIDC client verifies: the ID token when true, the access
    token when false. It does not switch verification off, but only the ID
    token's audience is checked.

    ``client_registration_ttl`` is how long a dynamically registered OAuth
    client is kept without getting tokens; every token exchange or refresh
    renews it. Registration is unauthenticated, so without a lifetime each
    one is a permanent ``_cache`` row. A client idle for longer registers
    again. Duration string (``"30d"``) or bare seconds, at least one: the
    OAuth proxy takes whole seconds.
    """

    required: bool = False
    verify_id_token: bool = True
    client_registration_ttl: Annotated[Duration, Field(ge=1.0, allow_inf_nan=False)] = 2592000.0


class ServerConfig(ConfigModel):
    name: str = "Lore"
    icon_url: str | None = None
