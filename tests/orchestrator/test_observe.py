"""Observe read-path tests: the uncertainty frontier.

``observe.frontier`` fetches the most recently created hypotheses, enriches each
with its decayed ECBF herd confidence, and sorts by uncertainty descending. The
domain claim under test: the frontier surfaces where the herd knows least, so a
centaur's next attestation lands where it moves the needle most.

Single attestation at ``t_now`` (no decay) collapses to ``c_herd ==
c_oracle_discounted`` (ECBF of one opinion is that opinion), which keeps these
tests deterministic without hand-computing the fusion. The decay tests age that
single attestation by exactly one half-life, halving the belief mass
(``exp(-λ · t_half) = 0.5``, docs/logic.md "Decay").

``observe.claims`` lists the claims whose latest attestation falls inside a
time window, latest first, each with its herd confidence and contested share.
The window tests put one claim on the cutoff second and one a second past it,
so a wrong cutoff moves a claim across the boundary.
"""

import time
from datetime import date

import pytest
from pydantic import ValidationError

from lore.config import LoreSettings
from lore.domain import (
    ArchivistOutput,
    ClaimList,
    ClaimWindow,
    DomainInvariantError,
    FrontierEntry,
)
from lore.math import EpistemicsConfig
from lore.orchestrator import Orchestrator
from lore.orchestrator._observe import FRONTIER_LIMIT, claims, frontier
from lore.providers import Providers
from lore.repositories import (
    AttestationRecord,
    HypothesisRecord,
    Repositories,
)

from .conftest import (
    StubAttestations,
    StubCache,
    StubCompletion,
    StubEmbedder,
    StubHypotheses,
    StubPool,
    StubRequests,
    instrumented,
    make_attestation,
    make_interpreter_output,
    make_math,
    make_settings,
    raise_internal_validation_error,
)

_T = 2_000_000_000
_HALF_LIFE = 86400  # matches make_math's c_half_life


def _record(id: str, content: str = "claim") -> HypothesisRecord:
    return HypothesisRecord.model_construct(id=id, content=content, created_at=_T)


def _repos(
    records: list[HypothesisRecord],
    by_hypotheses: dict[str, list[AttestationRecord]] | None = None,
) -> Repositories:
    return Repositories(
        hypotheses=StubHypotheses(recent=records),
        attestations=StubAttestations(by_hypotheses=by_hypotheses),
        requests=StubRequests(),
        cache=StubCache(),
    )


async def test_frontier_empty_archive_returns_empty() -> None:
    entries = await frontier(
        repos=_repos([]), math=make_math(), settings=make_settings(), limit=10, t_now=_T
    )
    assert entries == []


async def test_frontier_unattested_hypothesis_is_fully_uncertain() -> None:
    """No attestations means vacuous: c_herd = 0.0, uncertainty = 1.0."""
    record = _record("aaa00001-e29b-41d4-a716-446655440000")
    entries = await frontier(
        repos=_repos([record]), math=make_math(), settings=make_settings(), limit=10, t_now=_T
    )

    assert len(entries) == 1
    entry = entries[0]
    assert entry.c_herd == 0.0
    assert entry.uncertainty == 1.0
    assert entry.oracle_count == 0
    assert entry.last_attested is None


async def test_frontier_sorts_most_uncertain_first() -> None:
    """Most uncertain (smallest |c_herd|) leads; the frontier points at ignorance."""
    low = _record("aaa00001-e29b-41d4-a716-446655440000", "well known")
    mid = _record("aaa00002-e29b-41d4-a716-446655440000", "partly known")
    high = _record("aaa00003-e29b-41d4-a716-446655440000", "barely known")

    by_hypotheses = {
        low.id: [make_attestation(hypothesis_id=low.id, c_oracle_discounted=0.9, timestamp=_T)],
        mid.id: [make_attestation(hypothesis_id=mid.id, c_oracle_discounted=0.5, timestamp=_T)],
        high.id: [make_attestation(hypothesis_id=high.id, c_oracle_discounted=0.2, timestamp=_T)],
    }
    # find_recent order is deliberately not the sorted order.
    repos = _repos([low, mid, high], by_hypotheses=by_hypotheses)

    entries = await frontier(
        repos=repos, math=make_math(), settings=make_settings(), limit=10, t_now=_T
    )

    assert [e.id for e in entries] == [high.id, mid.id, low.id]
    assert [e.uncertainty for e in entries] == sorted(
        (e.uncertainty for e in entries), reverse=True
    )
    # Single attestation at t_now: c_herd collapses to c_oracle_discounted.
    assert entries[0].c_herd == pytest.approx(0.2)
    assert entries[2].c_herd == pytest.approx(0.9)
    assert entries[0].oracle_count == 1
    # _T = 2_000_000_000 epoch seconds is 2033-05-18 UTC: the newest
    # attestation surfaces as a calendar date, same idiom as SearchResult.
    assert entries[0].last_attested == date(2033, 5, 18)


async def test_frontier_decays_stale_attestations() -> None:
    """One half-life of age halves the herd signal: c 0.8 → 0.4, u 0.2 → 0.6."""
    record = _record("aaa00001-e29b-41d4-a716-446655440000")
    by_hypotheses = {
        record.id: [
            make_attestation(
                hypothesis_id=record.id, c_oracle_discounted=0.8, timestamp=_T - _HALF_LIFE
            )
        ]
    }
    repos = _repos([record], by_hypotheses=by_hypotheses)

    entries = await frontier(
        repos=repos, math=make_math(), settings=make_settings(), limit=10, t_now=_T
    )

    assert entries[0].c_herd == pytest.approx(0.4)
    assert entries[0].uncertainty == pytest.approx(0.6)


async def test_frontier_ignores_rows_beyond_decay_window() -> None:
    """Rows older than 5 half-lives leave the fusion; the summary sees them.

    The stale row (10 half-lives old, c 0.9) would still contribute ~9e-4
    after decay, so its absence pins the fetch cutoff, not the decay
    algebra. The fresh row alone gives c_herd = 0.3 exactly.
    oracle_count and last_attested stay full-history: the oracle whose
    only row aged out still counts, so this hypothesis is stale, not
    unattested.
    """
    record = _record("aaa00001-e29b-41d4-a716-446655440000")
    by_hypotheses = {
        record.id: [
            make_attestation(
                hypothesis_id=record.id, c_oracle_discounted=0.9, timestamp=_T - 10 * _HALF_LIFE
            ),
            make_attestation(
                hypothesis_id=record.id,
                c_oracle_discounted=0.3,
                timestamp=_T,
                oracle_id="oracle-2",
            ),
        ]
    }
    repos = _repos([record], by_hypotheses=by_hypotheses)

    entries = await frontier(
        repos=repos, math=make_math(), settings=make_settings(), limit=10, t_now=_T
    )

    assert abs(entries[0].c_herd - 0.3) < 1e-9
    assert entries[0].oracle_count == 2
    assert entries[0].last_attested == date(2033, 5, 18)


async def test_frontier_breaks_uncertainty_ties_by_id_ascending() -> None:
    """Equal uncertainty resolves by id ascending: deterministic ordering."""
    later_id = _record("bbb00001-e29b-41d4-a716-446655440000")
    earlier_id = _record("aaa00001-e29b-41d4-a716-446655440000")
    # Both unattested => both uncertainty 1.0; find_recent yields them id-descending.
    repos = _repos([later_id, earlier_id])

    entries = await frontier(
        repos=repos, math=make_math(), settings=make_settings(), limit=10, t_now=_T
    )

    assert [e.id for e in entries] == [earlier_id.id, later_id.id]


def _providers() -> Providers:
    return Providers(
        embedder=StubEmbedder(),
        interpreter=StubCompletion(make_interpreter_output()),
        archivist=StubCompletion(ArchivistOutput(reasoning="r", answer="a")),
    )


async def test_orchestrator_frontier_returns_entries_from_session() -> None:
    """Orchestrator.frontier opens a session and returns enriched entries."""
    record = _record("aaa00001-e29b-41d4-a716-446655440000", "a claim")
    orchestrator = Orchestrator(
        pool=StubPool(_repos([record])),
        providers=_providers(),
        math=make_math(),
        settings=make_settings(),
    )

    entries = await orchestrator.frontier()

    assert len(entries) == 1
    assert isinstance(entries[0], FrontierEntry)
    assert entries[0].content == "a claim"
    assert entries[0].uncertainty == 1.0


async def test_orchestrator_frontier_threads_wall_clock_into_decay() -> None:
    """An attestation one half-life old arrives halved: t_now is the wall clock.

    Loose tolerance absorbs the seconds between building the attestation and
    the orchestrator reading its own clock; it still rules out t_now=0
    (negative dt clamps, c_herd stays 0.8) and t_now far future (decays to ~0).
    """
    record = _record("aaa00001-e29b-41d4-a716-446655440000")
    aged = make_attestation(
        hypothesis_id=record.id,
        c_oracle_discounted=0.8,
        timestamp=int(time.time()) - _HALF_LIFE,
    )
    orchestrator = Orchestrator(
        pool=StubPool(_repos([record], by_hypotheses={record.id: [aged]})),
        providers=_providers(),
        math=make_math(),
        settings=make_settings(),
    )

    entries = await orchestrator.frontier()

    assert entries[0].c_herd == pytest.approx(0.4, abs=1e-3)
    assert entries[0].uncertainty == pytest.approx(0.6, abs=1e-3)


async def test_orchestrator_frontier_default_limit_is_frontier_limit() -> None:
    """The default bound is the module constant, threaded to find_recent."""
    records = [
        _record(f"aaa{i:05d}-e29b-41d4-a716-446655440000", f"claim {i}")
        for i in range(FRONTIER_LIMIT + 5)
    ]
    orchestrator = Orchestrator(
        pool=StubPool(_repos(records)),
        providers=_providers(),
        math=make_math(),
        settings=make_settings(),
    )

    entries = await orchestrator.frontier()

    assert len(entries) == FRONTIER_LIMIT


async def test_orchestrator_frontier_wraps_internal_validation_error_as_domain_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same masking contract as consult: FrontierEntry construction is internal.

    A raw pydantic ValidationError escaping the orchestrator would reach
    fastmcp's echo arm, bypassing masking; the wrap keeps the cause for
    operators and the payload off the wire.
    """
    monkeypatch.setattr(
        "lore.orchestrator._observe.FrontierEntry",
        raise_internal_validation_error,
    )
    orchestrator = Orchestrator(
        pool=StubPool(_repos([_record("aaa00001-e29b-41d4-a716-446655440000")])),
        providers=_providers(),
        math=make_math(),
        settings=make_settings(),
    )

    with pytest.raises(DomainInvariantError) as exc_info:
        await orchestrator.frontier()

    assert isinstance(exc_info.value.__cause__, ValidationError)


# ---------------------------------------------------------------------------
# The claim list
# ---------------------------------------------------------------------------

_DAY = 86400
_VIEWER = "viewer"


def _id(n: int) -> str:
    return f"aaa{n:05d}-e29b-41d4-a716-446655440000"


def _claim_repos(
    records: list[HypothesisRecord], ledger: dict[str, list[AttestationRecord]]
) -> Repositories:
    """Seed both stubs from one ledger, so the latest-attestation index cannot drift from it."""
    return Repositories(
        hypotheses=StubHypotheses(
            attested=[(r, max(a.timestamp for a in ledger[r.id])) for r in records]
        ),
        attestations=StubAttestations(by_hypotheses=ledger),
        requests=StubRequests(),
        cache=StubCache(),
    )


def _attested_at(*timestamps: int) -> Repositories:
    """One claim per timestamp, ids counting from 1, each attested once."""
    records = [_record(_id(n)) for n in range(1, len(timestamps) + 1)]
    ledger = {
        r.id: [make_attestation(hypothesis_id=r.id, timestamp=t)]
        for r, t in zip(records, timestamps, strict=True)
    }
    return _claim_repos(records, ledger)


def _settings(*, half_life: float) -> LoreSettings:
    base = make_settings()
    epistemics = EpistemicsConfig(
        attestation_half_life=half_life,
        trust_half_life=base.epistemics.trust_half_life,
        maturity_k=base.epistemics.maturity_k,
    )
    return base.model_copy(update={"epistemics": epistemics})


async def _claims(
    repos: Repositories,
    *,
    since: ClaimWindow = ClaimWindow.ALL,
    settings: LoreSettings | None = None,
    limit: int = 10,
    query: str = "",
) -> ClaimList:
    return await claims(
        viewer=_VIEWER,
        since=since,
        repos=repos,
        math=make_math(),
        settings=settings or make_settings(),
        t_now=_T,
        limit=limit,
        query=query,
    )


def _ids(listed: ClaimList) -> list[str]:
    return [row.id for row in listed.rows]


async def test_claims_half_life_window_follows_the_configured_half_life() -> None:
    """The cutoff is one configured half-life back, inclusive; reconfigure and it moves."""
    repos = _attested_at(_T - _HALF_LIFE, _T - _HALF_LIFE - 1)

    listed = await _claims(repos, since=ClaimWindow.HALF_LIFE)
    doubled = await _claims(
        repos, since=ClaimWindow.HALF_LIFE, settings=_settings(half_life=2.0 * _HALF_LIFE)
    )

    assert _ids(listed) == [_id(1)]
    assert _ids(doubled) == [_id(1), _id(2)]


async def test_claims_half_life_window_rounds_a_fractional_half_life_inward() -> None:
    """Timestamps are whole seconds: 1.5 s back admits 1 s of age, not 2."""
    repos = _attested_at(_T - 1, _T - 2)

    listed = await _claims(repos, since=ClaimWindow.HALF_LIFE, settings=_settings(half_life=1.5))

    assert _ids(listed) == [_id(1)]


async def test_claims_half_life_window_without_decay_has_no_cutoff() -> None:
    """An infinite half-life is the no-decay deployment: one half-life back is forever."""
    repos = _attested_at(0)

    listed = await _claims(
        repos, since=ClaimWindow.HALF_LIFE, settings=_settings(half_life=float("inf"))
    )

    assert _ids(listed) == [_id(1)]


@pytest.mark.parametrize(
    ("since", "span"),
    [(ClaimWindow.DAY, _DAY), (ClaimWindow.WEEK, 7 * _DAY), (ClaimWindow.MONTH, 30 * _DAY)],
    ids=["day", "week", "month"],
)
async def test_claims_fixed_window_lists_only_claims_attested_within_its_span(
    since: ClaimWindow, span: int
) -> None:
    repos = _attested_at(_T - span, _T - span - 1)

    listed = await _claims(repos, since=since)

    assert _ids(listed) == [_id(1)]


async def test_claims_all_window_lists_a_claim_however_old() -> None:
    repos = _attested_at(0)

    listed = await _claims(repos, since=ClaimWindow.ALL)

    assert _ids(listed) == [_id(1)]


async def test_claims_empty_window_has_no_rows_and_is_not_capped() -> None:
    repos = _attested_at(_T - _DAY - 1)

    listed = await _claims(repos, since=ClaimWindow.DAY)

    assert listed == ClaimList(since=ClaimWindow.DAY, query="", rows=[], capped=False)


async def test_claims_claim_listed_without_a_ledger_row_is_a_lore_bug() -> None:
    """The index lists attested claims only and the ledger is append-only, so a
    listed claim without a row means the two disagree."""
    repos = Repositories(
        hypotheses=StubHypotheses(attested=[(_record(_id(1)), _T)]),
        attestations=StubAttestations(by_hypotheses={}),
        requests=StubRequests(),
        cache=StubCache(),
    )

    with pytest.raises(DomainInvariantError, match="without an attestation"):
        await _claims(repos)


async def test_claims_window_over_the_limit_is_capped_at_the_limit() -> None:
    repos = _attested_at(_T - 3, _T - 2, _T - 1, _T)

    listed = await _claims(repos, limit=3)

    assert listed.capped
    assert _ids(listed) == [_id(4), _id(3), _id(2)]


async def test_claims_window_holding_exactly_the_limit_is_not_capped() -> None:
    repos = _attested_at(_T - 2, _T - 1, _T)

    listed = await _claims(repos, limit=3)

    assert not listed.capped
    assert len(listed.rows) == 3


async def test_claims_keeps_the_latest_attested_claim_first() -> None:
    """Repository order stands: neither id nor uncertainty reorders the list."""
    settled = _record(_id(1), "settled, attested long ago")
    torn = _record(_id(2), "barely known, attested in between")
    fresh = _record(_id(3), "partly known, attested just now")
    ledger = {
        settled.id: [
            make_attestation(hypothesis_id=settled.id, c_oracle_discounted=0.9, timestamp=_T - 20)
        ],
        torn.id: [
            make_attestation(hypothesis_id=torn.id, c_oracle_discounted=0.1, timestamp=_T - 10)
        ],
        fresh.id: [make_attestation(hypothesis_id=fresh.id, c_oracle_discounted=0.5, timestamp=_T)],
    }

    listed = await _claims(_claim_repos([settled, torn, fresh], ledger))

    assert _ids(listed) == [fresh.id, torn.id, settled.id]


async def test_claims_row_carries_the_herd_state() -> None:
    """A disputed claim reads as contested, a one-sided one does not.

    Single attestation at t_now: c_herd collapses to c_oracle_discounted. The
    even split cancels to c_herd = 0 and leaves its certainty as contested.
    """
    disputed = _record(_id(1), "disputed")
    one_sided = _record(_id(2), "one-sided")
    ledger = {
        disputed.id: [
            make_attestation(hypothesis_id=disputed.id, c_oracle_discounted=0.5, timestamp=_T),
            make_attestation(
                hypothesis_id=disputed.id,
                c_oracle_discounted=-0.5,
                timestamp=_T,
                oracle_id="oracle-2",
            ),
        ],
        one_sided.id: [
            make_attestation(hypothesis_id=one_sided.id, c_oracle_discounted=0.6, timestamp=_T - 1)
        ],
    }

    listed = await _claims(_claim_repos([disputed, one_sided], ledger))

    by_content = {row.content: row for row in listed.rows}
    assert by_content["disputed"].c_herd == pytest.approx(0.0, abs=1e-12)
    assert by_content["disputed"].contested > 0.0
    assert by_content["disputed"].oracle_count == 2
    assert by_content["one-sided"].c_herd == pytest.approx(0.6, abs=1e-4)
    assert by_content["one-sided"].contested == 0.0
    assert by_content["one-sided"].oracle_count == 1
    # _T is 2033-05-18 UTC, and so is the second before it.
    assert by_content["one-sided"].last_attested == date(2033, 5, 18)


async def test_claims_contested_share_counts_dissent_beyond_the_decay_window() -> None:
    """The ledger fetch is full history, unlike the frontier's decay-windowed one.

    The dissent is 10 half-lives old: past the 5-half-life fetch window, yet
    still carrying about 9e-4 of mass against the fresh row. A windowed fetch
    would drop it and report exactly 0.
    """
    record = _record(_id(1))
    ledger = {
        record.id: [
            make_attestation(
                hypothesis_id=record.id, c_oracle_discounted=-0.9, timestamp=_T - 10 * _HALF_LIFE
            ),
            make_attestation(
                hypothesis_id=record.id,
                c_oracle_discounted=0.3,
                timestamp=_T,
                oracle_id="oracle-2",
            ),
        ]
    }

    listed = await _claims(_claim_repos([record], ledger))

    assert listed.rows[0].contested > 1e-4


async def test_claims_marks_only_the_viewers_claims_as_mine() -> None:
    """Any ledger row by the viewer makes the claim theirs, however old.

    The viewer spoke first and long ago (past the decay window); another
    oracle's newer row on the same claim does not unmark it.
    """
    theirs = _record(_id(1), "the viewer attested it, then another oracle did")
    not_theirs = _record(_id(2), "only other oracles attested it")
    ledger = {
        theirs.id: [
            make_attestation(
                hypothesis_id=theirs.id, timestamp=_T - 10 * _HALF_LIFE, oracle_id=_VIEWER
            ),
            make_attestation(hypothesis_id=theirs.id, timestamp=_T, oracle_id="oracle-2"),
        ],
        not_theirs.id: [
            make_attestation(hypothesis_id=not_theirs.id, timestamp=_T - 1, oracle_id="oracle-2"),
            make_attestation(hypothesis_id=not_theirs.id, timestamp=_T, oracle_id="oracle-3"),
        ],
    }

    listed = await _claims(_claim_repos([theirs, not_theirs], ledger))

    assert {row.id: row.mine for row in listed.rows} == {theirs.id: True, not_theirs.id: False}


def _two_claims() -> Repositories:
    grpc = _record(_id(1), "The gateway speaks gRPC")
    ledger_store = _record(_id(2), "Postgres holds the ledger")
    ledger = {
        grpc.id: [make_attestation(hypothesis_id=grpc.id, timestamp=_T)],
        ledger_store.id: [make_attestation(hypothesis_id=ledger_store.id, timestamp=_T - 1)],
    }
    return _claim_repos([grpc, ledger_store], ledger)


async def test_claims_query_matches_claim_text_regardless_of_case() -> None:
    listed = await _claims(_two_claims(), query="SPEAKS grpc")

    assert _ids(listed) == [_id(1)]


async def test_claims_query_ignores_surrounding_whitespace() -> None:
    """A trailing space mid-typing must not empty the list."""
    listed = await _claims(_two_claims(), query=" gateway ")

    assert _ids(listed) == [_id(1)]


@pytest.mark.parametrize("query", ["", "   "], ids=["empty", "whitespace"])
async def test_claims_blank_query_matches_everything(query: str) -> None:
    listed = await _claims(_two_claims(), query=query)

    assert _ids(listed) == [_id(1), _id(2)]


async def test_claims_answer_echoes_the_query_verbatim() -> None:
    """Unstripped, case kept: the UI compares the echo to what it sent."""
    listed = await _claims(_two_claims(), query="  GRPC ")

    assert listed.query == "  GRPC "


async def test_claims_capped_describes_the_window_not_the_query() -> None:
    """Two claims in the window, a limit of one: capped, whatever the query leaves."""
    kept = await _claims(_two_claims(), limit=1, query="gateway")
    emptied = await _claims(_two_claims(), limit=1, query="no such text")
    uncapped = await _claims(_two_claims(), limit=2, query="no such text")

    assert (len(kept.rows), kept.capped) == (1, True)
    assert (len(emptied.rows), emptied.capped) == (0, True)
    assert (len(uncapped.rows), uncapped.capped) == (0, False)


def _claims_orchestrator(repos: Repositories) -> Orchestrator:
    return Orchestrator(
        pool=StubPool(repos), providers=_providers(), math=make_math(), settings=make_settings()
    )


async def test_orchestrator_claims_answers_for_the_viewer_and_the_query() -> None:
    """Orchestrator.claims opens a session and threads the oracle and the query through."""
    now = int(time.time())
    theirs = _record(_id(1), "The gateway speaks gRPC")
    not_theirs = _record(_id(2), "The gateway speaks gRPC over HTTP/2")
    unmatched = _record(_id(3), "Postgres holds the ledger")
    ledger = {
        theirs.id: [
            make_attestation(hypothesis_id=theirs.id, timestamp=now - 60, oracle_id=_VIEWER)
        ],
        not_theirs.id: [make_attestation(hypothesis_id=not_theirs.id, timestamp=now - 120)],
        unmatched.id: [
            make_attestation(hypothesis_id=unmatched.id, timestamp=now - 180, oracle_id=_VIEWER)
        ],
    }
    orchestrator = _claims_orchestrator(_claim_repos([theirs, not_theirs, unmatched], ledger))

    listed = await orchestrator.claims(oracle_id=_VIEWER, since=ClaimWindow.DAY, query="grpc")

    assert listed.since is ClaimWindow.DAY
    assert listed.query == "grpc"
    assert [(row.id, row.mine) for row in listed.rows] == [
        (theirs.id, True),
        (not_theirs.id, False),
    ]


async def test_orchestrator_claims_threads_wall_clock_into_the_window_cutoff() -> None:
    """The day window ends a day before the wall clock.

    A claim attested an hour ago is in, one attested two days ago is out:
    t_now=0 would list both, a far-future t_now neither.
    """
    now = int(time.time())
    orchestrator = _claims_orchestrator(_attested_at(now - 3600, now - 2 * _DAY))

    listed = await orchestrator.claims(oracle_id=_VIEWER, since=ClaimWindow.DAY)

    assert _ids(listed) == [_id(1)]


async def test_orchestrator_claims_wraps_internal_validation_error_as_domain_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same masking contract as consult: ClaimRow construction is internal."""
    monkeypatch.setattr("lore.orchestrator._observe.ClaimRow", raise_internal_validation_error)
    orchestrator = _claims_orchestrator(_attested_at(int(time.time())))

    with pytest.raises(DomainInvariantError) as exc_info:
        await orchestrator.claims(oracle_id=_VIEWER, since=ClaimWindow.DAY)

    assert isinstance(exc_info.value.__cause__, ValidationError)


async def test_orchestrator_claims_span_carries_the_oracle_and_not_the_query() -> None:
    """The oracle id is on the span, as on consult's. The query is the oracle's
    own words and stays out of telemetry."""
    with instrumented() as (_, spans, _events):
        orchestrator = _claims_orchestrator(_two_claims())
        await orchestrator.claims(
            oracle_id="sub-of-the-oracle", since=ClaimWindow.ALL, query="gateway"
        )

    span = next(s for s in spans.get_finished_spans() if s.name == "lore.claims")
    assert span.attributes is not None
    assert span.attributes["oracle_id"] == "sub-of-the-oracle"
    assert "gateway" not in list(span.attributes.values())
