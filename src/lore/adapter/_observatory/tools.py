"""Observatory tools: the ``observe`` entry point and the app-scoped backend behind it.

``_observe_claims`` is a backend tool (``visibility=["app"]``): the UI calls it
via CallTool, and a host keeps it out of the model's tool list. Error posture
is fastmcp's own: the server runs with ``mask_error_details=True``, so an
unhandled exception is logged in full natively and reaches the client as the
uniform masked message.

The claim list is the caller's view (it marks their own claims), so ``observe``
and ``_observe_claims`` read the oracle identity from request state. No tool
takes an ``oracle_id`` argument: identity comes from the token only.

Presentation stays out of this file. ``render.py`` owns the prefab app,
keeping the tools thin and orchestrator-facing.
"""

from typing import TYPE_CHECKING, Annotated, cast

from fastmcp import Context
from fastmcp.apps import FastMCPApp
from prefab_ui.app import PrefabApp
from pydantic import Field

from lore.adapter._identity import require_oracle_id
from lore.adapter._observatory.render import render_observatory
from lore.domain import ClaimList, ClaimWindow
from lore.orchestrator import Orchestrator

if TYPE_CHECKING:
    from lore.config import LoreSettings

_APP_NAME = "Observatory"
# Backend tools are named ``_observe_<noun>``: the prefix marks plumbing behind
# ``observe`` for any model whose host lists them despite the visibility.
_CLAIMS_TOOL = "_observe_claims"
_DEFAULT_WINDOW = ClaimWindow.MONTH


def build_observatory(
    *,
    description: str,
    claims_description: str,
    settings: LoreSettings,
) -> FastMCPApp:
    """Build the Observatory app: the ``observe`` entry point over its app-scoped backend.

    ``description`` is the model-facing ``observe`` blurb. ``claims_description``
    covers the backend tool: fastmcp lists app-only tools and leaves the
    filtering to the host, so a model may read it. Both are sourced from the
    MCP contract so all client-facing prose has one home.
    """

    # Closures over the settings. fastmcp route signatures: positional is the
    # library's shape. The query is bounded like a consult question, so its
    # signature carries the configured cap.
    async def claims(
        ctx: Context,
        since: ClaimWindow,
        query: Annotated[str, Field(max_length=settings.limits.question)] = "",
    ) -> ClaimList:
        oracle_id = await require_oracle_id(ctx)
        orchestrator = cast(Orchestrator, ctx.lifespan_context)
        return await orchestrator.claims(oracle_id=oracle_id, since=since, query=query)

    async def observe(ctx: Context) -> PrefabApp:
        """Model-visible entry point: the claim list, opened on the default window.

        Returned unconditionally, the idiomatic ``@app.ui`` shape: UI-capable
        hosts render it; text-only clients see fastmcp's placeholder block.
        """
        oracle_id = await require_oracle_id(ctx)
        orchestrator = cast(Orchestrator, ctx.lifespan_context)
        opening = await orchestrator.claims(oracle_id=oracle_id, since=_DEFAULT_WINDOW)
        return render_observatory(opening, settings=settings, claims_tool=_CLAIMS_TOOL)

    app = FastMCPApp(_APP_NAME)
    app.tool(name=_CLAIMS_TOOL, description=claims_description)(claims)
    app.ui(name="observe", description=description)(observe)
    return app
