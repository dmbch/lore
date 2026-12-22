"""The oracle identity: the id a token resolves to, and the tool-side read of it."""

import uuid

from fastmcp import Context


def oracle_id_for(*, iss: str, sub: str) -> str:
    """Name the oracle by a UUIDv5 of issuer and subject.

    OIDC promises ``sub`` unique per issuer only, so the issuer is the
    namespace. ``iss`` enters verbatim: OIDC compares issuers as exact
    strings, and any normalization here would re-key every oracle. The id
    is a pseudonym, not a secret: whoever holds the issuer and the subject
    can recompute it.
    """
    return str(uuid.uuid5(uuid.uuid5(uuid.NAMESPACE_URL, iss), sub))


async def require_oracle_id(ctx: Context) -> str:
    """Return the calling oracle's identity from request state.

    Stashed by ``OracleIdentityMiddleware`` on every tool call. ``get_state``
    is library-typed ``Any``, so narrow honestly at the boundary. A miss means
    the middleware is not registered: an internal bug, and the
    ``RuntimeError`` takes fastmcp's masked arm.
    """
    oracle_id = await ctx.get_state("oracle_id")
    if not isinstance(oracle_id, str):
        msg = "oracle identity missing from request state"
        raise RuntimeError(msg)
    return oracle_id
