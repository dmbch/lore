"""The oracle identity: derived from a token, resolved per tool call, read by tools."""

import uuid
from typing import TypeGuard

import mcp.types as mt
import structlog
from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from lore.domain import LOCAL_ORACLE

log = structlog.get_logger(__name__)

# One constant per refusal: nothing token-derived can leak through the
# message shape.
_AUTH_FAILED = "authentication failed: access token has no usable 'iss' and 'sub' claims"
_UNAUTHENTICATED = "authentication failed: no access token"
_NO_CONTEXT = "internal error: no request context"

# The request-state key the middleware writes and the tools read.
_STATE_KEY = "oracle_id"


def oracle_id_for(*, iss: str, sub: str) -> str:
    """Name the oracle by a UUIDv5 of issuer and subject.

    OIDC promises ``sub`` unique per issuer only, so the issuer is the
    namespace. ``iss`` enters verbatim: OIDC compares issuers as exact
    strings, and any normalization here would re-key every oracle. The id
    is a pseudonym, not a secret: whoever holds the issuer and the subject
    can recompute it.
    """
    return str(uuid.uuid5(uuid.uuid5(uuid.NAMESPACE_URL, iss), sub))


def _usable(claim: object) -> TypeGuard[str]:
    return isinstance(claim, str) and bool(claim)


def _defect(unusable_claim: object) -> str:
    """Say what is wrong with an unusable claim without quoting it."""
    if unusable_claim is None:
        return "missing"
    if isinstance(unusable_claim, str):
        return "empty"
    return type(unusable_claim).__name__


class OracleIdentityMiddleware(Middleware):
    """Resolve the calling oracle's identity before any tool body runs.

    A token's ``iss`` and ``sub`` claims become the ``oracle_id``, a UUID
    (see ``oracle_id_for``). No token is the trusted local oracle only on a
    server that runs without auth (stdio, or HTTP behind an authenticating
    proxy); on an authenticated server it is refused. The synthetic namespace
    (``_*``) needs no guard here: a UUID never starts with an underscore, so
    no IdP-chosen name can reach ``_local`` or ``_transfer``. The resolved
    identity travels to the tool via request state.

    Every refusal is a ``ToolError`` with a constant message and its own log
    line. fastmcp masks exceptions raised in tool bodies, not in middleware:
    on the legacy handshake any other exception reaches the client as its
    text, and fastmcp's log arms fire for neither.
    """

    def __init__(self, *, authenticated: bool) -> None:
        self._authenticated = authenticated

    # Library-imposed hook signature: positional context and call_next.
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool = context.message.name
        # fastmcp types fastmcp_context as Context | None. With no Context
        # there is nowhere to stash the identity.
        if context.fastmcp_context is None:
            log.error("identity.no_context", tool=tool)
            raise ToolError(_NO_CONTEXT)
        oracle_id = self._resolve(get_access_token(), tool=tool)
        # serializable=False is fastmcp's request-scoped channel: the
        # middleware and tool contexts share the in-memory request dict.
        # The default would write the session store (24h TTL), where a
        # stale identity could outlive its call.
        await context.fastmcp_context.set_state(_STATE_KEY, oracle_id, serializable=False)
        return await call_next(context)

    def _resolve(self, token: AccessToken | None, *, tool: str) -> str:
        if token is None:
            if self._authenticated:
                # fastmcp's HTTP auth turns a tokenless request away first.
                # If one gets past it, _local must not be the answer: that
                # would fail open into the ledger.
                log.warning("auth.rejected", tool=tool, token="missing")  # noqa: S106 - a defect word, not a credential
                raise ToolError(_UNAUTHENTICATED)
            return LOCAL_ORACLE
        iss, sub = token.claims.get("iss"), token.claims.get("sub")
        if not (_usable(iss) and _usable(sub)):
            # The log names what is wrong with each unusable claim, never a
            # value: any sub is the IdP's name for someone.
            defects = {
                name: _defect(claim)
                for name, claim in (("iss", iss), ("sub", sub))
                if not _usable(claim)
            }
            log.warning("auth.rejected", tool=tool, **defects)
            raise ToolError(_AUTH_FAILED)
        return oracle_id_for(iss=iss, sub=sub)


async def require_oracle_id(ctx: Context) -> str:
    """Return the calling oracle's identity, stashed by ``OracleIdentityMiddleware``.

    ``get_state`` is library-typed ``Any``, so narrow honestly at the
    boundary. It reads request state first and falls back to the session
    store, which nothing writes this key to. A miss means the middleware is
    not registered: an internal bug, and the ``RuntimeError``, raised in a
    tool body, takes fastmcp's masked arm.
    """
    oracle_id = await ctx.get_state(_STATE_KEY)
    if not isinstance(oracle_id, str):
        msg = "oracle identity missing from request state"
        raise RuntimeError(msg)
    return oracle_id
