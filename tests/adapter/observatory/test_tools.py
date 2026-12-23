"""Observatory tool tests: the ``observe`` entry point and its app-scoped backend.

Four contracts:
- ``observe`` is model-visible, takes no arguments, and opens the claim list
  on the default window for the calling oracle.
- ``_observe_claims`` is a backend tool: the UI calls it, and it declares
  app-only visibility so a host keeps it out of the model's tool list. A host
  that ignores visibility shows the model a description steering it to
  ``observe``.
- ``_observe_claims`` answers for the calling oracle, read from request state,
  and its result is plain JSON the UI can compare against its own state.
- Tool bodies carry no error handling of their own: an unhandled exception
  rides to fastmcp's dispatch, where ``mask_error_details=True`` collapses it
  to the uniform client message and logs the full diagnostic natively.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import date
from functools import partial
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.apps import FastMCPApp
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken

from lore.adapter._contract import ServerContract, load_server_contract
from lore.adapter._identity import OracleIdentityMiddleware
from lore.adapter._observatory import build_observatory
from lore.adapter._server import create_server
from lore.config import LoreSettings
from lore.domain import LOCAL_ORACLE, ClaimList, ClaimRow, ClaimWindow, StorageError
from lore.orchestrator import Orchestrator
from tests.adapter.conftest import ISS, noop_system


def _contract(settings: LoreSettings) -> ServerContract:
    return load_server_contract(settings.prompts.contract)


def _app(settings: LoreSettings) -> FastMCPApp:
    return build_observatory(contract=_contract(settings), settings=settings)


def _row(content: str) -> ClaimRow:
    return ClaimRow(
        id="aaa00001-e29b-41d4-a716-446655440000",
        content=content,
        c_herd=0.5,
        contested=0.25,
        oracle_count=2,
        last_attested=date(2026, 12, 1),
        mine=True,
    )


async def test_observe_tool_is_model_visible(settings: LoreSettings) -> None:
    server: FastMCP[object] = FastMCP("test")
    server.add_provider(_app(settings))

    names = [t.name for t in await server.list_tools()]

    assert "observe" in names


async def test_observe_tool_description_addresses_the_model(settings: LoreSettings) -> None:
    """The Scribe reads a curated when-to-call description, not the docstring."""
    server: FastMCP[object] = FastMCP("test")
    server.add_provider(_app(settings))

    observe = next(t for t in await server.list_tools() if t.name == "observe")

    assert observe.description == _contract(settings).tools.observe.description


def _echoing_orchestrator(*, rows: list[ClaimRow] | None = None) -> AsyncMock:
    """An orchestrator whose claim list echoes the request, as the real one does."""

    async def claims(*, oracle_id: str, since: ClaimWindow, query: str = "") -> ClaimList:
        return ClaimList(since=since, query=query, rows=rows or [], capped=False)

    orchestrator = AsyncMock(spec=Orchestrator)
    orchestrator.claims.side_effect = claims
    return orchestrator


def _claims_server(orchestrator: AsyncMock, *, settings: LoreSettings) -> FastMCP[object]:
    """The observatory on a bare server behind the real identity middleware.

    No auth and no token, so every caller is the local oracle; a token's
    identity is pinned through the composed server at the end of the file.
    """

    @asynccontextmanager
    async def lifespan(_server: FastMCP[object]) -> AsyncGenerator[object]:
        yield orchestrator

    server: FastMCP[object] = FastMCP("test", lifespan=lifespan, mask_error_details=True)
    server.add_provider(_app(settings))
    server.add_middleware(OracleIdentityMiddleware(authenticated=False))
    return server


async def test_observe_opens_on_the_default_window_for_the_calling_oracle(
    settings: LoreSettings,
) -> None:
    """``observe`` takes no arguments: the caller comes from request state, the
    window is the default, and the app opens holding that answer."""
    orchestrator = _echoing_orchestrator(rows=[_row("the tide turns at noon")])

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        result = await client.call_tool("observe", {})

    orchestrator.claims.assert_awaited_once_with(oracle_id=LOCAL_ORACLE, since=ClaimWindow.MONTH)
    opening = ClaimList(
        since=ClaimWindow.MONTH, query="", rows=[_row("the tide turns at noon")], capped=False
    ).model_dump(mode="json")
    assert result.structured_content is not None
    state = result.structured_content["state"]
    assert {key: state[key] for key in opening} == opening


async def test_observe_call_tool_carries_prefab_structured_content(settings: LoreSettings) -> None:
    """End-to-end dispatch: the wire carries the prefab envelope with the
    DataTable and the claim content, ready for a host's renderer iframe."""
    orchestrator = _echoing_orchestrator(rows=[_row("desktop claim")])

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        result = await client.call_tool("observe", {})

    structured = result.structured_content
    assert structured is not None
    assert "$prefab" in structured
    payload = str(structured)
    assert "DataTable" in payload
    assert "desktop claim" in payload


async def test_observe_masks_internal_errors_on_the_wire(settings: LoreSettings) -> None:
    """Dispatch through a masking server scrubs the payload, fastmcp-style.

    ``create_server`` pins ``mask_error_details=True``; this test mirrors that
    posture to pin what a client sees when the orchestrator fails: fastmcp's
    uniform message, never the DSN or the exception class.
    """
    orchestrator = AsyncMock(spec=Orchestrator)
    orchestrator.claims.side_effect = StorageError("dsn=postgresql://user:pass@host/db")

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        with pytest.raises(ToolError) as exc_info:
            await client.call_tool("observe", {})

    payload = str(exc_info.value)
    assert "postgresql://user:pass@host/db" not in payload
    assert "StorageError" not in payload


async def test_claims_tool_declares_app_only_visibility(settings: LoreSettings) -> None:
    tools = await _app(settings)._list_tools()  # pyright: ignore[reportPrivateUsage]
    claims = next(t for t in tools if t.name == "_observe_claims")

    assert claims.meta is not None
    assert claims.meta["ui"]["visibility"] == ["app"]


async def test_claims_tool_description_is_curated_not_the_docstring(settings: LoreSettings) -> None:
    tools = await _app(settings)._list_tools()  # pyright: ignore[reportPrivateUsage]
    claims = next(t for t in tools if t.name == "_observe_claims")

    assert claims.description == _contract(settings).tools.observe_claims.description


async def test_claims_tool_answers_for_the_calling_oracle(settings: LoreSettings) -> None:
    """Identity comes from request state, never from an argument: the tool
    asks for the caller's view of the window and query the UI sent."""
    orchestrator = _echoing_orchestrator()

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        await client.call_tool("_observe_claims", {"since": "week", "query": "tides"})

    orchestrator.claims.assert_awaited_once_with(
        oracle_id=LOCAL_ORACLE, since=ClaimWindow.WEEK, query="tides"
    )


async def test_claims_tool_echoes_the_query_it_answered(settings: LoreSettings) -> None:
    """Verbatim, so the UI can drop an answer whose echo no longer matches its
    own state."""
    orchestrator = _echoing_orchestrator()

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        result = await client.call_tool("_observe_claims", {"since": "day", "query": "Tides "})

    assert result.structured_content is not None
    assert result.structured_content["since"] == "day"
    assert result.structured_content["query"] == "Tides "


async def test_claims_tool_result_is_plain_json_on_the_wire(settings: LoreSettings) -> None:
    """The UI compares ``since`` to a state string and binds ``rows`` to a
    table, so the enum and the date must arrive as JSON strings."""
    orchestrator = _echoing_orchestrator(rows=[_row("the tide turns at noon")])

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        result = await client.call_tool("_observe_claims", {"since": "month"})

    assert result.structured_content == {
        "since": "month",
        "query": "",
        "rows": [
            {
                "id": "aaa00001-e29b-41d4-a716-446655440000",
                "content": "the tide turns at noon",
                "c_herd": 0.5,
                "contested": 0.25,
                "oracle_count": 2,
                "last_attested": "2026-12-01",
                "mine": True,
            }
        ],
        "capped": False,
    }


async def test_claims_tool_rejects_a_query_over_the_question_limit(settings: LoreSettings) -> None:
    """The query is capped like a consult question, before the tool body runs.

    The rejection wording is fastmcp's and echoes the client's own input:
    designed client-fault behavior, deliberately not asserted.
    """
    orchestrator = _echoing_orchestrator()
    at_the_limit = "x" * settings.limits.question

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        await client.call_tool("_observe_claims", {"since": "all", "query": at_the_limit})
        with pytest.raises(ToolError):
            await client.call_tool("_observe_claims", {"since": "all", "query": at_the_limit + "x"})

    orchestrator.claims.assert_awaited_once()


async def test_claims_tool_masks_internal_errors_on_the_wire(settings: LoreSettings) -> None:
    """The backend has no scrub of its own: the server's masking is what the UI sees."""
    orchestrator = AsyncMock(spec=Orchestrator)
    orchestrator.claims.side_effect = StorageError("disk full at /var/lib/postgres")

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        with pytest.raises(ToolError) as exc_info:
            await client.call_tool("_observe_claims", {"since": "month"})

    payload = str(exc_info.value)
    assert "/var/lib/postgres" not in payload
    assert "StorageError" not in payload


async def test_claims_tool_rejects_an_unknown_window(settings: LoreSettings) -> None:
    orchestrator = _echoing_orchestrator()

    async with Client(_claims_server(orchestrator, settings=settings)) as client:
        with pytest.raises(ToolError):
            await client.call_tool("_observe_claims", {"since": "fortnight"})

    orchestrator.claims.assert_not_awaited()


async def test_claims_tool_receives_the_token_identity_through_the_server_stack(
    settings: LoreSettings,
) -> None:
    """App-tool calls pass ``OracleIdentityMiddleware`` like any tool call: on
    the composed server, the id derived from the token's ``iss`` and ``sub``
    is the oracle the list is for."""
    orchestrator = _echoing_orchestrator()
    server = create_server(settings=settings, system=partial(noop_system, orchestrator))
    claims = {"iss": ISS, "sub": "oracle-42"}
    token = AccessToken(token="t", client_id="c", scopes=[], claims=claims)  # noqa: S106 - inert test value

    async with Client(server) as client:
        with patch("lore.adapter._identity.get_access_token", return_value=token):
            await client.call_tool("_observe_claims", {"since": "month"})

    orchestrator.claims.assert_awaited_once_with(
        oracle_id="e2b141d8-88cd-5064-83cd-eedcf6813813", since=ClaimWindow.MONTH, query=""
    )
