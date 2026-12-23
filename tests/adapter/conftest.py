"""Shared adapter fixtures: settings, a server over a stub system, tool calls."""

import os
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration
from pydantic import SecretStr

from lore.adapter import OidcConfig
from lore.adapter._server import create_server
from lore.config import LoreSettings, load_settings
from lore.domain import ConsultLoreResponse
from lore.orchestrator import Orchestrator

COMPLETE_TOML = Path(__file__).parents[1] / "fixtures" / "lore_complete.toml"
AUTH_FAILED = "authentication failed: access token has no usable 'iss' and 'sub' claims"
ISS = "https://idp.example.com"


@asynccontextmanager
async def noop_system(orchestrator: Orchestrator | None = None) -> AsyncGenerator[Orchestrator]:
    """System factory for tests: yields the given orchestrator, or an inert mock.

    Passed to ``create_server`` uncalled (or via ``partial``): the server
    calls it per lifespan cycle, minting a fresh CM each time.
    """
    yield orchestrator if orchestrator is not None else MagicMock(spec=Orchestrator)


def with_oidc(
    settings: LoreSettings,
    *,
    base_url: str | None = "https://lore.example.com",
    extra_authorize_params: dict[str, str] | None = None,
    client_id: str = "test-client",
    client_secret: SecretStr | None = None,
) -> LoreSettings:
    """Settings with the standard test OIDC credentials; ``base_url=None`` drops the pairing."""
    return settings.model_copy(
        update={
            "oidc": OidcConfig(
                discovery_url="https://auth.example.com/.well-known/openid-configuration",
                client_id=client_id,
                client_secret=client_secret or SecretStr("test-secret"),
                extra_authorize_params=extra_authorize_params or {},
            ),
            "base_url": base_url,
        }
    )


@contextmanager
def offline_discovery(*, issuer: str = ISS) -> Generator[None]:
    """Replace the OIDC discovery fetch, so a real ``OIDCProxy`` builds without a network.

    Pass ``storage=MemoryStore()`` when building one: with no storage the
    proxy creates its default file store on disk.
    """
    discovery = OIDCConfiguration.model_validate(
        {
            "issuer": issuer,
            "authorization_endpoint": "https://idp.example.com/authorize",
            "token_endpoint": "https://idp.example.com/token",
            "jwks_uri": "https://idp.example.com/jwks",
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
        }
    )
    with patch.object(OIDCConfiguration, "get_oidc_configuration", return_value=discovery):
        yield


@pytest.fixture()
def bootstrap_env() -> Generator[None]:
    """Minimal env for bootstrap: SQLite in-memory, no OTLP, quiet logs."""
    env = {"DATABASE_URL": "sqlite:///:memory:"}
    with patch.dict(os.environ, env, clear=True):
        yield


@pytest.fixture()
def settings(bootstrap_env: None) -> LoreSettings:
    return load_settings(toml_path=COMPLETE_TOML)


@pytest.fixture()
def server(settings: LoreSettings) -> FastMCP[Orchestrator]:
    return create_server(settings=settings, system=noop_system)


@pytest.fixture()
def mock_orchestrator() -> AsyncMock:
    orch = AsyncMock(spec=Orchestrator)
    orch.consult.return_value = ConsultLoreResponse(answer="the answer")
    return orch


@pytest.fixture()
def wired_server(settings: LoreSettings, mock_orchestrator: AsyncMock) -> FastMCP[Orchestrator]:
    return create_server(settings=settings, system=partial(noop_system, mock_orchestrator))


async def call_tool(server: FastMCP[Orchestrator], name: str, arguments: dict[str, object]):
    """Drive one tool call through the in-memory client.

    Each call opens a fresh client session, entering the real server
    lifespan; the server mints a fresh system scope per cycle, so calling
    this helper repeatedly against one server is fine.
    """
    async with Client(server) as client:
        return await client.call_tool(name, arguments)
