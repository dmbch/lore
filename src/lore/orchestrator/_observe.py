"""Observe read path: the uncertainty frontier and the claim list.

The frontier is the `limit` most recently created hypotheses, each enriched with
its decayed ECBF herd confidence and sorted by uncertainty descending: where the
herd knows least sits on top, so the next attestation lands where it moves the
needle most.

Recency-by-`created_at` is the spike's honest bound. The full feature revisits
the O(archive) fusion cost of a true archive-wide frontier (see TODO.md).

The claim list is the claims whose latest attestation falls inside a time
window, latest first, each with its herd confidence and contested share.
"""

from math import ceil, inf, isfinite
from typing import TYPE_CHECKING

from lore.domain import ClaimList, ClaimRow, ClaimWindow, DomainInvariantError, FrontierEntry
from lore.math import MathService
from lore.repositories import DecayWindow, Repositories

from ._snapshot import contested_share, take_snapshot

if TYPE_CHECKING:
    from lore.config import LoreSettings

FRONTIER_LIMIT = 25
CLAIM_LIMIT = 500

_DAY = 86400


async def frontier(
    *,
    repos: Repositories,
    math: MathService,
    settings: LoreSettings,
    limit: int,
    t_now: int,
) -> list[FrontierEntry]:
    """Return the current uncertainty frontier, most uncertain first.

    Fetches the newest `limit` hypotheses, fuses each hypothesis's ledger into a
    herd confidence scalar (decay + ECBF at read time), and sorts by uncertainty
    descending with id ascending as a deterministic tiebreak. The ledger fetch
    is decay-windowed; the view's full-history aggregates keep count and
    last_attested exact.
    """
    records = await repos.hypotheses.find_recent(limit=limit)
    if not records:
        return []

    window = DecayWindow(t_now=t_now, half_life=settings.epistemics.attestation_half_life)
    attestation_map = await repos.attestations.find_by_hypotheses(
        [r.id for r in records], window=window
    )

    entries: list[FrontierEntry] = []
    for record in records:
        snapshot = take_snapshot(attestation_map[record.id], math=math, t_now=t_now)
        entries.append(
            FrontierEntry(
                id=record.id,
                content=record.content,
                c_herd=snapshot.c_herd,
                uncertainty=math.compute_uncertainty(snapshot.c_herd),
                oracle_count=snapshot.oracle_count,
                last_attested=snapshot.last_attested,
            )
        )

    entries.sort(key=lambda e: (-e.uncertainty, e.id))
    return entries


async def claims(
    *,
    viewer: str,
    since: ClaimWindow,
    repos: Repositories,
    math: MathService,
    settings: LoreSettings,
    t_now: int,
    limit: int = CLAIM_LIMIT,
    query: str = "",
) -> ClaimList:
    """Return the claims last attested inside the `since` window, latest attestation first.

    One `limit` serves every window; the fetch asks for one claim more, so
    `capped` says the window held more than came back. The ledger fetch is
    full history: the contested share reads every row, and a claim is the
    viewer's (`mine`) when any row of it is theirs.

    `query` keeps the fetched claims whose text contains it, case and
    surrounding whitespace ignored; blank keeps all. It narrows after the cap,
    so `capped` still describes the window, and the answer echoes it verbatim.
    """
    cutoff = _cutoff(since, settings=settings, t_now=t_now)
    records = await repos.hypotheses.find_attested_since(cutoff, limit=limit + 1)
    capped = len(records) > limit
    needle = query.strip().casefold()
    records = [r for r in records[:limit] if needle in r.content.casefold()]

    ledger = await repos.attestations.find_by_hypotheses([r.id for r in records], window=None)

    rows: list[ClaimRow] = []
    for record in records:
        view = ledger[record.id]
        snapshot = take_snapshot(view, math=math, t_now=t_now)
        if snapshot.last_attested is None:
            # The index lists attested claims only and the ledger is append-only.
            msg = "claim listed without an attestation: the index and the ledger disagree"
            raise DomainInvariantError(msg)
        rows.append(
            ClaimRow(
                id=record.id,
                content=record.content,
                c_herd=snapshot.c_herd,
                contested=contested_share(view.rows, math=math, t_now=t_now),
                oracle_count=snapshot.oracle_count,
                last_attested=snapshot.last_attested,
                mine=any(a.oracle_id == viewer for a in view.rows),
            )
        )
    return ClaimList(since=since, query=query, rows=rows, capped=capped)


def _cutoff(since: ClaimWindow, *, settings: LoreSettings, t_now: int) -> int:
    """The earliest latest-attestation second the `since` window admits; 0 admits every row.

    An infinite half-life is the no-decay mode: one half-life back never ends.
    """
    match since:
        case ClaimWindow.DAY:
            span = float(_DAY)
        case ClaimWindow.WEEK:
            span = 7.0 * _DAY
        case ClaimWindow.MONTH:
            span = 30.0 * _DAY
        case ClaimWindow.HALF_LIFE:
            span = settings.epistemics.attestation_half_life
        case ClaimWindow.ALL:
            span = inf
    return ceil(t_now - span) if isfinite(span) else 0
