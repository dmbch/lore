"""Observatory presentation: the claim list, and the frontier table it replaces.

Pure functions, data in and a view out: no I/O, no orchestrator. Swapping the
presentation never touches a tool, which is the point of the file boundary.
"""

import math
from collections.abc import Sequence
from datetime import date
from typing import TYPE_CHECKING, Any

from prefab_ui.actions import Action, CallTool, SetInterval, SetState
from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Column,
    DataTable,
    DataTableColumn,
    ExpandableRow,
    If,
    Input,
    Muted,
    Row,
    Select,
    SelectOption,
    Switch,
)
from prefab_ui.components.base import Component
from prefab_ui.themes import Basic

from lore.domain import ClaimList, ClaimWindow, FrontierEntry

if TYPE_CHECKING:
    from lore.config import LoreSettings

_SECONDS_PER_DAY = 86400
_SEARCH_TICK_MS = 400
_LOGO_RED = "#b51700"
_ANSWER_IS_CURRENT = "$result.since == since && $result.query == sent"


def _format_last_attested(last_attested: date | None) -> str:
    """ISO date, or ``never`` for the unattested (``None``)."""
    if last_attested is None:
        return "never"
    return last_attested.isoformat()


def render_frontier(entries: Sequence[FrontierEntry]) -> DataTable:
    """Build the frontier DataTable: one row per hypothesis, most uncertain first."""
    columns = [
        DataTableColumn(key="content", header="Hypothesis", sortable=True),
        DataTableColumn(
            key="c_herd", header="Herd", sortable=True, format="number:2", align="right"
        ),
        DataTableColumn(
            key="uncertainty",
            header="Uncertainty",
            sortable=True,
            format="number:2",
            align="right",
        ),
        DataTableColumn(
            key="oracles", header="Oracles", sortable=True, format="number", align="right"
        ),
        DataTableColumn(key="last_attested", header="Last attested", sortable=True, align="right"),
    ]
    # dict[str, Any] mirrors prefab's own cell-value type: cells are heterogeneous
    # (str, float, int) by construction and the renderer formats per column. The
    # ExpandableRow arm of the union goes unused; we render flat rows only.
    rows: list[dict[str, Any] | ExpandableRow] = [
        {
            "content": e.content,
            "c_herd": e.c_herd,
            "uncertainty": e.uncertainty,
            "oracles": e.oracle_count,
            "last_attested": _format_last_attested(e.last_attested),
        }
        for e in entries
    ]
    return DataTable(columns=columns, rows=rows, search=True, paginated=True)


def render_observatory(claims: ClaimList, *, settings: LoreSettings, claims_tool: str) -> PrefabApp:
    """Build the claim list: one table over the rows held in client state.

    ``claims`` is the first answer. Its JSON form seeds the state, so the rows
    the table opens on have the shape of every later backend answer.
    ``claims_tool`` is the registered name of the backend that gives those
    answers: the client can only call a tool by that name.
    """
    fetch = _fetch_claims(claims_tool)
    view = Column(
        gap=4,
        children=[
            _controls(settings, on_change=fetch),
            _failed_note(),
            _claim_table(),
            _capped_note(),
        ],
    )
    return PrefabApp(
        view=view,
        state=_initial_state(claims),
        theme=Basic(accent=_LOGO_RED),
        on_mount=_search_poller(fetch),
    )


def _initial_state(claims: ClaimList) -> dict[str, object]:
    """The first answer, plus the client's own keys.

    ``seen`` and ``sent`` open equal to the query, so the poller has nothing to send.
    """
    return {
        **claims.model_dump(mode="json"),
        "mine": False,
        "failed": False,
        "seen": claims.query,
        "sent": claims.query,
    }


def _fetch_claims(claims_tool: str) -> list[Action]:
    """Ask the backend for the window and query now in state, and show its answer.

    ``sent`` is recorded before the call goes out: the call is awaited, and a
    slow answer must not let the next tick send the same query again. For the
    same reason a failed call is not sent again: it raises the failure note,
    and the next request the oracle makes is the retry.
    """
    return [
        SetState("sent", "{{ query }}"),
        CallTool(
            claims_tool,
            arguments={"since": "{{ since }}", "query": "{{ query }}"},
            on_success=[
                _if_current("rows", then="$result.rows"),
                _if_current("capped", then="$result.capped"),
                _if_current("failed", then="false"),
            ],
            on_error=[SetState("failed", value=True)],
        ),
    ]


def _if_current(key: str, *, then: str) -> SetState:
    """Set state ``key`` to the expression ``then``, unless the answer is stale.

    Answers can arrive out of order. The backend echoes the window and query
    it answered; when either is not the one last requested, a newer request
    has replaced this one and the state keeps what it has. The query is
    matched against ``sent``, not the input: an answer dropped because the
    oracle typed on would never be asked for again if they typed back, since
    the poller sends only what differs from ``sent``.
    """
    return SetState(key, f"{{{{ {_ANSWER_IS_CURRENT} ? {then} : {key} }}}}")


def _search_poller(fetch: list[Action]) -> SetInterval:
    """Search as the oracle types, debounced: a timer that never stops.

    An MCP App cannot ship custom JavaScript, so the debounce is built from
    timers. Each tick sends the query if it equals the one seen a tick ago
    and was not sent yet, and otherwise marks a changed query as seen. A
    query therefore goes out once, after it held still for one tick, and an
    idle list sends nothing. Both conditions are read when the tick starts.
    """
    send = _when("query == seen && query != sent", then=fetch)
    mark = _when("query != seen", then=[SetState("seen", "{{ query }}")])
    return SetInterval(_SEARCH_TICK_MS, on_tick=[send, mark])


def _when(condition: str, *, then: list[Action]) -> SetInterval:
    """Run ``then`` once, only if ``condition`` holds over the client state.

    Prefab has no conditional action. A one-shot timer stands in: with a
    false ``while`` it never ticks. Its tick must not wait for anything:
    Prefab checks ``count`` only after the tick's actions resolve, and the
    timer fires again until then, so a backend call awaited there would go
    out once per fire for as long as its answer takes. The tick therefore
    only starts a second one-shot, which is done before it runs ``then`` on
    completion. That one takes no condition: a false ``while`` completes too.
    """
    once = SetInterval(1, count=1, on_complete=then)
    return SetInterval(1, count=1, while_=f"{{{{ {condition} }}}}", on_tick=[once])


def _controls(settings: LoreSettings, *, on_change: list[Action]) -> Row:
    """One line: a flex row does not wrap, and the search input takes the width the others leave.

    The backend rejects a query over the question limit, and a rejected call
    leaves the rows as they were, so the input stops at the same length.
    """
    # ariaLabel is a field alias: pyright reads an alias as the parameter name.
    search = Input(
        name="query",
        placeholder="Search claims",
        ariaLabel="Search claims",
        max_length=settings.limits.question,
        css_class="flex-1 min-w-0",
    )
    return Row(
        gap=2,
        align="center",
        children=[
            search,
            _time_dropdown(settings.epistemics.attestation_half_life, on_change=on_change),
            Switch(name="mine", label="Mine", css_class="shrink-0"),
        ],
    )


def _time_dropdown(half_life: float, *, on_change: list[Action]) -> Select:
    options: list[Component] = [
        SelectOption(value=window.value, label=_window_label(window, half_life=half_life))
        for window in ClaimWindow
    ]
    # ariaLabel and onChange are field aliases, as above.
    return Select(
        name="since",
        ariaLabel="Time window",
        onChange=on_change,
        css_class="w-32 shrink-0",
        children=options,
    )


def _window_label(window: ClaimWindow, *, half_life: float) -> str:
    match window:
        case ClaimWindow.DAY:
            return "Last 24h"
        case ClaimWindow.WEEK:
            return "Last 7d"
        case ClaimWindow.MONTH:
            return "Last 30d"
        case ClaimWindow.HALF_LIFE:
            return _half_life_label(half_life)
        case ClaimWindow.ALL:
            return "All"


def _half_life_label(half_life: float) -> str:
    """Name one attestation half-life by its span in days, to two decimals at most."""
    if math.isinf(half_life):
        return "∞ half-life"
    return f"{round(half_life / _SECONDS_PER_DAY, 2):g}d half-life"


def _failed_note() -> If:
    """Shown from a failed request until a current answer arrives.

    A failure carries no echo, so a late one from a replaced request raises
    the note too; the next answer takes it down.
    """
    return If(
        "failed",
        children=[
            Muted(
                "The last request failed: these rows answer an earlier one."
                " Change the search or the time window to try again."
            )
        ],
    )


def _capped_note() -> If:
    """Shown while the window holds more claims than the backend returns."""
    return If(
        "capped",
        children=[
            Muted("Capped: only the most recently attested claims of this window are loaded.")
        ],
    )


def _claim_table() -> DataTable:
    columns = [
        # cellClass is a field alias, as above.
        DataTableColumn(
            key="content", header="Claim", sortable=True, cellClass="whitespace-pre-wrap"
        ),
        DataTableColumn(
            key="c_herd", header="Herd", sortable=True, format="number:2", align="right"
        ),
        DataTableColumn(
            key="contested", header="Contested", sortable=True, format="number:2", align="right"
        ),
        DataTableColumn(
            key="oracle_count", header="Oracles", sortable=True, format="number", align="right"
        ),
        DataTableColumn(key="last_attested", header="Attested", sortable=True, align="right"),
    ]
    # Mine narrows in the browser: every row carries the flag, so no backend call.
    rows = "{{ mine ? (rows | selectattr:mine) : rows }}"
    return DataTable(columns=columns, rows=rows, paginated=True)
