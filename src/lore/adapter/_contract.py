"""The MCP server contract: server instructions, tool description, field docs.

Parsed from a sectioned markdown file (``prompts/contract.md``) whose headings
mirror MCP's object model: a ``#`` server holds a ``## tools`` collection of
``###`` tools. The ``consult`` tool holds a ``#### description`` and a ``####
fields`` collection of ``#####`` fields; the ``observe`` UI tool and its
``_observe_claims`` backend hold a ``#### description`` alone. Each tool model
declares its wire name once, as ``name``; the heading title must equal it (it
is the field's alias), so the section mapping validates straight in and a
tool's name and prose travel as one object. The shape is fixed (``consult`` with
exactly five fields, the others with a description alone), so it is spelled
out as types rather than re-checked at runtime: ``extra="forbid"`` plus
required fields makes a drifted or malformed contract fail loud at server
construction.

``ServerContract`` is the one public model. The sub-models are private: a
consumer holds the typed root and reaches its parts by attribute, e.g.
``contract.tools.consult.fields.question`` or ``contract.tools.observe.description``.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar

from pydantic import Field

from lore._pydantic import ConfigModel
from lore.prompts import load_contract


class _ConsultFields(ConfigModel):
    """The consult tool's five parameter descriptions."""

    question: str
    context: str
    hypothesis: str
    reasoning: str
    confidence: str


class _ConsultTool(ConfigModel):
    """The consult tool's client-facing docs: its description and field docs.

    The persona prompt shares the name.
    """

    name: ClassVar[str] = "consult"
    description: str
    fields: _ConsultFields


class _ObserveTool(ConfigModel):
    """The observe UI tool's client-facing docs: a description alone."""

    name: ClassVar[str] = "observe"
    description: str


class _ObserveClaimsTool(ConfigModel):
    """The claims backend's client-facing docs: a description alone.

    Backend tools are named ``_observe_<noun>``: the prefix marks plumbing
    behind ``observe`` for any model whose host lists them despite the
    app-only visibility.
    """

    name: ClassVar[str] = "_observe_claims"
    description: str


class _Tools(ConfigModel):
    """The server's tool set: consult (the write path), observe (the UI), and
    the UI's app-only claims backend.
    """

    # Each alias is the tool's own name: the heading must spell what the
    # tool registers as.
    consult: _ConsultTool = Field(alias=_ConsultTool.name)
    observe: _ObserveTool = Field(alias=_ObserveTool.name)
    observe_claims: _ObserveClaimsTool = Field(alias=_ObserveClaimsTool.name)


class ServerContract(ConfigModel):
    """The server's client-facing docs: ambient instructions and its tools."""

    instructions: str
    tools: _Tools


def load_server_contract(path: Path) -> ServerContract:
    """Load and validate the MCP contract, or raise ``ValueError`` if malformed."""
    return load_contract(path, build=_build_contract)


def _build_contract(bag: Mapping[str, object]) -> ServerContract:
    if len(bag) != 1:
        msg = f"contract needs exactly one server section, found {len(bag)}"
        raise ValueError(msg)
    (server,) = bag.values()
    return ServerContract.model_validate(server)
