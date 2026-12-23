"""Tests for lore.adapter._consult: the consult tool and the persona prompt."""

import logging
import re
from functools import partial
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from lore.adapter._server import create_server
from lore.config import LoreSettings
from lore.domain import ConsultLoreRequest, StorageError
from lore.orchestrator import Orchestrator
from lore.prompts import load_prompt
from tests.adapter.conftest import call_tool, noop_system


async def test_mcp_serves_consult_prompt(
    server: FastMCP[Orchestrator], settings: LoreSettings
) -> None:
    """The Scribe persona is served as the ``consult`` MCP prompt (/mcp__lore__consult)."""
    from fastmcp.prompts import PromptResult
    from mcp.types import TextContent

    prompts = await server.list_prompts()
    assert "consult" in [p.name for p in prompts]

    result = await server.render_prompt("consult")
    assert isinstance(result, PromptResult)
    content = result.messages[0].content
    assert isinstance(content, TextContent)
    assert content.text == load_prompt(settings.prompts.scribe)


async def test_consult_prompt_takes_no_required_arguments(
    server: FastMCP[Orchestrator],
) -> None:
    """The bare /mcp__lore__consult invocation must work: no required arguments."""
    prompts = await server.list_prompts()
    consult = next(p for p in prompts if p.name == "consult")
    assert all(not arg.required for arg in (consult.arguments or []))


async def test_read_call_delegates_to_orchestrator(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    result = await call_tool(wired_server, "consult", {"question": "what is lore?"})
    mock_orchestrator.consult.assert_called_once()
    call_args = mock_orchestrator.consult.call_args
    request = call_args.kwargs["request"]
    assert isinstance(request, ConsultLoreRequest)
    assert request.question == "what is lore?"
    assert request.hypothesis is None
    assert result is not None


async def test_write_call_delegates_to_orchestrator(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    result = await call_tool(
        wired_server,
        "consult",
        {
            "question": "what happened?",
            "hypothesis": "service X crashed",
            "confidence": 0.8,
            "context": "investigating outage",
            "reasoning": "logs show OOM",
        },
    )
    mock_orchestrator.consult.assert_called_once()
    call_args = mock_orchestrator.consult.call_args
    request = call_args.kwargs["request"]
    assert isinstance(request, ConsultLoreRequest)
    assert request.question == "what happened?"
    assert request.hypothesis == "service X crashed"
    assert request.confidence == 0.8
    assert request.context == "investigating outage"
    assert request.reasoning == "logs show OOM"
    assert result is not None


async def test_correlation_id_distinct_per_consult(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """Two consult calls must produce distinct correlation_ids.

    Either path delivers this: FastMCP starts a fresh tool-call trace per
    invocation, and the no-SDK uuid4 fallback also produces distinct hex
    strings. MCP's session-scoped monotonic request_id is never used as
    the correlation_id.
    """
    async with Client(wired_server) as client:
        await client.call_tool("consult", {"question": "first"})
        await client.call_tool("consult", {"question": "second"})

    first, second = mock_orchestrator.consult.call_args_list
    assert first.kwargs["correlation_id"] != second.kwargs["correlation_id"]


async def test_correlation_id_uses_trace_id_when_otel_active(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """With a valid OTel span context, correlation_id is the active trace_id.

    One identifier across APM trace lookup and ledger PK, never client-facing:
    same value the structlog trace-context processor injects into every
    log event, so no extra log-line bytes.
    """
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

    ctx = SpanContext(
        trace_id=0x0123456789ABCDEF0123456789ABCDEF,
        span_id=0xFEDCBA9876543210,
        is_remote=False,
        trace_flags=TraceFlags(0x01),
    )
    with patch(
        "lore.adapter._consult.otel_trace.get_current_span", return_value=NonRecordingSpan(ctx)
    ):
        await call_tool(wired_server, "consult", {"question": "what?"})

    call_args = mock_orchestrator.consult.call_args
    assert call_args.kwargs["correlation_id"] == "0123456789abcdef0123456789abcdef"


async def test_correlation_id_falls_back_to_uuid_hex_without_otel_sdk(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """Without an SDK TracerProvider the active span context is invalid; mint a uuid4 hex."""
    await call_tool(wired_server, "consult", {"question": "what?"})

    correlation_id = mock_orchestrator.consult.call_args.kwargs["correlation_id"]
    assert re.fullmatch(r"[0-9a-f]{32}", correlation_id) is not None


async def test_consult_masks_internal_errors(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """An internal error is masked on the wire: no detail, no exception class.

    ``mask_error_details=True`` collapses every unhandled exception to fastmcp's
    uniform message, so one test pins the posture for all domain error classes
    (StorageError, InferenceError, ArchivistResolutionError all walk the same
    branch). The DSN is the most adversarial payload: neither it nor the class
    name may reach the client.
    """
    mock_orchestrator.consult.side_effect = StorageError("dsn=postgresql://user:pass@host/db")
    with pytest.raises(ToolError) as exc_info:
        await call_tool(wired_server, "consult", {"question": "test"})
    payload = str(exc_info.value)
    assert "postgresql://user:pass@host/db" not in payload
    assert "StorageError" not in payload


@pytest.mark.parametrize(
    ("arguments", "rule"),
    [
        ({}, "consult requires a question, a hypothesis, or both"),
        ({"hypothesis": "a claim"}, "consult with a hypothesis also requires a confidence scalar"),
        (
            {"question": "what?", "confidence": 0.5},
            "consult with a confidence scalar also requires a hypothesis",
        ),
    ],
)
async def test_consult_rejects_invalid_input_with_the_violated_rule(
    wired_server: FastMCP[Orchestrator],
    mock_orchestrator: AsyncMock,
    arguments: dict[str, object],
    rule: str,
) -> None:
    """A cross-field rule violation puts exactly the violated rule on the wire.

    The IDEA.md contract sentences, verbatim from the domain validator: specific
    enough for the Scribe to self-correct (fastmcp's posture for client-fault
    input), constant so nothing of the payload echoes back. Exact equality is
    the no-echo guarantee: pydantic's ``str()`` would carry ``input_value=``.
    The orchestrator is never reached.
    """
    with pytest.raises(ToolError) as exc_info:
        await call_tool(wired_server, "consult", arguments)
    assert str(exc_info.value) == rule
    mock_orchestrator.consult.assert_not_called()


async def test_consult_diagnostic_survives_in_fastmcp_log(
    wired_server: FastMCP[Orchestrator],
    mock_orchestrator: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Masked on the wire, the cause survives in fastmcp's native log.

    On the masked path fastmcp calls ``logger.exception`` before scrubbing,
    so operators keep the full diagnostic under ``fastmcp.server.server``
    with no middleware in between.
    """
    mock_orchestrator.consult.side_effect = StorageError("dsn=postgresql://user:pass@host/db")
    with (
        caplog.at_level(logging.ERROR, logger="fastmcp.server.server"),
        pytest.raises(ToolError) as exc_info,
    ):
        await call_tool(wired_server, "consult", {"question": "test"})
    assert "dsn=postgresql://user:pass@host/db" not in str(exc_info.value)
    native_records = [
        r for r in caplog.records if r.name == "fastmcp.server.server" and r.exc_info is not None
    ]
    assert len(native_records) == 1
    logged_exc_info = native_records[0].exc_info
    assert logged_exc_info is not None
    _, cause, _ = logged_exc_info
    assert isinstance(cause, StorageError)
    assert "dsn=postgresql://user:pass@host/db" in str(cause)


async def test_confidence_out_of_range_rejected_before_orchestrator(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """The signature's ``Field(ge=-1, le=1)`` is enforced before the tool body runs.

    The rejection mechanics and wording are fastmcp's and pydantic's; ours is
    only the constraint on the signature, so the assertion stops at "rejected,
    orchestrator never reached". fastmcp echoes the client's own out-of-range
    input back as client-fault guidance: its designed behavior, not a leak,
    and deliberately not asserted here.
    """
    with pytest.raises(ToolError):
        await call_tool(wired_server, "consult", {"question": "test", "confidence": 1.5})
    mock_orchestrator.consult.assert_not_called()


async def test_question_exceeds_max_length_rejected_before_orchestrator(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    # limits.question is the configured max. Exceed it by a wide margin; the
    # enforcement and wording are fastmcp's, ours is the max_length wiring.
    # fastmcp echoes the client's own oversized input as client-fault guidance:
    # designed behavior, not a leak, deliberately not asserted.
    with pytest.raises(ToolError):
        await call_tool(wired_server, "consult", {"question": "x" * 1_000_000})
    mock_orchestrator.consult.assert_not_called()


async def test_question_only_reaches_orchestrator(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    await call_tool(wired_server, "consult", {"question": "what?"})
    mock_orchestrator.consult.assert_called_once()


async def test_hypothesis_with_zero_confidence_reaches_orchestrator(
    wired_server: FastMCP[Orchestrator], mock_orchestrator: AsyncMock
) -> None:
    """confidence=0.0 is the genuine vacuous state: accepted, not absent."""
    await call_tool(wired_server, "consult", {"hypothesis": "a claim", "confidence": 0.0})
    mock_orchestrator.consult.assert_called_once()
    request = mock_orchestrator.consult.call_args.kwargs["request"]
    assert request.confidence == 0.0
    assert request.hypothesis == "a claim"


async def test_consult_without_identity_state_fails_masked(
    settings: LoreSettings, mock_orchestrator: AsyncMock
) -> None:
    """A consult with no resolved identity is an internal bug: masked, no write.

    Simulates a mis-wired composition by swapping the identity middleware for
    the inert base ``Middleware``, so no ``oracle_id`` lands in request state.
    The tool-side narrow must fail before the orchestrator, and the wire must
    carry only fastmcp's masked message, never the internal detail.
    """
    from fastmcp.server.middleware import Middleware

    with patch("lore.adapter._server.OracleIdentityMiddleware", return_value=Middleware()):
        srv = create_server(settings=settings, system=partial(noop_system, mock_orchestrator))
    with pytest.raises(ToolError) as exc_info:
        await call_tool(srv, "consult", {"question": "who am I?"})
    assert "oracle identity missing" not in str(exc_info.value)
    mock_orchestrator.consult.assert_not_called()
