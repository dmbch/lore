"""Tests for lore.adapter._system: the lifespan that opens the running system
and the tool-side read of it."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from lore.adapter._system import require_orchestrator, system_lifespan
from lore.orchestrator import Orchestrator


def _ctx_with_lifespan(value: object) -> MagicMock:
    ctx = MagicMock()
    ctx.lifespan_context = value
    return ctx


def test_require_orchestrator_returns_what_the_lifespan_yielded() -> None:
    orchestrator = AsyncMock(spec=Orchestrator)

    assert require_orchestrator(_ctx_with_lifespan(orchestrator)) is orchestrator


def test_require_orchestrator_without_a_lifespan_is_an_internal_error() -> None:
    """fastmcp hands out an empty dict when no lifespan ran: a lore bug, so it
    raises a plain ``RuntimeError`` for fastmcp's masked arm, never a
    client-facing ``ToolError``."""
    with pytest.raises(RuntimeError, match="orchestrator missing from lifespan context"):
        require_orchestrator(_ctx_with_lifespan({}))


async def test_system_lifespan_opens_a_fresh_system_scope_per_cycle() -> None:
    """fastmcp re-enters the lifespan (once per client session on the
    in-memory transport), so each cycle must get its own system scope and
    yield that scope's orchestrator."""
    opened: list[AsyncMock] = []

    @asynccontextmanager
    async def system() -> AsyncGenerator[Orchestrator]:
        orchestrator = AsyncMock(spec=Orchestrator)
        opened.append(orchestrator)
        yield orchestrator

    lifespan = system_lifespan(system)
    server = MagicMock()

    async with lifespan(server) as first:
        pass
    async with lifespan(server) as second:
        pass

    assert [first, second] == opened
    assert first is not second
