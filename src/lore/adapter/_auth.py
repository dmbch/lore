"""The OIDC auth provider and the encryption of its state at rest."""

from typing import TYPE_CHECKING

from fastmcp.server.auth.oidc_proxy import OIDCProxy
from key_value.aio.wrappers.encryption.fernet import FernetEncryptionWrapper

if TYPE_CHECKING:
    from key_value.aio.protocols.key_value import AsyncKeyValue

    from lore.adapter.config import OidcConfig
    from lore.config import LoreSettings


def _encrypt_client_storage(store: AsyncKeyValue, *, oidc: OidcConfig) -> AsyncKeyValue:
    """Fernet-wrap the bare store for ``OAuthProxy``'s ``client_storage``.

    The adapter owns the wrapping because it owns the key material: the key
    derives (PBKDF2) from the OIDC client secret, so the secret never leaves
    the module that already unwraps it for ``OIDCProxy``.
    ``raise_on_decryption_error=False`` mirrors fastmcp's own posture: an
    undecryptable row (rotated secret, corrupted blob) is a cache miss
    forcing re-auth, not a crash.
    """
    return FernetEncryptionWrapper(
        key_value=store,
        source_material=oidc.client_secret.get_secret_value(),
        # The client_id as salt: public (salts need no secrecy, only
        # unpredictability before theft), per-deployment (precomputed
        # tables buy nothing), replica-stable, and it rotates only
        # alongside the secret, which already forces re-auth.
        salt=oidc.client_id,
        raise_on_decryption_error=False,
    )


def build_auth(settings: LoreSettings, *, storage: AsyncKeyValue | None = None) -> OIDCProxy | None:
    if settings.oidc is None or settings.base_url is None:
        return None
    return OIDCProxy(
        config_url=settings.oidc.discovery_url,
        client_id=settings.oidc.client_id,
        # Unwrap the SecretStr at the OIDC client boundary; the encryption
        # helper above reuses it as Fernet key material on the same branch.
        # Every other code path sees the masked repr.
        client_secret=settings.oidc.client_secret.get_secret_value(),
        base_url=settings.base_url,
        # Hardcoded: 'sub' is only guaranteed when 'openid' is requested.
        required_scopes=["openid"],
        verify_id_token=settings.auth.verify_id_token,
        # Forwarded verbatim from OIDC_URL query (e.g. Google's `hd=`, a sign-in-page hint,
        # not a restriction: access control is the IdP's).
        extra_authorize_params=settings.oidc.extra_authorize_params,
        client_registration_ttl_seconds=int(settings.auth.client_registration_ttl),
        # The wrap happens only on this branch: this guard is the one
        # "is OIDC on" decision, so the composition root never mirrors it
        # and no key derivation is spent on a server without OIDC auth.
        # On None, OAuthProxy builds its own local file-store default:
        # the explicit kwarg and an omitted one are the same upstream
        # code path.
        client_storage=(
            _encrypt_client_storage(storage, oidc=settings.oidc) if storage is not None else None
        ),
    )
