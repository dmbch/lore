"""Tests for lore.adapter._middleware: oracle identity resolution."""

import os
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from fastmcp import Client
from fastmcp.exceptions import ToolError

from lore.adapter._mcp import create_server
from lore.adapter._middleware import OracleIdentityMiddleware
from lore.config import LoreSettings, load_settings
from lore.domain import LOCAL_ORACLE
from lore.orchestrator import Orchestrator

_AUTH_FAILED = "authentication failed: access token has no usable 'sub' claim"
_COMPLETE_TOML = Path(__file__).parents[1] / "fixtures" / "lore_complete.toml"


def _context() -> MagicMock:
    """A MiddlewareContext stand-in with an async-state fastmcp Context."""
    context = MagicMock()
    context.fastmcp_context = MagicMock()
    context.fastmcp_context.set_state = AsyncMock()
    return context


def _token(claims: dict[str, object]) -> MagicMock:
    token = MagicMock()
    token.claims = claims
    return token


async def test_token_sub_becomes_oracle_id() -> None:
    context = _context()
    call_next = AsyncMock(return_value="downstream result")
    with patch(
        "lore.adapter._middleware.get_access_token",
        return_value=_token({"sub": "oracle-42"}),
    ):
        result = await OracleIdentityMiddleware().on_call_tool(context, call_next)
    context.fastmcp_context.set_state.assert_awaited_once_with(
        "oracle_id", "oracle-42", serializable=False
    )
    call_next.assert_awaited_once_with(context)
    assert result == "downstream result"


async def test_no_token_falls_back_to_local_oracle() -> None:
    """Unauthenticated (stdio mode) resolves to the trusted local synthetic."""
    context = _context()
    call_next = AsyncMock()
    with patch("lore.adapter._middleware.get_access_token", return_value=None):
        await OracleIdentityMiddleware().on_call_tool(context, call_next)
    context.fastmcp_context.set_state.assert_awaited_once_with(
        "oracle_id", LOCAL_ORACLE, serializable=False
    )
    call_next.assert_awaited_once_with(context)


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"aud": "some-audience"}, id="missing-sub"),
        pytest.param({"sub": 12345}, id="non-string-sub"),
        pytest.param({"sub": ""}, id="empty-sub"),
        pytest.param({"sub": "_local"}, id="synthetic-local"),
        pytest.param({"sub": "_transfer"}, id="synthetic-transfer"),
    ],
)
async def test_unusable_sub_rejected_with_constant_message(claims: dict[str, object]) -> None:
    """Every rejection carries one constant message: nothing token-derived
    can leak through its shape. The tool is never reached."""
    context = _context()
    call_next = AsyncMock()
    with (
        patch("lore.adapter._middleware.get_access_token", return_value=_token(claims)),
        pytest.raises(ToolError) as exc_info,
    ):
        await OracleIdentityMiddleware().on_call_tool(context, call_next)
    assert str(exc_info.value) == _AUTH_FAILED
    call_next.assert_not_awaited()
    context.fastmcp_context.set_state.assert_not_awaited()


async def test_rejected_sub_leaves_operator_log_record() -> None:
    """A rejection raised here propagates before fastmcp's log arms fire, so
    the middleware's own warning is the only server-side trace of the probe.
    The wire stays constant; the diagnostic lives in the log."""
    context = _context()
    context.message.name = "consult"
    call_next = AsyncMock()
    with (
        patch(
            "lore.adapter._middleware.get_access_token", return_value=_token({"sub": "_transfer"})
        ),
        structlog.testing.capture_logs() as cap,
        pytest.raises(ToolError),
    ):
        await OracleIdentityMiddleware().on_call_tool(context, call_next)
    rejections = [e for e in cap if e["event"] == "auth.rejected"]
    assert len(rejections) == 1
    assert rejections[0]["tool"] == "consult"
    assert rejections[0]["sub"] == "'_transfer'"


@pytest.fixture()
def settings() -> Generator[LoreSettings]:
    """Minimal bootstrap env: SQLite in-memory, nothing ambient."""
    with patch.dict(os.environ, {"DATABASE_URL": "sqlite:///:memory:"}, clear=True):
        yield load_settings(toml_path=_COMPLETE_TOML)


@asynccontextmanager
async def _system(orchestrator: Orchestrator) -> AsyncGenerator[Orchestrator]:
    yield orchestrator


@pytest.mark.parametrize("sub", ["_local", "_transfer"])
async def test_app_tool_call_with_synthetic_sub_is_rejected(
    settings: LoreSettings, sub: str
) -> None:
    """The observatory UI calls app-only tools directly, so a real dispatch of
    each must pass the same identity gate as ``consult``.

    The tools come from the server's own list: whichever backend tools exist
    are covered, none by name.
    """
    orchestrator = AsyncMock(spec=Orchestrator)
    server = create_server(settings=settings, system=partial(_system, orchestrator))
    outcomes: dict[str, str] = {}

    async with Client(server) as client:
        app_only = [
            tool.name
            for tool in await client.list_tools()
            if (tool.meta or {}).get("ui", {}).get("visibility") == ["app"]
        ]
        with patch("lore.adapter._middleware.get_access_token", return_value=_token({"sub": sub})):
            for name in app_only:
                # No arguments on purpose: the gate fires before fastmcp
                # validates them, so a tool with required arguments is
                # rejected the same way. Outcomes are collected, not raised
                # one by one, so a failure names the tool that got through.
                try:
                    await client.call_tool(name, {})
                except ToolError as exc:
                    outcomes[name] = str(exc)
                else:
                    outcomes[name] = "not rejected"

    assert app_only, "the server lists no app-only tool: nothing was checked"
    assert outcomes == dict.fromkeys(app_only, _AUTH_FAILED)
    assert orchestrator.mock_calls == []
