"""Observatory render tests: the claim list and the frontier table (pure functions).

Nothing here renders a browser. The claim list tests read the payload a host
receives (``PrefabApp.to_json()``) and find components and actions by role.
"""

import re
from collections.abc import Iterable, Iterator
from datetime import date
from typing import Any, NamedTuple, cast

from prefab_ui.components import DataTable
from prefab_ui.renderer import get_renderer_html

from lore.adapter._observatory.render import (
    _format_last_attested,  # pyright: ignore[reportPrivateUsage]
    render_frontier,
    render_observatory,
)
from lore.config import LoreSettings
from lore.domain import ClaimList, ClaimRow, ClaimWindow, FrontierEntry
from tests.repositories._orchestrator_fixtures import make_settings

# Prefab's wire payload is plain JSON, and to_json() types it dict[str, Any].
# The Any is kept on purpose: with object, every lookup below would need a
# cast, and a wrong key would still fail only at runtime.
type _Node = dict[str, Any]

# Deliberately not the production name: the view must address what it is handed.
_CLAIMS_TOOL = "_claims_backend_under_test"

_DAY = 86400.0


def _entry(
    content: str = "a hypothesis",
    *,
    c_herd: float = 0.0,
    uncertainty: float = 1.0,
    oracle_count: int = 0,
    last_attested: date | None = None,
) -> FrontierEntry:
    return FrontierEntry(
        id="aaa00001-e29b-41d4-a716-446655440000",
        content=content,
        c_herd=c_herd,
        uncertainty=uncertainty,
        oracle_count=oracle_count,
        last_attested=last_attested,
    )


def test_render_frontier_builds_datatable_with_a_row_per_entry() -> None:
    entries = [_entry("h1", c_herd=0.2, uncertainty=0.8), _entry("h2", c_herd=0.9, uncertainty=0.1)]

    table = render_frontier(entries)

    assert isinstance(table, DataTable)
    assert [c.key for c in table.columns] == [
        "content",
        "c_herd",
        "uncertainty",
        "oracles",
        "last_attested",
    ]
    assert isinstance(table.rows, list)
    assert len(table.rows) == 2
    first = table.rows[0]
    assert isinstance(first, dict)
    assert first["content"] == "h1"
    assert first["uncertainty"] == 0.8


def test_render_frontier_empty_archive_builds_empty_table() -> None:
    table = render_frontier([])

    assert isinstance(table, DataTable)
    assert table.rows == []


def test_format_last_attested_is_never_for_unattested() -> None:
    assert _format_last_attested(None) == "never"


def test_format_last_attested_is_iso_date_for_attested() -> None:
    assert _format_last_attested(date(2033, 5, 18)) == "2033-05-18"


# --- The claim list ---


def _row(
    content: str = "a claim",
    *,
    c_herd: float = 0.0,
    contested: float = 0.0,
    oracle_count: int = 1,
    last_attested: date = date(2026, 12, 1),
    mine: bool = False,
) -> ClaimRow:
    return ClaimRow(
        id="aaa00001-e29b-41d4-a716-446655440000",
        content=content,
        c_herd=c_herd,
        contested=contested,
        oracle_count=oracle_count,
        last_attested=last_attested,
        mine=mine,
    )


def _claims(
    *rows: ClaimRow,
    since: ClaimWindow = ClaimWindow.MONTH,
    query: str = "",
    capped: bool = False,
) -> ClaimList:
    return ClaimList(since=since, query=query, rows=list(rows), capped=capped)


def _settings(*, half_life: float, question_limit: int) -> LoreSettings:
    base = make_settings()
    epistemics = base.epistemics.model_copy(update={"attestation_half_life": half_life})
    limits = base.limits.model_copy(update={"question": question_limit})
    return base.model_copy(update={"epistemics": epistemics, "limits": limits})


def _payload(
    claims: ClaimList | None = None, *, half_life: float = 90 * _DAY, question_limit: int = 10_000
) -> _Node:
    """The wire payload a host receives for the claim list."""
    app = render_observatory(
        claims if claims is not None else _claims(),
        settings=_settings(half_life=half_life, question_limit=question_limit),
        claims_tool=_CLAIMS_TOOL,
    )
    return app.to_json()


def _nodes(tree: object) -> Iterator[_Node]:
    """Every JSON object under ``tree``, depth first: components and actions alike."""
    if isinstance(tree, dict):
        node = cast("_Node", tree)
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(tree, list):
        for item in cast("list[object]", tree):
            yield from _nodes(item)


def _only(nodes: Iterable[_Node]) -> _Node:
    [node] = nodes
    return node


def _component(payload: _Node, kind: str) -> _Node:
    return _only(n for n in _nodes(payload["view"]) if n.get("type") == kind)


def _column(payload: _Node, key: str) -> _Node:
    return _only(c for c in _component(payload, "DataTable")["columns"] if c["key"] == key)


def _control(payload: _Node, name: str) -> _Node:
    """The input component bound to state key ``name``."""
    return _only(n for n in _nodes(payload["view"]) if n.get("name") == name)


def _classes(node: _Node) -> set[str]:
    return set(node.get("cssClass", "").split())


def _backend_calls(tree: object) -> list[_Node]:
    return [n for n in _nodes(tree) if n.get("action") == "toolCall"]


def _writes(tree: object, key: str) -> list[_Node]:
    """The actions under ``tree`` that set state key ``key``."""
    return [n for n in _nodes(tree) if n.get("action") == "setState" and n.get("key") == key]


def _one_shots(payload: _Node) -> list[_Node]:
    """What the timer started on mount runs each tick: one conditional one-shot per step."""
    return payload["view"]["onMount"]["onTick"]


def _send(payload: _Node) -> _Node:
    """The tick's one-shot that calls the backend."""
    return _only(shot for shot in _one_shots(payload) if _backend_calls(shot))


def _mark(payload: _Node) -> _Node:
    """The tick's one-shot that remembers the query it saw."""
    return _only(shot for shot in _one_shots(payload) if _writes(shot, "seen"))


def _then(shot: _Node) -> list[_Node]:
    """What a conditional one-shot runs once its condition held."""
    return _only(shot["onTick"])["onComplete"]


def _awaited(actions: Iterable[_Node]) -> Iterator[_Node]:
    """The actions a run of ``actions`` waits for, callbacks included.

    Starting a timer returns at once, so what that timer runs is not among them.
    """
    for action in actions:
        yield action
        if action.get("action") != "setInterval":
            for callback in ("onSuccess", "onError"):
                yield from _awaited(action.get(callback, []))


class _Guard(NamedTuple):
    """A guarded write, ``{{ a && b ? taken : kept }}``, taken apart."""

    conditions: set[str]
    taken: str
    kept: str


def _guard(write: _Node) -> _Guard:
    expression = write["value"].removeprefix("{{").removesuffix("}}")
    condition, _, branches = expression.partition("?")
    taken, _, kept = branches.partition(":")
    return _Guard({c.strip() for c in condition.split("&&")}, taken.strip(), kept.strip())


def _answer_writes(payload: _Node, key: str) -> list[_Node]:
    """How each backend call in the payload writes its answer into state key ``key``."""
    calls = _backend_calls(payload["view"])
    return [_only(_writes(call["onSuccess"], key)) for call in calls]


def _note(payload: _Node, *, when: str) -> _Node:
    """The note shown while state key ``when`` is truthy."""
    conditions = [n for n in _nodes(payload["view"]) if n.get("type") == "Condition"]
    case = _only(c for condition in conditions for c in condition["cases"] if c["when"] == when)
    return _only(case["children"])


def _window_label(payload: _Node, window: ClaimWindow) -> str:
    options = _control(payload, "since")["children"]
    return _only(o for o in options if o["value"] == window.value)["label"]


def test_table_rows_are_bound_to_state() -> None:
    claims = _claims(_row("the sky is blue", mine=True), _row("water is wet"))

    payload = _payload(claims)

    rows_binding = _component(payload, "DataTable")["rows"]
    assert isinstance(rows_binding, str)
    assert rows_binding.startswith("{{")
    assert "rows" in rows_binding
    assert payload["state"]["rows"] == claims.model_dump(mode="json")["rows"]


def test_initial_state_is_the_json_form_of_the_first_answer() -> None:
    claims = _claims(_row(), since=ClaimWindow.WEEK, query="sky", capped=True)

    state = _payload(claims)["state"]

    answer = claims.model_dump(mode="json")
    assert {key: state[key] for key in answer} == answer


def test_table_columns_read_the_keys_a_claims_answer_carries() -> None:
    payload = _payload(_claims(_row()))

    headers = {c["key"]: c["header"] for c in _component(payload, "DataTable")["columns"]}

    assert headers == {
        "content": "Claim",
        "c_herd": "Herd",
        "contested": "Contested",
        "oracle_count": "Oracles",
        "last_attested": "Attested",
    }
    assert headers.keys() <= payload["state"]["rows"][0].keys()


def test_every_column_sorts_by_its_header() -> None:
    columns = _component(_payload(), "DataTable")["columns"]

    assert all(c["sortable"] for c in columns)


def test_table_has_no_search_box_of_its_own() -> None:
    assert _component(_payload(), "DataTable")["search"] is False


def test_claim_cell_wraps() -> None:
    assert "whitespace-pre-wrap" in _column(_payload(), "content")["cellClass"].split()


def test_every_utility_class_is_one_the_renderer_stylesheet_defines() -> None:
    """Prefab ships a fixed stylesheet: a class it does not define styles nothing."""
    stylesheet = get_renderer_html("bundled")
    used = {
        name
        for node in _nodes(_payload()["view"])
        for key in ("cssClass", "cellClass")
        for name in str(node.get(key, "")).split()
    }

    assert used
    assert {n for n in used if not re.search(rf"\.{re.escape(n)}\s*\{{", stylesheet)} == set()


def test_time_dropdown_offers_the_five_windows() -> None:
    options = _control(_payload(), "since")["children"]

    assert [o["value"] for o in options] == [window.value for window in ClaimWindow]


def test_time_dropdown_calls_the_claims_backend_by_registered_name() -> None:
    dropdown = _control(_payload(), "since")

    call = _only(_backend_calls(dropdown["onChange"]))

    assert call["tool"] == _CLAIMS_TOOL
    assert call["arguments"] == {"since": "{{ since }}", "query": "{{ query }}"}


def test_time_dropdown_answer_replaces_the_rows_and_the_capped_flag() -> None:
    call = _only(_backend_calls(_control(_payload(), "since")["onChange"]))

    assert "$result.rows" in _only(_writes(call["onSuccess"], "rows"))["value"]
    assert "$result.capped" in _only(_writes(call["onSuccess"], "capped"))["value"]


def test_half_life_option_is_labelled_with_the_configured_days() -> None:
    payload = _payload(half_life=7776000.0)

    assert _window_label(payload, ClaimWindow.HALF_LIFE) == "90d half-life"


def test_half_life_option_keeps_a_fraction_of_a_day() -> None:
    payload = _payload(half_life=1.5 * _DAY)

    assert _window_label(payload, ClaimWindow.HALF_LIFE) == "1.5d half-life"


def test_half_life_option_names_an_infinite_half_life() -> None:
    payload = _payload(half_life=float("inf"))

    assert _window_label(payload, ClaimWindow.HALF_LIFE) == "∞ half-life"


def test_capped_list_says_it_holds_only_the_most_recent_claims() -> None:
    payload = _payload(_claims(_row(), capped=True))

    note = _note(payload, when="{{ capped }}")

    assert payload["state"]["capped"] is True
    assert "most recently attested" in note["content"]


def test_mine_switch_filters_rows_without_a_backend_call() -> None:
    payload = _payload(_claims(_row("mine", mine=True), _row("theirs")))

    switch = _control(payload, "mine")

    assert switch["type"] == "Switch"
    assert _backend_calls(switch) == []
    assert payload["state"]["mine"] is False
    table_rows = _component(payload, "DataTable")["rows"]
    assert table_rows == "{{ mine ? (rows | selectattr:mine) : rows }}"


def test_search_input_has_no_button_and_no_backend_call_of_its_own() -> None:
    payload = _payload()

    search = _control(payload, "query")

    assert search["type"] == "Input"
    assert _backend_calls(search) == []
    assert [n for n in _nodes(payload["view"]) if n.get("type") == "Button"] == []


def test_search_input_cannot_hold_a_query_the_backend_would_reject() -> None:
    """The backend caps the query at the question limit; a longer one would
    only fail there."""
    search = _control(_payload(question_limit=80), "query")

    assert search["maxLength"] == 80


def test_search_poller_runs_for_as_long_as_the_list_is_open() -> None:
    poller = _payload()["view"]["onMount"]

    assert poller["action"] == "setInterval"
    assert "count" not in poller
    assert "while" not in poller


def test_search_sends_only_a_query_that_held_still_for_a_tick() -> None:
    payload = _payload()

    send, mark = _send(payload), _mark(payload)

    # A one-shot runs its actions only if its condition holds when the tick starts.
    assert (send["count"], mark["count"]) == (1, 1)
    assert send["while"] == "{{ query == seen && query != sent }}"
    assert mark["while"] == "{{ query != seen }}"
    assert _only(_writes(mark, "seen"))["value"] == "{{ query }}"
    assert _one_shots(payload).index(send) < _one_shots(payload).index(mark)


def test_no_timer_tick_waits_for_a_backend_call() -> None:
    """A timer fires again while its tick is still waiting, whatever its count:
    a call awaited there goes out once per fire for as long as the answer takes."""
    payload = _payload()

    timers = [n for n in _nodes(payload["view"]) if n.get("action") == "setInterval"]

    assert _backend_calls(payload["view"]["onMount"])
    for timer in timers:
        awaited = _awaited(timer.get("onTick", []))
        assert [a for a in awaited if a.get("action") == "toolCall"] == []


def test_search_call_goes_out_once_per_send() -> None:
    send = _send(_payload())

    once = _only(send["onTick"])

    # A one-shot is done before it runs its completion, so that runs once. A
    # condition of its own would run the completion on the false branch too.
    assert (once["action"], once["count"]) == ("setInterval", 1)
    assert "while" not in once
    assert "onTick" not in once
    assert len(_backend_calls(once["onComplete"])) == 1


def test_search_calls_the_claims_backend_by_registered_name() -> None:
    call = _only(_backend_calls(_send(_payload())))

    assert call["tool"] == _CLAIMS_TOOL
    assert call["arguments"] == {"since": "{{ since }}", "query": "{{ query }}"}


def test_search_sends_nothing_while_the_query_is_unchanged() -> None:
    payload = _payload(_claims(query="sky"))

    state, send = payload["state"], _send(payload)

    # Nothing to send on open, and a sent query is recorded before the call
    # goes out, so a slow answer cannot make the next tick send it again.
    assert (state["seen"], state["sent"]) == ("sky", "sky")
    recorded = _only(_writes(_then(send), "sent"))
    assert recorded["value"] == "{{ query }}"
    call = _only(_backend_calls(send))
    assert _then(send).index(recorded) < _then(send).index(call)
    assert _backend_calls(payload["view"]["onMount"]) == [call]


def test_time_dropdown_records_the_query_it_sent() -> None:
    on_change = _control(_payload(), "since")["onChange"]

    recorded = _only(_writes(on_change, "sent"))

    assert recorded["value"] == "{{ query }}"
    assert on_change.index(recorded) < on_change.index(_only(_backend_calls(on_change)))


def test_rows_update_only_when_the_answer_matches_the_query_last_sent() -> None:
    """Matched against the query sent, not the one typed: an answer dropped
    because the input had moved on is never asked for again if the input
    moves back, since the poller sees nothing unsent."""
    writes = _answer_writes(_payload(), "rows")

    assert len(writes) == 2  # the dropdown's call and the search's
    for write in writes:
        guard = _guard(write)
        assert "$result.query == sent" in guard.conditions
        assert "$result.query == query" not in guard.conditions
        assert (guard.taken, guard.kept) == ("$result.rows", "rows")


def test_rows_update_only_when_the_answer_matches_the_current_window() -> None:
    writes = _answer_writes(_payload(), "rows")

    assert len(writes) == 2
    for write in writes:
        guard = _guard(write)
        assert "$result.since == since" in guard.conditions
        assert (guard.taken, guard.kept) == ("$result.rows", "rows")


def test_capped_flag_is_dropped_with_the_rows_of_a_stale_answer() -> None:
    payload = _payload()

    rows_writes, capped_writes = _answer_writes(payload, "rows"), _answer_writes(payload, "capped")

    for rows_write, capped_write in zip(rows_writes, capped_writes, strict=True):
        guard = _guard(capped_write)
        assert guard.conditions == _guard(rows_write).conditions
        assert (guard.taken, guard.kept) == ("$result.capped", "capped")


def test_list_opens_without_a_failure_note() -> None:
    assert _payload()["state"]["failed"] is False


def test_failed_request_says_the_rows_answer_an_earlier_one() -> None:
    """A failed call changes no rows: without a word, the controls would name
    a window and a query the rows below them do not answer."""
    payload = _payload()

    calls = _backend_calls(payload["view"])

    assert len(calls) == 2  # the dropdown's call and the search's
    for call in calls:
        assert _only(_writes(call["onError"], "failed"))["value"] is True
    assert "earlier" in _note(payload, when="{{ failed }}")["content"]


def test_failure_note_clears_only_with_the_rows_of_a_current_answer() -> None:
    payload = _payload()

    rows_writes, failed_writes = _answer_writes(payload, "rows"), _answer_writes(payload, "failed")

    for rows_write, failed_write in zip(rows_writes, failed_writes, strict=True):
        guard = _guard(failed_write)
        assert guard.conditions == _guard(rows_write).conditions
        assert (guard.taken, guard.kept) == ("false", "failed")


def test_theme_accent_is_the_logo_red() -> None:
    css = "\n".join(_payload()["css"])

    assert "--primary: #b51700" in css


def test_controls_share_one_row_with_the_search_first() -> None:
    row = _component(_payload(), "Row")

    assert [control.get("name") for control in row["children"]] == ["query", "since", "mine"]


def test_search_input_takes_the_width_the_other_controls_leave() -> None:
    payload = _payload()

    assert {"flex-1", "min-w-0"} <= _classes(_control(payload, "query"))
    assert {"w-32", "shrink-0"} <= _classes(_control(payload, "since"))
    assert "shrink-0" in _classes(_control(payload, "mine"))
