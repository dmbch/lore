"""Observe read path: the current uncertainty frontier.

The frontier is the `limit` most recently created hypotheses, each enriched with
its decayed ECBF herd confidence and sorted by uncertainty descending: where the
herd knows least sits on top, so the next attestation lands where it moves the
needle most.

Recency-by-`created_at` is the spike's honest bound. The full feature revisits
the O(archive) fusion cost of a true archive-wide frontier (see TODO.md).
"""

from typing import TYPE_CHECKING

from lore.domain import FrontierEntry
from lore.math import MathService
from lore.repositories import DecayWindow, Repositories

from ._snapshot import take_snapshot

if TYPE_CHECKING:
    from lore.config import LoreSettings

FRONTIER_LIMIT = 25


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
