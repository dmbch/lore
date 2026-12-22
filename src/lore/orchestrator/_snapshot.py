"""Epistemic snapshot: a ledger view read as herd state at one instant."""

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import NamedTuple

from lore.domain import EvidenceInput
from lore.math import MathService
from lore.repositories import AttestationRecord, LedgerView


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
    return EpistemicSnapshot(
        c_herd=math.compute_confidence(attestations=_evidence(view.rows), t_now=t_now),
        oracle_count=view.oracle_count,
        last_attested=(
            datetime.fromtimestamp(view.last_attested, tz=UTC).date()
            if view.last_attested is not None
            else None
        ),
    )


def contested_share(rows: Sequence[AttestationRecord], *, math: MathService, t_now: int) -> float:
    """The share of the fused opinion's unit mass that disagreement in ``rows`` cancelled.

    What the rows would carry had they all pulled one way, minus what the herd
    kept: 2 * min(b, d) of the fused opinion before uncertainty maximization
    (Eq. 3.27), the mass that step moves into u. A mass, not a ratio of the
    disagreement: it grows as both sides say more and shrinks as one side
    outweighs the other. Decay takes it to zero in the end, but not steadily:
    strong rows lose evidence faster than weak ones, so an untouched ledger
    can read more contested before it reads less.
    """
    signed = _evidence(rows)
    unsigned = [
        EvidenceInput(c_oracle_discounted=abs(e.c_oracle_discounted), timestamp=e.timestamp)
        for e in signed
    ]
    kept = abs(math.compute_confidence(attestations=signed, t_now=t_now))
    # The two fusions round independently, so a one-sided ledger can land a
    # few ULPs below its exact zero.
    return max(0.0, math.compute_confidence(attestations=unsigned, t_now=t_now) - kept)


def _evidence(rows: Sequence[AttestationRecord]) -> list[EvidenceInput]:
    return [
        EvidenceInput(c_oracle_discounted=a.c_oracle_discounted, timestamp=a.timestamp)
        for a in rows
    ]
