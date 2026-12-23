"""Tests for lore.adapter._identity: the id a token resolves to, the
middleware that resolves it per tool call, and the tool-side read of it."""

from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from mcp.types import TextResourceContents

from lore.adapter._identity import OracleIdentityMiddleware, oracle_id_for, require_oracle_id
from lore.adapter._server import create_server
from lore.config import LoreSettings
from lore.domain import LOCAL_ORACLE
from lore.orchestrator import Orchestrator
from tests.adapter.conftest import AUTH_FAILED, ISS, call_tool, noop_system


def _ctx_with_state(state: dict[str, object]) -> MagicMock:
    ctx = MagicMock()
    ctx.get_state = AsyncMock(side_effect=state.get)
    return ctx


def test_oracle_id_is_the_pinned_uuid5_of_issuer_and_subject() -> None:
    """The vector is the identity forever: a change here re-keys every oracle.

    uuid5(uuid5(NAMESPACE_URL, iss), sub), checked against a hand-rolled
    SHA-1 construction (RFC 9562 section 5.5).
    """
    assert oracle_id_for(iss=ISS, sub="oracle-42") == "e2b141d8-88cd-5064-83cd-eedcf6813813"


def test_same_subject_under_two_issuers_is_two_oracles() -> None:
    """OIDC promises ``sub`` unique per issuer only."""
    assert oracle_id_for(iss=ISS, sub="oracle-42") != oracle_id_for(
        iss="https://other.example.com", sub="oracle-42"
    )


def test_issuer_is_compared_as_an_exact_string() -> None:
    """No normalization: a trailing slash is a different issuer, as in OIDC."""
    assert oracle_id_for(iss=ISS, sub="oracle-42") != oracle_id_for(
        iss="https://idp.example.com/", sub="oracle-42"
    )


async def test_require_oracle_id_returns_the_identity_in_request_state() -> None:
    ctx = _ctx_with_state({"oracle_id": "oracle-42"})

    assert await require_oracle_id(ctx) == "oracle-42"


async def test_require_oracle_id_missing_state_is_an_internal_error() -> None:
    """No identity in state means the middleware is not registered: a lore
    bug, so it raises a plain ``RuntimeError`` for fastmcp's masked arm, never
    a client-facing ``ToolError``."""
    ctx = _ctx_with_state({})

    with pytest.raises(RuntimeError, match="oracle identity missing from request state"):
        await require_oracle_id(ctx)


async def test_require_oracle_id_rejects_a_non_string_identity() -> None:
    ctx = _ctx_with_state({"oracle_id": 42})

    with pytest.raises(RuntimeError, match="oracle identity missing from request state"):
        await require_oracle_id(ctx)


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


async def test_token_issuer_and_subject_become_oracle_id() -> None:
    context = _context()
    call_next = AsyncMock(return_value="downstream result")
    with patch(
        "lore.adapter._identity.get_access_token",
        return_value=_token({"iss": ISS, "sub": "oracle-42"}),
    ):
        result = await OracleIdentityMiddleware().on_call_tool(context, call_next)
    context.fastmcp_context.set_state.assert_awaited_once_with(
        "oracle_id", "e2b141d8-88cd-5064-83cd-eedcf6813813", serializable=False
    )
    call_next.assert_awaited_once_with(context)
    assert result == "downstream result"


async def test_no_token_falls_back_to_local_oracle() -> None:
    """Unauthenticated (stdio mode) resolves to the trusted local synthetic."""
    context = _context()
    call_next = AsyncMock()
    with patch("lore.adapter._identity.get_access_token", return_value=None):
        await OracleIdentityMiddleware().on_call_tool(context, call_next)
    context.fastmcp_context.set_state.assert_awaited_once_with(
        "oracle_id", LOCAL_ORACLE, serializable=False
    )
    call_next.assert_awaited_once_with(context)


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"iss": ISS}, id="missing-sub"),
        pytest.param({"iss": ISS, "sub": 12345}, id="non-string-sub"),
        pytest.param({"iss": ISS, "sub": ""}, id="empty-sub"),
        pytest.param({"sub": "oracle-42"}, id="missing-iss"),
        pytest.param({"iss": 12345, "sub": "oracle-42"}, id="non-string-iss"),
        pytest.param({"iss": "", "sub": "oracle-42"}, id="empty-iss"),
    ],
)
async def test_unusable_claim_rejected_with_constant_message(claims: dict[str, object]) -> None:
    """Every rejection carries one constant message: nothing token-derived
    can leak through its shape. The tool is never reached."""
    context = _context()
    call_next = AsyncMock()
    with (
        patch("lore.adapter._identity.get_access_token", return_value=_token(claims)),
        pytest.raises(ToolError) as exc_info,
    ):
        await OracleIdentityMiddleware().on_call_tool(context, call_next)
    assert str(exc_info.value) == AUTH_FAILED
    call_next.assert_not_awaited()
    context.fastmcp_context.set_state.assert_not_awaited()


@pytest.mark.parametrize("sub", ["_local", "_transfer"])
async def test_synthetic_named_sub_resolves_outside_the_synthetic_namespace(sub: str) -> None:
    """A UUID never starts with ``_``: no IdP-chosen name can reach the
    unauthenticated local oracle or the full-credibility transfer oracle."""
    context = _context()
    call_next = AsyncMock()
    with patch(
        "lore.adapter._identity.get_access_token",
        return_value=_token({"iss": ISS, "sub": sub}),
    ):
        await OracleIdentityMiddleware().on_call_tool(context, call_next)
    [stash] = context.fastmcp_context.set_state.await_args_list
    assert not stash.args[1].startswith("_")
    call_next.assert_awaited_once_with(context)


@pytest.mark.parametrize(
    ("claims", "defects"),
    [
        pytest.param({"sub": "oracle@example.com"}, {"iss": "missing"}, id="missing-iss"),
        pytest.param({"iss": ISS, "sub": ""}, {"sub": "empty"}, id="empty-sub"),
        pytest.param({"iss": ISS, "sub": 12345}, {"sub": "int"}, id="non-string-sub"),
        pytest.param({}, {"iss": "missing", "sub": "missing"}, id="both-missing"),
    ],
)
async def test_rejection_logs_what_is_wrong_with_a_claim_and_never_its_value(
    claims: dict[str, object], defects: dict[str, str]
) -> None:
    """A rejection raised here propagates before fastmcp's log arms fire, so
    the middleware's own warning is the only server-side trace of the probe.
    The wire stays constant; the diagnostic lives in the log, and it names
    the defect only: any ``sub``, usable or not, is the IdP's name for
    someone."""
    context = _context()
    context.message.name = "consult"
    call_next = AsyncMock()
    with (
        patch("lore.adapter._identity.get_access_token", return_value=_token(claims)),
        structlog.testing.capture_logs() as cap,
        pytest.raises(ToolError),
    ):
        await OracleIdentityMiddleware().on_call_tool(context, call_next)
    rejections = [e for e in cap if e["event"] == "auth.rejected"]
    assert rejections == [
        {"event": "auth.rejected", "log_level": "warning", "tool": "consult", **defects}
    ]


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"sub": "oracle-42"}, id="missing-iss"),
        pytest.param({"iss": ISS}, id="missing-sub"),
    ],
)
async def test_app_tool_call_with_unusable_claims_is_rejected(
    settings: LoreSettings, claims: dict[str, object]
) -> None:
    """The observatory UI calls app-only tools directly, so a real dispatch of
    each must pass the same identity gate as ``consult``.

    The tools come from the server's own list: whichever backend tools exist
    are covered, none by name.
    """
    orchestrator = AsyncMock(spec=Orchestrator)
    server = create_server(settings=settings, system=partial(noop_system, orchestrator))
    outcomes: dict[str, str] = {}

    async with Client(server) as client:
        app_only = [
            tool.name
            for tool in await client.list_tools()
            if (tool.meta or {}).get("ui", {}).get("visibility") == ["app"]
        ]
        with patch("lore.adapter._identity.get_access_token", return_value=_token(claims)):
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
    assert outcomes == dict.fromkeys(app_only, AUTH_FAILED)
    assert orchestrator.mock_calls == []


async def test_tool_uses_default_oracle_id_without_auth(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """Without an access token (stdio mode), oracle_id is the synthetic ``_local``."""
    await call_tool(wired_server, "consult", {"question": "who am I?"})
    call_args = mock_orchestrator.consult.call_args
    oracle_id = call_args.kwargs["oracle_id"]
    assert oracle_id == "_local"


async def test_tool_extracts_oracle_id_from_access_token(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """When an access token is present, oracle_id is the UUIDv5 of its
    'iss' and 'sub' claims."""
    fake_token = MagicMock()
    fake_token.claims = {"iss": ISS, "sub": "oracle-42"}
    with patch("lore.adapter._identity.get_access_token", return_value=fake_token):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
    call_args = mock_orchestrator.consult.call_args
    oracle_id = call_args.kwargs["oracle_id"]
    assert oracle_id == "e2b141d8-88cd-5064-83cd-eedcf6813813"


async def test_oracle_identity_does_not_outlive_its_tool_call(
    wired_server: FastMCP[Orchestrator],
) -> None:
    """The identity stash is request-scoped: a later request in the same
    session must not see the previous call's identity. The probe is a
    resource read, which no tool middleware guards. fastmcp's session-store
    default (24h TTL) would leak the identity here; this pins the
    ``serializable=False`` scoping contract across fastmcp upgrades.

    The client is pinned to the legacy handshake: only there does one
    session id span requests. On the 2026-07-28 protocol every request gets
    its own, and this test would pass with the scoping removed.
    """

    async def probe_oracle_id() -> str:
        return repr(await get_context().get_state("oracle_id"))

    wired_server.resource("state://oracle-id")(probe_oracle_id)

    fake_token = MagicMock()
    fake_token.claims = {"iss": ISS, "sub": "oracle-42"}
    async with Client(wired_server, mode="legacy") as client:
        with patch("lore.adapter._identity.get_access_token", return_value=fake_token):
            await client.call_tool("consult", {"question": "who am I?"})
        contents = await client.read_resource("state://oracle-id")

    assert isinstance(contents, list)
    [content] = contents
    assert isinstance(content, TextResourceContents)
    assert content.text == "None"


async def test_consult_auth_failure_is_constant_message(
    wired_server: FastMCP[Orchestrator],
) -> None:
    """A token without usable ``iss`` and ``sub`` fails with one constant message.

    The wire message is a constant, so nothing token-derived can leak
    through its shape.
    """
    fake_token = MagicMock()
    fake_token.claims = {"aud": "some-audience"}
    with (
        patch("lore.adapter._identity.get_access_token", return_value=fake_token),
        pytest.raises(ToolError) as exc_info,
    ):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
    assert str(exc_info.value) == AUTH_FAILED


async def test_token_with_non_string_sub_claim_raises_tool_error(
    wired_server: FastMCP[Orchestrator],
) -> None:
    """The second trigger of the type-boundary check (the first, a missing
    ``sub``, is pinned by ``test_consult_auth_failure_is_constant_message``).
    """
    fake_token = MagicMock()
    fake_token.claims = {"iss": ISS, "sub": 12345}
    with (
        patch("lore.adapter._identity.get_access_token", return_value=fake_token),
        pytest.raises(ToolError, match="authentication failed"),
    ):
        await call_tool(wired_server, "consult", {"question": "who am I?"})


@pytest.mark.parametrize("sub", ["_local", "_transfer"])
async def test_synthetic_named_sub_never_reaches_a_synthetic_oracle(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock, sub: str
) -> None:
    """An IdP-issued ``_*`` sub reaches the orchestrator as a UUID.

    The synthetic namespace is reserved: a token's ``_local`` must not merge
    with the unauthenticated local oracle, and ``_transfer`` must not write
    full-credibility attestations. No UUID starts with ``_``, so the derived
    id closes both; the Recorder's ``_transfer`` guard stays as
    defense-in-depth.
    """
    fake_token = MagicMock()
    fake_token.claims = {"iss": ISS, "sub": sub}
    with patch("lore.adapter._identity.get_access_token", return_value=fake_token):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
    oracle_id = mock_orchestrator.consult.call_args.kwargs["oracle_id"]
    assert not oracle_id.startswith("_")


async def test_empty_sub_rejected(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """An empty ``sub`` is refused with the same constant message, never a
    masked 500 downstream."""
    fake_token = MagicMock()
    fake_token.claims = {"iss": ISS, "sub": ""}
    with (
        patch("lore.adapter._identity.get_access_token", return_value=fake_token),
        pytest.raises(ToolError) as exc_info,
    ):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
    assert str(exc_info.value) == AUTH_FAILED
    mock_orchestrator.consult.assert_not_called()
