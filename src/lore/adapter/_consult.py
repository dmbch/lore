"""The ``consult`` tool and the same-named Scribe persona prompt."""

from typing import TYPE_CHECKING, Annotated, cast
from uuid import uuid4

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from opentelemetry import trace as otel_trace
from pydantic import Field, ValidationError

from lore.adapter._contract import CONSULT_TOOL, ServerContract
from lore.adapter._identity import require_oracle_id
from lore.domain import ConsultLoreRequest, ConsultLoreResponse
from lore.orchestrator import Orchestrator
from lore.prompts import load_prompt

if TYPE_CHECKING:
    from lore.config import LoreSettings


def register_consult_tool(
    *, server: FastMCP[Orchestrator], settings: LoreSettings, contract: ServerContract
) -> None:
    limits = settings.limits
    tool = contract.tools.consult
    fields = tool.fields

    @server.tool(name=CONSULT_TOOL, description=tool.description)
    async def consult(
        ctx: Context,
        question: Annotated[
            str | None,
            Field(max_length=limits.question, description=fields.question),
        ] = None,
        context: Annotated[
            str | None,
            Field(max_length=limits.context, description=fields.context),
        ] = None,
        hypothesis: Annotated[
            str | None,
            Field(max_length=limits.hypothesis, description=fields.hypothesis),
        ] = None,
        reasoning: Annotated[
            str | None,
            Field(max_length=limits.reasoning, description=fields.reasoning),
        ] = None,
        confidence: Annotated[
            float | None,
            Field(ge=-1, le=1, description=fields.confidence),
        ] = None,
    ) -> ConsultLoreResponse:
        # trace_id of the active span gives one ID across the APM trace and the
        # ledger row: the same value the structlog processor already injects into
        # every log event, so we add no extra log-line bytes. Ledger + trace
        # identity, no longer client-facing. Bare runs (no SDK TracerProvider)
        # produce a non-recording span with INVALID context; fall back to a uuid4
        # hex so the PK is still well-formed.
        span_ctx = otel_trace.get_current_span().get_span_context()
        correlation_id = f"{span_ctx.trace_id:032x}" if span_ctx.is_valid else uuid4().hex
        try:
            request = ConsultLoreRequest(
                question=question,
                context=context,
                hypothesis=hypothesis,
                reasoning=reasoning,
                confidence=confidence,
            )
        except ValidationError as exc:
            # Cross-field rules cannot live in the flat tool signature, so they
            # surface here. The wire message is exactly the violated rule: a
            # constant the domain validator wrote for the Scribe. Never str(exc):
            # pydantic's repr would echo the client's payload back.
            rules = "; ".join(err["msg"].removeprefix("Value error, ") for err in exc.errors())
            raise ToolError(rules) from exc

        oracle_id = await require_oracle_id(ctx)

        # FastMCP types lifespan_context as dict[str, Any] but returns the
        # lifespan-yielded value directly: our Orchestrator instance. Internal
        # ValidationErrors are the orchestrator's to wrap (DomainInvariantError),
        # so nothing raw-pydantic can reach fastmcp's echo arm from here.
        orchestrator = cast("Orchestrator", ctx.lifespan_context)
        return await orchestrator.consult(
            oracle_id=oracle_id, request=request, correlation_id=correlation_id
        )

    # Keep a reference so pyright doesn't flag as unused.
    _ = consult


def register_consult_prompt(*, server: FastMCP[Orchestrator], settings: LoreSettings) -> None:
    """Register the ``consult`` MCP prompt: the invocable Scribe persona.

    Served as an MCP prompt so a user can fire it as a slash command
    (``/mcp__lore__consult``), landing the persona as a real conversation
    message: the strongest injection channel, where server ``instructions``
    are the weakest. The prompt and the tool deliberately share the
    client-facing ``consult`` name.
    """
    persona = load_prompt(settings.prompts.scribe)

    @server.prompt(name=CONSULT_TOOL)
    def consult() -> str:
        return persona

    # FastMCP registers via decorator side effect; silence pyright "unused".
    _ = consult
