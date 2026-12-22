"""Epistemic snapshot: a ledger view read as herd state at one instant."""

from datetime import UTC, date, datetime
from typing import NamedTuple

from lore.domain import EvidenceInput
from lore.math import MathService
from lore.repositories import LedgerView


class EpistemicSnapshot(NamedTuple):
    c_herd: float
    oracle_count: int
    last_attested: date | None


def take_snapshot(view: LedgerView, *, math: MathService, t_now: int) -> EpistemicSnapshot:
    """Fuse the view's rows (decay + ECBF) and carry its aggregates over.

    ``c_herd`` sees only the rows the caller fetched; ``oracle_count`` and
    ``last_attested`` are the view's full-history aggregates, so a windowed
    fetch leaves them exact.
    """
    evidence = [
        EvidenceInput(c_oracle_discounted=a.c_oracle_discounted, timestamp=a.timestamp)
        for a in view.rows
    ]
    return EpistemicSnapshot(
        c_herd=math.compute_confidence(attestations=evidence, t_now=t_now),
        oracle_count=view.oracle_count,
        last_attested=(
            datetime.fromtimestamp(view.last_attested, tz=UTC).date()
            if view.last_attested is not None
            else None
        ),
    )
