"""The tool-side read of the oracle identity."""

from fastmcp import Context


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
