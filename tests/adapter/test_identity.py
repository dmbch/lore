"""Tests for lore.adapter._identity: the id a token resolves to, the
middleware that resolves it per tool call, and the tool-side read of it."""

from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import mcp.types as mt
import pytest
import structlog
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools import ToolResult
from fastmcp.utilities.tests import asgi_server
from key_value.aio.stores.memory import MemoryStore
from mcp.types import TextResourceContents

from lore.adapter._identity import OracleIdentityMiddleware, oracle_id_for, require_oracle_id
from lore.adapter._server import create_server
from lore.config import LoreSettings
from lore.orchestrator import Orchestrator
from tests.adapter.conftest import (
    AUTH_FAILED,
    ISS,
    call_tool,
    noop_system,
    offline_discovery,
    with_oidc,
)

ORACLE_42 = "e2b141d8-88cd-5064-83cd-eedcf6813813"
UNAUTHENTICATED = "authentication failed: no access token"
NO_CONTEXT = "internal error: no request context"


def _token(claims: dict[str, object]) -> AccessToken:
    return AccessToken(token="t", client_id="c", scopes=[], claims=claims)  # noqa: S106 - inert test value


def test_oracle_id_is_the_pinned_uuid5_of_issuer_and_subject() -> None:
    """The vector is the identity forever: a change here re-keys every oracle.

    uuid5(uuid5(NAMESPACE_URL, iss), sub), checked against a hand-rolled
    SHA-1 construction (RFC 9562 section 5.5).
    """
    assert oracle_id_for(iss=ISS, sub="oracle-42") == ORACLE_42


def test_same_subject_under_two_issuers_is_two_oracles() -> None:
    """OIDC promises ``sub`` unique per issuer only."""
    assert oracle_id_for(iss=ISS, sub="oracle-42") != oracle_id_for(
        iss="https://other.example.com", sub="oracle-42"
    )


def test_issuer_enters_the_id_verbatim() -> None:
    """No normalization: a trailing slash is a different issuer, as in OIDC."""
    assert oracle_id_for(iss=ISS, sub="oracle-42") != oracle_id_for(
        iss="https://idp.example.com/", sub="oracle-42"
    )


async def test_require_oracle_id_rejects_a_non_string_identity() -> None:
    """The middleware only ever stashes a string; a miss here is a lore bug
    and takes fastmcp's masked arm. The missing-state case is pinned through
    the wire in ``test_consult.py``."""
    ctx = MagicMock()
    ctx.get_state = AsyncMock(return_value=42)

    with pytest.raises(RuntimeError, match="oracle identity missing from request state"):
        await require_oracle_id(ctx)


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"aud": "some-audience"}, id="neither-iss-nor-sub"),
        pytest.param({"iss": ISS}, id="missing-sub"),
        pytest.param({"iss": ISS, "sub": 12345}, id="non-string-sub"),
        pytest.param({"iss": ISS, "sub": ""}, id="empty-sub"),
        pytest.param({"sub": "oracle-42"}, id="missing-iss"),
        pytest.param({"iss": 12345, "sub": "oracle-42"}, id="non-string-iss"),
        pytest.param({"iss": "", "sub": "oracle-42"}, id="empty-iss"),
    ],
)
async def test_consult_with_unusable_claim_fails_with_constant_message(
    wired_server: FastMCP[Orchestrator],
    mock_orchestrator: AsyncMock,
    claims: dict[str, object],
) -> None:
    """Every rejection carries one constant message: nothing token-derived
    can leak through its shape. The orchestrator is never reached."""
    with (
        patch("lore.adapter._identity.get_access_token", return_value=_token(claims)),
        pytest.raises(ToolError) as exc_info,
    ):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
    assert str(exc_info.value) == AUTH_FAILED
    mock_orchestrator.consult.assert_not_called()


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
    wired_server: FastMCP[Orchestrator], claims: dict[str, object], defects: dict[str, str]
) -> None:
    """A rejection raised in the middleware propagates before fastmcp's log
    arms fire, so its own warning is the only server-side trace of the probe.
    The wire stays constant; the diagnostic lives in the log, and it names
    the defect only: any ``sub``, usable or not, is the IdP's name for
    someone."""
    with (
        patch("lore.adapter._identity.get_access_token", return_value=_token(claims)),
        structlog.testing.capture_logs() as cap,
        pytest.raises(ToolError),
    ):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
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
async def test_every_tool_call_with_unusable_claims_is_rejected(
    settings: LoreSettings, claims: dict[str, object]
) -> None:
    """Every tool passes the same identity gate, the app-only ones the
    observatory UI calls directly included.

    The tools come from the server's own list: whichever exist are covered,
    none by name.
    """
    orchestrator = AsyncMock(spec=Orchestrator)
    server = create_server(settings=settings, system=partial(noop_system, orchestrator))
    outcomes: dict[str, str] = {}

    async with Client(server) as client:
        tools = await client.list_tools()
        names = [tool.name for tool in tools]
        app_only = [
            tool.name
            for tool in tools
            if (tool.meta or {}).get("ui", {}).get("visibility") == ["app"]
        ]
        with patch("lore.adapter._identity.get_access_token", return_value=_token(claims)):
            for name in names:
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

    assert app_only, "the server lists no app-only tool: the UI's backend went unchecked"
    assert outcomes == dict.fromkeys(names, AUTH_FAILED)
    assert orchestrator.mock_calls == []


async def test_tool_uses_default_oracle_id_without_auth(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """Without an access token (stdio mode), oracle_id is the synthetic ``_local``."""
    await call_tool(wired_server, "consult", {"question": "who am I?"})
    assert mock_orchestrator.consult.call_args.kwargs["oracle_id"] == "_local"


async def test_tool_extracts_oracle_id_from_access_token(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """When an access token is present, oracle_id is the UUIDv5 of its
    'iss' and 'sub' claims."""
    token = _token({"iss": ISS, "sub": "oracle-42"})
    with patch("lore.adapter._identity.get_access_token", return_value=token):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
    assert mock_orchestrator.consult.call_args.kwargs["oracle_id"] == ORACLE_42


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
        try:
            return await require_oracle_id(get_context())
        except RuntimeError:
            return "no identity"

    wired_server.resource("state://oracle-id")(probe_oracle_id)

    token = _token({"iss": ISS, "sub": "oracle-42"})
    async with Client(wired_server, mode="legacy") as client:
        with patch("lore.adapter._identity.get_access_token", return_value=token):
            await client.call_tool("consult", {"question": "who am I?"})
        contents = await client.read_resource("state://oracle-id")

    assert isinstance(contents, list)
    [content] = contents
    assert isinstance(content, TextResourceContents)
    assert content.text == "no identity"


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
    token = _token({"iss": ISS, "sub": sub})
    with patch("lore.adapter._identity.get_access_token", return_value=token):
        await call_tool(wired_server, "consult", {"question": "who am I?"})
    oracle_id = mock_orchestrator.consult.call_args.kwargs["oracle_id"]
    assert oracle_id == oracle_id_for(iss=ISS, sub=sub)
    assert not oracle_id.startswith("_")


@pytest.fixture()
def oidc_server(settings: LoreSettings, mock_orchestrator: AsyncMock) -> FastMCP[Orchestrator]:
    """A server with OIDC configured, its proxy built offline."""
    with offline_discovery():
        return create_server(
            settings=with_oidc(settings),
            system=partial(noop_system, mock_orchestrator),
            storage=MemoryStore(),
        )


async def test_tokenless_call_on_an_oidc_server_is_refused(
    oidc_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """With OIDC on, no token is not the local oracle: ``_local`` belongs to
    servers that run without auth. fastmcp's HTTP auth turns a tokenless
    request away before the middleware; the in-memory transport has no such
    gate, so it stands in for any path that gets past it."""
    with pytest.raises(ToolError) as exc_info:
        await call_tool(oidc_server, "consult", {"question": "who am I?"})
    assert str(exc_info.value) == UNAUTHENTICATED
    mock_orchestrator.consult.assert_not_called()


async def test_tokenless_rejection_on_an_oidc_server_is_logged(
    oidc_server: FastMCP[Orchestrator],
) -> None:
    with structlog.testing.capture_logs() as cap, pytest.raises(ToolError):
        await call_tool(oidc_server, "consult", {"question": "who am I?"})
    assert [e for e in cap if e["event"] == "auth.rejected"] == [
        {"event": "auth.rejected", "log_level": "warning", "tool": "consult", "token": "missing"}
    ]


async def test_tool_call_without_a_request_context_is_refused() -> None:
    """fastmcp types the middleware's ``Context`` as optional. With none there
    is nowhere to stash the identity, so the call stops at the gate with a
    constant message. Real objects throughout: no server produces this state,
    so the middleware is called directly."""
    reached: list[MiddlewareContext[mt.CallToolRequestParams]] = []

    async def call_next(context: MiddlewareContext[mt.CallToolRequestParams]) -> ToolResult:
        reached.append(context)
        return ToolResult(content=[])

    context = MiddlewareContext(message=mt.CallToolRequestParams(name="consult"))

    with pytest.raises(ToolError) as exc_info:
        await OracleIdentityMiddleware(authenticated=False).on_call_tool(context, call_next)
    assert str(exc_info.value) == NO_CONTEXT
    assert reached == []


@pytest.fixture(scope="module")
def idp_key() -> RSAKeyPair:
    """One signing key for the module: RSA generation is the slow part."""
    return RSAKeyPair.generate()


async def test_signed_bearer_token_over_http_resolves_to_the_pinned_oracle_id(
    settings: LoreSettings, mock_orchestrator: AsyncMock, idp_key: RSAKeyPair
) -> None:
    """The real stack, in-process: a signed bearer token goes through fastmcp's
    HTTP auth and ``JWTVerifier``, the real ``get_access_token()`` hands its
    claims to the middleware, and the orchestrator receives the pinned id.
    Only the auth provider is substituted: ``JWTVerifier`` stands in for the
    OIDC proxy, so the proxy's own token swap is not covered here. A fastmcp
    release that stops passing ``iss`` or ``sub`` through ``claims`` would
    lock every oracle out; this is the canary.
    """
    verifier = JWTVerifier(public_key=idp_key.public_key, issuer=ISS)
    with patch("lore.adapter._server.build_auth", return_value=verifier):
        server = create_server(settings=settings, system=partial(noop_system, mock_orchestrator))
    bearer = idp_key.create_token(issuer=ISS, subject="oracle-42")

    async with asgi_server(server) as running:
        transport = running.transport(headers={"Authorization": f"Bearer {bearer}"})
        async with Client(transport) as client:
            await client.call_tool("consult", {"question": "who am I?"})

    assert mock_orchestrator.consult.call_args.kwargs["oracle_id"] == ORACLE_42


async def test_fastmcp_verifier_refuses_a_token_from_another_issuer(idp_key: RSAKeyPair) -> None:
    """Pins a fastmcp behavior Lore relies on, not Lore code: the middleware
    trusts ``iss`` because the verifier has matched it, exactly, before any
    token reaches it. A trailing slash is another issuer."""
    verifier = JWTVerifier(public_key=idp_key.public_key, issuer=ISS)

    assert await verifier.verify_token(idp_key.create_token(issuer=ISS + "/")) is None
