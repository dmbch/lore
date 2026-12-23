"""Tests for lore.adapter._server: the assembled FastMCP server."""

from collections.abc import Sequence
from unittest.mock import MagicMock, patch

from fastmcp import FastMCP
from fastmcp.tools import Tool

from lore.adapter._contract import (
    CONSULT_TOOL,
    load_server_contract,
)
from lore.adapter._server import create_server
from lore.config import LoreSettings
from lore.orchestrator import Orchestrator
from tests.adapter.conftest import noop_system


def test_bundled_logo_returns_png_data_uri() -> None:
    import base64

    from lore.adapter._server import _bundled_logo  # pyright: ignore[reportPrivateUsage]

    uri = _bundled_logo()
    assert uri.startswith("data:image/png;base64,")
    payload = uri.removeprefix("data:image/png;base64,")
    decoded = base64.b64decode(payload)
    assert decoded[:8] == b"\x89PNG\r\n\x1a\n"  # PNG magic


async def test_server_registers_tool_with_configured_name(
    server: FastMCP[Orchestrator],
) -> None:
    tools = await _list_tools(server)
    names = [t.name for t in tools]
    assert "consult" in names


async def test_server_registers_observatory_entry_tool(
    server: FastMCP[Orchestrator],
) -> None:
    """The composed server carries the observatory: ``observe`` is model-visible.

    Pins the ``add_provider`` wiring in ``create_server``, which also puts the
    observatory tools behind the server's masking and identity middleware.
    """
    tools = await _list_tools(server)
    names = [t.name for t in tools]
    assert "observe" in names


def test_instructions_teach_disbelief_via_negative_confidence(
    server: FastMCP[Orchestrator],
) -> None:
    """Disbelief-via-negative-confidence teaching lives in the ambient instructions."""
    text = (server.instructions or "").lower()
    assert "negative confidence" in text
    assert "textual negation" in text or "do not negate" in text or "not a textual" in text


def test_instructions_come_from_contract(
    server: FastMCP[Orchestrator], settings: LoreSettings
) -> None:
    """Server instructions are sourced from the contract file, not hardcoded."""
    contract = load_server_contract(settings.prompts.contract)
    assert server.instructions == contract.instructions


async def test_tool_description_comes_from_contract(
    server: FastMCP[Orchestrator], settings: LoreSettings
) -> None:
    """The consult tool description is sourced from the contract file."""
    contract = load_server_contract(settings.prompts.contract)
    consult = next(t for t in await _list_tools(server) if t.name == CONSULT_TOOL)
    assert consult.description == contract.tools.consult.description


async def test_observe_description_comes_from_contract(
    server: FastMCP[Orchestrator], settings: LoreSettings
) -> None:
    """The observe tool description is sourced from the contract file."""
    contract = load_server_contract(settings.prompts.contract)
    observe = next(t for t in await _list_tools(server) if t.name == "observe")
    assert observe.description == contract.tools.observe.description


async def test_claims_backend_description_comes_from_contract(
    server: FastMCP[Orchestrator], settings: LoreSettings
) -> None:
    """The app-only backend is on the wire too, so its prose is contract-owned."""
    contract = load_server_contract(settings.prompts.contract)
    claims = next(t for t in await _list_tools(server) if t.name == "_observe_claims")
    assert claims.description == contract.tools.observe_claims.description


def test_server_version_defaults_to_dev_marker(
    server: FastMCP[Orchestrator],
) -> None:
    """The settings default (a source build) surfaces as serverInfo's dev marker."""
    assert server.version == "0.0.0+dev"


def test_server_reports_configured_version(settings: LoreSettings) -> None:
    versioned = create_server(
        settings=settings.model_copy(update={"version": "1.2.3"}),
        system=noop_system,
    )
    assert versioned.version == "1.2.3"


def test_create_server_uses_configured_icon_url(settings: LoreSettings) -> None:
    configured = settings.model_copy(
        update={
            "server": settings.server.model_copy(
                update={"icon_url": "https://example.com/lore.png"}
            )
        }
    )
    server = create_server(settings=configured, system=noop_system)
    assert server.icons is not None
    assert len(server.icons) == 1
    assert server.icons[0].src == "https://example.com/lore.png"


def test_create_server_falls_back_to_bundled_logo(settings: LoreSettings) -> None:
    from lore.adapter._server import _bundled_logo  # pyright: ignore[reportPrivateUsage]

    # settings has icon_url=None by default (fixture uses base TOML).
    assert settings.server.icon_url is None  # sanity-check the fixture state
    server = create_server(settings=settings, system=noop_system)
    assert server.icons is not None
    assert len(server.icons) == 1
    assert server.icons[0].src == _bundled_logo()


def test_server_with_oidc_configures_auth(settings: LoreSettings) -> None:
    sentinel = MagicMock()
    with patch("lore.adapter._server.build_auth", return_value=sentinel):
        oidc_server = create_server(settings=settings, system=noop_system)
    assert oidc_server.auth is sentinel


def test_server_without_oidc_has_no_auth(server: FastMCP[Orchestrator]) -> None:
    assert server.auth is None


def test_create_server_forwards_storage_to_build_auth(settings: LoreSettings) -> None:
    storage = MagicMock()
    with patch("lore.adapter._server.build_auth", return_value=None) as mock_build:
        create_server(settings=settings, system=noop_system, storage=storage)
    assert mock_build.call_args.kwargs["storage"] is storage


def test_create_server_forwards_storage_to_fastmcp_session_state(
    settings: LoreSettings,
) -> None:
    """The same injected store reaches FastMCP bare as its session-state
    backend; collections keep it isolated from the encrypted OAuth lane.
    """
    storage = MagicMock()
    server = create_server(settings=settings, system=noop_system, storage=storage)
    assert server._state_storage is storage  # pyright: ignore[reportPrivateUsage]


async def _list_tools(server: FastMCP[Orchestrator]) -> Sequence[Tool]:
    return await server.list_tools()
