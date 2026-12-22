"""Observatory tools: the app-scoped backends behind the ``observe`` entry point.

``_observe_frontier`` and ``_observe_claims`` are backend tools
(``visibility=["app"]``): the UI calls them via CallTool, and a host keeps them
out of the model's tool list. Error posture is fastmcp's own: the server runs
with ``mask_error_details=True``, so an unhandled exception is logged in full
natively and reaches the client as the uniform masked message.

The claim list is the caller's view (it marks their own claims), so
``_observe_claims`` reads the oracle identity from request state. No tool takes
an ``oracle_id`` argument: identity comes from the token only.

Presentation stays out of this file. ``render.py`` owns the prefab Component,
keeping the tool thin and orchestrator-facing.
"""

from typing import TYPE_CHECKING, Annotated, cast

from fastmcp import Context
from fastmcp.apps import FastMCPApp
from prefab_ui.components.base import Component
from pydantic import Field

from lore.adapter._identity import require_oracle_id
from lore.adapter._observatory.render import render_frontier
from lore.domain import ClaimList, ClaimWindow, FrontierEntry
from lore.orchestrator import Orchestrator

if TYPE_CHECKING:
    from lore.config import LoreSettings

_APP_NAME = "Observatory"
# Backend tools are named ``_observe_<noun>``: the prefix marks plumbing behind
# ``observe`` for any model whose host lists them despite the visibility.
_FRONTIER_TOOL = "_observe_frontier"
_CLAIMS_TOOL = "_observe_claims"


async def _frontier(ctx: Context) -> list[FrontierEntry]:
    """Return the current uncertainty frontier. App-scoped: the UI calls this."""
    orchestrator = cast(Orchestrator, ctx.lifespan_context)
    return await orchestrator.frontier()


async def _observe(ctx: Context) -> Component:
    """Model-visible entry point: the frontier as a prefab DataTable.

    Returned unconditionally, the idiomatic ``@app.ui`` shape: UI-capable
    hosts render it; text-only clients see fastmcp's placeholder block.
    """
    entries = await _frontier(ctx)
    return render_frontier(entries)


def build_observatory(
    *,
    description: str,
    frontier_description: str,
    claims_description: str,
    settings: LoreSettings,
) -> FastMCPApp:
    """Build the Observatory app: the ``observe`` entry point over app-scoped tools.

    ``description`` is the model-facing ``observe`` blurb. ``frontier_description``
    and ``claims_description`` cover the backend tools: fastmcp lists app-only
    tools and leaves the filtering to the host, so a model may read them. All
    three are sourced from the MCP contract so all client-facing prose has one
    home.
    """

    # A closure, so the signature can carry the configured cap: the query is
    # bounded like a consult question. fastmcp route signature: positional is
    # the library's shape.
    async def claims(
        ctx: Context,
        since: ClaimWindow,
        query: Annotated[str, Field(max_length=settings.limits.question)] = "",
    ) -> ClaimList:
        oracle_id = await require_oracle_id(ctx)
        orchestrator = cast(Orchestrator, ctx.lifespan_context)
        return await orchestrator.claims(oracle_id=oracle_id, since=since, query=query)

    app = FastMCPApp(_APP_NAME)
    app.tool(name=_FRONTIER_TOOL, description=frontier_description)(_frontier)
    app.tool(name=_CLAIMS_TOOL, description=claims_description)(claims)
    app.ui(name="observe", description=description)(_observe)
    return app
