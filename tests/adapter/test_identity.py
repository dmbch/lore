"""Tests for lore.adapter._identity: the id a token resolves to, and the
tool-side read of it."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from lore.adapter._identity import oracle_id_for, require_oracle_id


def _ctx_with_state(state: dict[str, object]) -> MagicMock:
    ctx = MagicMock()
    ctx.get_state = AsyncMock(side_effect=state.get)
    return ctx


def test_oracle_id_is_the_pinned_uuid5_of_issuer_and_subject() -> None:
    """The vector is the identity forever: a change here re-keys every oracle.

    uuid5(uuid5(NAMESPACE_URL, iss), sub), checked against a hand-rolled
    SHA-1 construction (RFC 9562 section 5.5).
    """
    assert (
        oracle_id_for(iss="https://idp.example.com", sub="oracle-42")
        == "e2b141d8-88cd-5064-83cd-eedcf6813813"
    )


def test_same_subject_under_two_issuers_is_two_oracles() -> None:
    """OIDC promises ``sub`` unique per issuer only."""
    assert oracle_id_for(iss="https://idp.example.com", sub="oracle-42") != oracle_id_for(
        iss="https://other.example.com", sub="oracle-42"
    )


def test_issuer_is_compared_as_an_exact_string() -> None:
    """No normalization: a trailing slash is a different issuer, as in OIDC."""
    assert oracle_id_for(iss="https://idp.example.com", sub="oracle-42") != oracle_id_for(
        iss="https://idp.example.com/", sub="oracle-42"
    )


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
