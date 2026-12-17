"""Observatory tools: the app-scoped backend behind the ``observe`` entry point.

``_observe_frontier`` is a backend tool (``visibility=["app"]``): the UI calls it via
CallTool, and a host keeps it out of the model's tool list. Error posture is
fastmcp's own: the server runs with ``mask_error_details=True``, so an
unhandled exception is logged in full natively and reaches the client as the
uniform masked message. No auth reads here: a read path consumes no oracle
identity.

Presentation stays out of this file. ``render.py`` owns the prefab Component,
keeping the tool thin and orchestrator-facing.
"""

from typing import cast

from fastmcp import Context
from fastmcp.apps import FastMCPApp
from prefab_ui.components.base import Component

from lore.adapter._observatory.render import render_frontier
from lore.domain import FrontierEntry
from lore.orchestrator import Orchestrator

_APP_NAME = "Observatory"
# Backend tools are named ``_observe_<noun>``: the prefix marks plumbing behind
# ``observe`` for any model whose host lists them despite the visibility.
_FRONTIER_TOOL = "_observe_frontier"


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


def build_observatory(*, description: str, frontier_description: str) -> FastMCPApp:
    """Build the Observatory app: the ``observe`` entry point over app-scoped tools.

    ``description`` is the model-facing ``observe`` blurb. ``frontier_description``
    covers the backend tool: fastmcp lists app-only tools and leaves the
    filtering to the host, so a model may read it. Both are sourced from the
    MCP contract so all client-facing prose has one home.
    """
    app = FastMCPApp(_APP_NAME)
    app.tool(name=_FRONTIER_TOOL, description=frontier_description)(_frontier)
    app.ui(name="observe", description=description)(_observe)
    return app
