"""The operator-facing HTTP probes: liveness and readiness."""

from collections.abc import Awaitable, Callable

import structlog
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from lore.domain import StorageError
from lore.orchestrator import Orchestrator

log = structlog.get_logger(__name__)


def register_healthchecks(
    *,
    server: FastMCP[Orchestrator],
    health_probe: Callable[[], Awaitable[None]] | None,
) -> None:
    """Register ``/health`` (liveness) and ``/ready`` (readiness) routes.

    ``/health`` is a no-op 200: the load balancer learns the process is
    responsive. ``/ready`` awaits the injected probe when present;
    ``StorageError`` becomes 503 with a scrubbed body, and any other
    exception collapses to the same scrubbed 503 (full exception + stack
    in structlog under ``ready.error.internal``). When the probe is
    ``None``, ``/ready`` fails closed: 503 "unconfigured", so a
    mis-wired composition is loudly visible instead of ready forever.
    """

    # FastMCP's @custom_route signature is library-imposed: the handler
    # receives a positional Starlette Request. Kw-only does not apply.
    @server.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    @server.custom_route("/ready", methods=["GET"])
    async def ready(_request: Request) -> Response:
        if health_probe is None:
            return JSONResponse({"status": "unconfigured"}, status_code=503)
        try:
            await health_probe()
        except StorageError as exc:
            # Log under structlog so operators can diagnose; wire stays scrubbed.
            log.warning("ready.unavailable", error_message=str(exc))
            return JSONResponse({"status": "unavailable"}, status_code=503)
        except Exception as exc:
            # Anything unexpected: bug in the probe closure, vendor SDK leak,
            # asyncio internals: collapses to the same scrubbed 503 so the
            # wire posture stays uniform. Full diagnostics live in the log.
            log.error(
                "ready.error.internal",
                error_class=type(exc).__name__,
                error_message=str(exc),
                exc_info=True,
            )
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    # FastMCP registers via decorator side effect; silence pyright "unused".
    _ = health
    _ = ready
