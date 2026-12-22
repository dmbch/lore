"""Tests for the tool-side read of the oracle identity."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from lore.adapter._identity import require_oracle_id


def _ctx_with_state(state: dict[str, object]) -> MagicMock:
    ctx = MagicMock()
    ctx.get_state = AsyncMock(side_effect=state.get)
    return ctx


async def test_require_oracle_id_returns_the_identity_in_request_state() -> None:
    ctx = _ctx_with_state({"oracle_id": "oracle-42"})

    assert await require_oracle_id(ctx) == "oracle-42"


async def test_require_oracle_id_missing_state_is_an_internal_error() -> None:
    """No identity in state means the middleware is not registered: a lore
    bug, so it raises a plain ``RuntimeError`` for fastmcp's masked arm, never
    a client-facing ``ToolError``."""
    ctx = _ctx_with_state({})

    with pytest.raises(RuntimeError, match="oracle identity missing from request state"):
        await require_oracle_id(ctx)


async def test_require_oracle_id_rejects_a_non_string_identity() -> None:
    ctx = _ctx_with_state({"oracle_id": 42})

    with pytest.raises(RuntimeError, match="oracle identity missing from request state"):
        await require_oracle_id(ctx)
