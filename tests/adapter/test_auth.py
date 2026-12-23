"""Tests for lore.adapter._auth: the OIDC provider and its state at rest.

Encryption posture of OAuth client storage: adapter-owned Fernet.
``build_auth`` wraps the composition root's bare store in
``FernetEncryptionWrapper`` keyed off its own OIDC settings, so the client
secret never leaves the adapter and the repository layer never sees OIDC
bytes. These tests capture the wrapped store by patching ``OIDCProxy`` with an
autospec (so a kwarg the real constructor rejects fails here, not at startup)
and drive it against a real SQLite-backed ``LoreCacheStore``: ciphertext lands
in the ``_cache`` value column, and an undecryptable row (rotated secret,
different deployment) degrades to a cache miss.
"""

import sqlite3
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from fastmcp.server.auth.providers.jwt import JWTVerifier
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.encryption.fernet import FernetEncryptionWrapper
from pydantic import SecretStr

from lore.adapter._auth import build_auth
from lore.config import LoreSettings
from lore.repositories import LoreCacheStore, PoolCell, RepositoryPool, connect, run_migrations
from tests.adapter.conftest import ISS, offline_discovery, with_oidc
from tests.repositories._orchestrator_fixtures import make_settings

if TYPE_CHECKING:
    from key_value.aio.protocols.key_value import AsyncKeyValue

# Schema dimension for the throwaway test database. OAuth storage never
# touches vector tables; any valid dimension works.
_SCHEMA_DIM = 8


def _oauth_storage(settings: LoreSettings, *, pool_cell: PoolCell) -> AsyncKeyValue:
    """Capture the client_storage that ``build_auth`` hands ``OIDCProxy``.

    The isinstance assert is a narrowing device; the wrapper type itself is
    pinned by ``test_build_auth_wraps_the_storage_into_client_storage``
    below.
    """
    with patch("lore.adapter._auth.OIDCProxy", autospec=True) as mock_proxy:
        build_auth(settings, storage=LoreCacheStore(pool_cell=pool_cell))
    storage = mock_proxy.call_args.kwargs["client_storage"]
    assert isinstance(storage, FernetEncryptionWrapper)
    return storage


def _real_proxy(settings: LoreSettings, *, issuer: str = ISS) -> OIDCProxy:
    """The real OIDCProxy, built offline: only the discovery fetch is replaced.

    An in-memory store keeps the proxy off its default file store.
    """
    with offline_discovery(issuer=issuer):
        auth = build_auth(settings, storage=MemoryStore())
    assert auth is not None
    return auth


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "lore.db"


@pytest.fixture
async def sqlite_pool(db_path: Path) -> AsyncGenerator[RepositoryPool]:
    settings = make_settings(dsn=f"sqlite:///{db_path}")
    run_migrations(settings=settings, embedding_dim=_SCHEMA_DIM)
    pool = await connect(settings)
    yield pool
    await pool.close()


class TestOauthStorageEncryption:
    async def test_stored_value_is_not_plaintext_in_db(
        self, settings: LoreSettings, sqlite_pool: RepositoryPool, db_path: Path
    ) -> None:
        storage = _oauth_storage(with_oidc(settings), pool_cell=PoolCell(pool=sqlite_pool))
        await storage.put(
            "client-abc", {"token": "plaintext-canary-hunter2"}, collection="mcp-clients"
        )

        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT value FROM _cache WHERE collection = ? AND key = ?",
                ("mcp-clients", "client-abc"),
            ).fetchone()

        assert row is not None
        stored = row[0]
        assert isinstance(stored, str)
        assert "plaintext-canary-hunter2" not in stored

    async def test_wrapped_store_round_trips_through_encryption(
        self, settings: LoreSettings, sqlite_pool: RepositoryPool
    ) -> None:
        storage = _oauth_storage(with_oidc(settings), pool_cell=PoolCell(pool=sqlite_pool))
        value = {"access_token": "abc", "scopes": ["openid"], "active": True}

        await storage.put("client-abc", value, collection="mcp-clients")

        assert await storage.get("client-abc", collection="mcp-clients") == value

    async def test_wrong_secret_fails_to_decrypt_gracefully(
        self, settings: LoreSettings, sqlite_pool: RepositoryPool
    ) -> None:
        """A rotated client secret degrades to a cache miss (re-auth), not a crash."""
        cell = PoolCell(pool=sqlite_pool)
        writer = _oauth_storage(
            with_oidc(settings, client_secret=SecretStr("alpha")), pool_cell=cell
        )
        reader = _oauth_storage(
            with_oidc(settings, client_secret=SecretStr("beta")), pool_cell=cell
        )

        await writer.put("client-abc", {"token": "secret"}, collection="mcp-clients")

        assert await reader.get("client-abc", collection="mcp-clients") is None

    async def test_same_secret_different_client_id_derives_different_keys(
        self, settings: LoreSettings, sqlite_pool: RepositoryPool
    ) -> None:
        """The salt mixes in the client_id, making it per-deployment: two
        deployments sharing a secret still derive distinct keys, and
        precomputation against the public constant salt buys nothing.
        """
        cell = PoolCell(pool=sqlite_pool)
        writer = _oauth_storage(with_oidc(settings), pool_cell=cell)
        reader = _oauth_storage(with_oidc(settings, client_id="other-client"), pool_cell=cell)

        await writer.put("client-abc", {"token": "secret"}, collection="mcp-clients")

        assert await reader.get("client-abc", collection="mcp-clients") is None


def test_build_auth_returns_none_without_oidc(settings: LoreSettings) -> None:
    assert build_auth(settings) is None


def test_build_auth_returns_none_without_base_url(settings: LoreSettings) -> None:
    assert build_auth(with_oidc(settings, base_url=None)) is None


def test_build_auth_forwards_oidc_credentials_to_proxy(settings: LoreSettings) -> None:
    """OidcConfig + base_url flow into OIDCProxy as the four core construction kwargs.

    Asserts kwargs individually so future kwarg additions don't drift this test
    structurally. Per-kwarg tests below cover the trust-grading additions
    (`required_scopes`, `verify_id_token`, `extra_authorize_params`).
    The autospec makes a renamed or dropped constructor kwarg a TypeError.
    """
    oidc_settings = with_oidc(settings)
    with patch("lore.adapter._auth.OIDCProxy", autospec=True) as mock_proxy:
        result = build_auth(oidc_settings)
    kwargs = mock_proxy.call_args.kwargs
    assert kwargs["config_url"] == "https://auth.example.com/.well-known/openid-configuration"
    assert kwargs["client_id"] == "test-client"
    assert kwargs["client_secret"] == "test-secret"
    assert kwargs["base_url"] == "https://lore.example.com"
    assert result is mock_proxy.return_value


@pytest.mark.parametrize("verify", [True, False])
def test_build_auth_requires_openid_whether_or_not_the_id_token_is_verified(
    settings: LoreSettings, *, verify: bool
) -> None:
    """openid is hardcoded: the minimum under which OIDC guarantees a ``sub``.

    fastmcp lands the scope floor on the proxy through two different paths
    (verifier or proxy), depending on verify_id_token; both must end at openid."""
    oidc_settings = with_oidc(settings).model_copy(
        update={"auth": settings.auth.model_copy(update={"verify_id_token": verify})}
    )
    assert _real_proxy(oidc_settings).required_scopes == ["openid"]


@pytest.mark.parametrize("verify", [True, False])
def test_build_auth_forwards_verify_id_token_from_auth_section(
    settings: LoreSettings, *, verify: bool
) -> None:
    oidc_settings = with_oidc(settings).model_copy(
        update={"auth": settings.auth.model_copy(update={"verify_id_token": verify})}
    )
    with patch("lore.adapter._auth.OIDCProxy", autospec=True) as mock_proxy:
        build_auth(oidc_settings)
    assert mock_proxy.call_args.kwargs["verify_id_token"] is verify


def test_build_auth_forwards_registration_ttl_as_whole_seconds(settings: LoreSettings) -> None:
    """Registration is unauthenticated: without a lifetime every one is a permanent row.

    The proxy keeps the lifetime private, so this pins the forwarded integer;
    the expiry mechanics are fastmcp's.
    """
    oidc_settings = with_oidc(settings).model_copy(
        update={"auth": settings.auth.model_copy(update={"client_registration_ttl": 3600.0})}
    )
    with patch("lore.adapter._auth.OIDCProxy", autospec=True) as mock_proxy:
        build_auth(oidc_settings)
    assert mock_proxy.call_args.kwargs["client_registration_ttl_seconds"] == 3600


def test_build_auth_forwards_extra_authorize_params_from_settings(
    settings: LoreSettings,
) -> None:
    """Non-empty extra_authorize_params flows through verbatim (e.g. Google's hd=)."""
    oidc_settings = with_oidc(settings, extra_authorize_params={"hd": "example.com"})
    with patch("lore.adapter._auth.OIDCProxy", autospec=True) as mock_proxy:
        build_auth(oidc_settings)
    assert mock_proxy.call_args.kwargs["extra_authorize_params"] == {"hd": "example.com"}


def test_build_auth_wraps_the_storage_into_client_storage(
    settings: LoreSettings,
) -> None:
    """With OIDC on, the injected store reaches OIDCProxy Fernet-wrapped:
    the adapter owns the encryption because it owns the key material.
    Crypto behavior is pinned by the storage tests above.

    A real in-memory store, not a mock: the wrapper's beartype guard
    checks the AsyncKeyValue protocol at construction.
    """
    store = MemoryStore()
    with patch("lore.adapter._auth.OIDCProxy", autospec=True) as mock_proxy:
        build_auth(with_oidc(settings), storage=store)
    forwarded = mock_proxy.call_args.kwargs["client_storage"]
    assert isinstance(forwarded, FernetEncryptionWrapper)
    assert forwarded.key_value is store


def test_build_auth_without_oidc_spends_no_encryption(settings: LoreSettings) -> None:
    """No OIDC, no wrap: PBKDF2 key derivation is never spent on a server
    without auth. The OIDC guard in build_auth is the one decision point;
    the composition root passes storage unconditionally.
    """
    with patch("lore.adapter._auth.FernetEncryptionWrapper") as mock_wrapper:
        assert build_auth(settings, storage=MemoryStore()) is None
    mock_wrapper.assert_not_called()


def test_build_auth_defaults_client_storage_to_none(settings: LoreSettings) -> None:
    """None reaches OIDCProxy, whose own code path builds the file-store default."""
    with patch("lore.adapter._auth.OIDCProxy", autospec=True) as mock_proxy:
        build_auth(with_oidc(settings))
    assert mock_proxy.call_args.kwargs["client_storage"] is None


@pytest.mark.parametrize(
    "issuer",
    [
        pytest.param("https://idp.example.com", id="bare-host"),
        pytest.param("https://idp.example.com/", id="trailing-slash"),
    ],
)
def test_proxy_configures_its_verifier_with_the_discovery_issuer_verbatim(
    settings: LoreSettings, issuer: str
) -> None:
    """The oracle id hashes the token's ``iss``, trusted because the verifier
    matches it against the discovery document's ``issuer``. Built offline: only
    the discovery fetch is replaced. The two spellings pin that nothing on the
    way normalizes the string: URL normalization would append a slash to the
    bare host, a tidy-up would strip the other."""
    auth = _real_proxy(with_oidc(settings), issuer=issuer)

    verifier = auth.get_token_verifier()

    assert isinstance(verifier, JWTVerifier)
    assert verifier.issuer == issuer
