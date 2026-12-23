"""The running system: the lifespan that opens it and the tool-side read of it."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastmcp import Context, FastMCP

from lore.orchestrator import Orchestrator


def system_lifespan(
    system: Callable[[], AbstractAsyncContextManager[Orchestrator]],
) -> Callable[[FastMCP[Orchestrator]], AbstractAsyncContextManager[Orchestrator]]:
    """Wrap the system factory as the server's lifespan.

    Each lifespan cycle opens a fresh system scope and yields its
    orchestrator: the value ``require_orchestrator`` reads back.
    """

    @asynccontextmanager
    async def lifespan(_server: FastMCP[Orchestrator]) -> AsyncGenerator[Orchestrator]:
        async with system() as orchestrator:
            yield orchestrator

    return lifespan


def require_orchestrator(ctx: Context) -> Orchestrator:
    """Return the orchestrator the server's lifespan yielded.

    fastmcp types ``lifespan_context`` as ``dict[str, Any]`` but returns the
    lifespan-yielded value as it is, so narrow honestly at the boundary. A
    miss means no lifespan ran: an internal bug, and the ``RuntimeError``
    takes fastmcp's masked arm.
    """
    orchestrator: object = ctx.lifespan_context
    if not isinstance(orchestrator, Orchestrator):
        msg = "orchestrator missing from lifespan context"
        raise RuntimeError(msg)
    return orchestrator
