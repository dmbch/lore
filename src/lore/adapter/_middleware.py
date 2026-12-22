"""Oracle identity resolution for every MCP tool call."""

from typing import TypeGuard

import mcp.types as mt
import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from lore.adapter._identity import oracle_id_for
from lore.domain import LOCAL_ORACLE

log = structlog.get_logger(__name__)

# One constant for every rejection: nothing token-derived can leak through
# the message shape.
_AUTH_FAILED = "authentication failed: access token has no usable 'iss' and 'sub' claims"


def _usable(claim: object) -> TypeGuard[str]:
    return isinstance(claim, str) and bool(claim)


class OracleIdentityMiddleware(Middleware):
    """Resolve the calling oracle's identity before any tool body runs.

    A token's ``iss`` and ``sub`` claims become the ``oracle_id``, a UUID
    (see ``oracle_id_for``); no token is the trusted local fallback (stdio
    mode). A missing, mistyped, or empty claim of either is rejected. The
    synthetic namespace (``_*``) needs no guard here: a UUID never starts
    with an underscore, so no IdP-chosen name can reach ``_local`` or
    ``_transfer``. The resolved identity travels to the tool via request
    state.
    """

    # Library-imposed hook signature: positional context and call_next.
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        token = get_access_token()
        if token is None:
            oracle_id = LOCAL_ORACLE
        else:
            iss, sub = token.claims.get("iss"), token.claims.get("sub")
            if not (_usable(iss) and _usable(sub)):
                # A raise here propagates before fastmcp's log arms, so this
                # warning is the only server-side record of the rejection.
                # The wire carries the constant; the log keeps the diagnostic:
                # the unusable claims only, since a usable sub may be an email.
                unusable = {
                    name: repr(claim)
                    for name, claim in (("iss", iss), ("sub", sub))
                    if not _usable(claim)
                }
                log.warning("auth.rejected", tool=context.message.name, **unusable)
                raise ToolError(_AUTH_FAILED)
            oracle_id = oracle_id_for(iss=iss, sub=sub)
        # fastmcp types fastmcp_context as Context | None. With no Context
        # there is nowhere to stash; proceed and let the tool-side narrow
        # fail as a masked internal error.
        if context.fastmcp_context is not None:
            # serializable=False is fastmcp's request-scoped channel: the
            # middleware and tool contexts share the in-memory request dict.
            # The default would write the session store (24h TTL), where a
            # stale identity could outlive its call.
            await context.fastmcp_context.set_state("oracle_id", oracle_id, serializable=False)
        return await call_next(context)
