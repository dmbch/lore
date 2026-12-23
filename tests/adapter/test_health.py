"""Tests for lore.adapter._health: the ``/health`` and ``/ready`` HTTP routes.

The two routes serve different probe semantics:

- ``/health`` is the liveness probe: answers "the process is responsive."
  Always 200; never touches the database.
- ``/ready`` is the readiness probe: answers "the database is reachable
  right now." 200 on success; 503 when the injected ``health_probe``
  raises ``StorageError`` (or anything else). The 503 body never echoes
  the underlying error. Operator diagnostics live in structlog, not in
  the wire payload.

The probe is injected into ``create_server`` rather than imported by the
adapter; this keeps the adapter layer free of repository imports. When
``health_probe`` is omitted, ``/ready`` fails closed with 503: a
composition that forgot the probe must not vouch for readiness.
"""

from collections.abc import Awaitable, Callable

from fastmcp import FastMCP
from starlette.testclient import TestClient
from structlog.testing import capture_logs

from lore.adapter._server import create_server
from lore.config import LoreSettings
from lore.domain import StorageError
from lore.orchestrator import Orchestrator
from tests.adapter.conftest import noop_system


async def _ok_probe() -> None:
    """A health_probe that always succeeds."""


async def _failing_probe() -> None:
    """A health_probe that simulates an unreachable database."""
    raise StorageError("connection refused at 10.0.0.1:5432")


async def _crashing_probe() -> None:
    """A health_probe that raises something other than StorageError.

    Stands in for a bug in the probe closure, a vendor SDK leak, or any
    other unexpected failure. The catch-all branch must absorb it.
    """
    raise RuntimeError("unexpected probe bug: division by zero in pool.session")


def _server(
    settings: LoreSettings, *, health_probe: Callable[[], Awaitable[None]] | None = None
) -> FastMCP[Orchestrator]:
    return create_server(settings=settings, system=noop_system, health_probe=health_probe)


def _client(server: FastMCP[Orchestrator]) -> TestClient:
    return TestClient(server.http_app())


def test_health_returns_ok_unconditionally(settings: LoreSettings) -> None:
    """`/health` is a no-op liveness probe; never touches the probe callable."""
    client = _client(_server(settings, health_probe=_failing_probe))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_returns_ok_when_probe_succeeds(settings: LoreSettings) -> None:
    client = _client(_server(settings, health_probe=_ok_probe))
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_fails_closed_when_no_probe_configured(settings: LoreSettings) -> None:
    """Without a probe, ``/ready`` answers 503: fail closed.

    A composition root that forgot to wire the probe must not vouch for
    readiness. The production factory always injects ``_check_ready``;
    stdio mode never serves the route.
    """
    client = _client(_server(settings))
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unconfigured"}


def test_ready_returns_503_when_probe_raises_storage_error(settings: LoreSettings) -> None:
    """`/ready` translates `StorageError` to a 503: load balancers pull the pod.

    The body never echoes the underlying error message: DSN host:port,
    constraint names, and other operator-only diagnostics stay off the wire,
    same scrub posture as the consult tool. Full-body equality enforces that
    more tightly than substring assertions on a sampled message. The message
    survives in the operator-facing log instead.
    """
    client = _client(_server(settings, health_probe=_failing_probe))
    with capture_logs() as logs:
        response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    events = [event for event in logs if event["event"] == "ready.unavailable"]
    assert len(events) == 1
    assert events[0]["log_level"] == "warning"
    assert events[0]["error_message"] == "connection refused at 10.0.0.1:5432"


def test_ready_returns_503_when_probe_raises_unexpected_exception(
    settings: LoreSettings,
) -> None:
    """Non-StorageError exceptions also collapse to the scrubbed 503.

    The wire posture must stay uniform whether the failure was anticipated
    (StorageError → "unavailable") or surprising (RuntimeError from a bug
    in the probe closure). The diagnostic lives in structlog under
    ``ready.error.internal``.
    """
    client = _client(_server(settings, health_probe=_crashing_probe))
    with capture_logs() as logs:
        response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    events = [event for event in logs if event["event"] == "ready.error.internal"]
    assert len(events) == 1
    assert events[0]["log_level"] == "error"
    assert events[0]["error_class"] == "RuntimeError"
    assert events[0]["error_message"] == "unexpected probe bug: division by zero in pool.session"
