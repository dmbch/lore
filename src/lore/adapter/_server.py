"""The FastMCP server, assembled from the adapter's parts.

Assembly only: auth, tools, prompt, probes and identity each live in their own
module and are wired here.
"""

import importlib.resources
from base64 import b64encode
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING

from fastmcp import FastMCP
from mcp.types import Icon

from lore.adapter._auth import build_auth
from lore.adapter._consult import register_consult_prompt, register_consult_tool
from lore.adapter._contract import load_server_contract
from lore.adapter._health import register_healthchecks
from lore.adapter._identity import OracleIdentityMiddleware
from lore.adapter._observatory import build_observatory
from lore.orchestrator import Orchestrator

if TYPE_CHECKING:
    from key_value.aio.protocols.key_value import AsyncKeyValue

    from lore.config import LoreSettings


def _bundled_logo() -> str:
    """Encode the bundled Lore logo as a data URI for the OIDC consent screen."""
    data = importlib.resources.files("lore.adapter.assets").joinpath("logo.png").read_bytes()
    return "data:image/png;base64," + b64encode(data).decode("ascii")


def create_server(
    *,
    settings: LoreSettings,
    system: Callable[[], AbstractAsyncContextManager[Orchestrator]],
    health_probe: Callable[[], Awaitable[None]] | None = None,
    storage: AsyncKeyValue | None = None,
) -> FastMCP[Orchestrator]:
    """Build a FastMCP server wired to a Lore system via lifespan.

    ``system`` is a factory, not a CM instance: FastMCP's lifespan is
    ref-counted and re-enterable (the in-memory transport cycles it per
    client session), so each cycle must open a fresh system scope. A
    single-use ``@asynccontextmanager`` product would die on the second
    cycle with ``RuntimeError("generator didn't yield")``.

    ``health_probe`` is the readiness probe the ``/ready`` route awaits.
    The composition root composes it (``repositories.make_probe(pool)``)
    so the adapter never imports the repository layer. When ``None``,
    ``/ready`` fails closed with 503: a composition that forgot the
    probe must not vouch for readiness.

    ``storage`` is the durable key-value store behind fastmcp's
    operational state, composed by the composition root under the same
    inversion as ``health_probe``. The adapter assigns it to both fastmcp
    slots, collections keeping the lanes isolated: bare as the
    ``session_state_store`` (the session API and ``ctx.get_state`` /
    ``set_state``: operational app state, not credentials, serving every topology), and
    Fernet-wrapped into OIDC auth's ``client_storage`` (client
    registrations, upstream tokens), keyed off the adapter's own OIDC
    settings, so no key derivation is spent on a server without auth and
    the composition root never touches the secret. When ``None``,
    fastmcp's defaults apply: process memory for session state, a local
    file store for OAuth state.
    """

    @asynccontextmanager
    async def lifespan(_server: FastMCP[Orchestrator]) -> AsyncGenerator[Orchestrator]:
        async with system() as orchestrator:
            yield orchestrator

    contract = load_server_contract(settings.prompts.contract)
    auth = build_auth(settings, storage=storage)
    server: FastMCP[Orchestrator] = FastMCP(
        name=settings.server.name,
        version=settings.version,
        instructions=contract.instructions,
        icons=[Icon(src=settings.server.icon_url or _bundled_logo())],
        lifespan=lifespan,
        auth=auth,
        session_state_store=storage,
        # Hardcoded posture, deliberately overriding the FASTMCP_* env default:
        # every unhandled exception scrubs to a uniform client message. Pinned by
        # the leak test.
        mask_error_details=True,
    )

    register_consult_tool(server=server, settings=settings, contract=contract)
    register_consult_prompt(server=server, settings=settings)
    server.add_provider(
        build_observatory(
            description=contract.tools.observe.description,
            claims_description=contract.tools.observe_claims.description,
            settings=settings,
        )
    )
    register_healthchecks(server=server, health_probe=health_probe)

    # Identity is cross-cutting: every tool call resolves its oracle here,
    # never in a tool body.
    server.add_middleware(OracleIdentityMiddleware())

    return server
