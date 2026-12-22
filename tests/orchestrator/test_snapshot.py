"""Epistemic snapshot tests: one ledger view read as herd state.

``test_retrieve.py`` and ``test_observe.py`` pin the snapshot through its
callers (decay, the fetch window, full-history aggregates); the tests here
cover what only the function itself can show.
"""

from math import exp, log

import pytest
from hypothesis import given
from hypothesis import strategies as st

from lore.orchestrator._snapshot import EpistemicSnapshot, contested_share, take_snapshot
from lore.repositories import AttestationRecord, LedgerView

from .conftest import make_attestation, make_math

_T = 2_000_000_000
_HOUR = 3600
_HALF_LIFE = 86400  # matches make_math's c_half_life

# From undecayed to decayed flat.
_age = st.integers(min_value=0, max_value=30 * _HALF_LIFE)
# What storage admits for c_oracle_discounted: the dogmatic endpoints included.
_signed_at_age = st.tuples(st.floats(min_value=-1.0, max_value=1.0), _age)
# What the pipeline writes: trust discounting keeps every row undogmatic.
_undogmatic_at_age = st.tuples(st.floats(min_value=-0.99, max_value=0.99), _age)


def _rows(*signed_at_age: tuple[float, int]) -> list[AttestationRecord]:
    return [make_attestation(c_oracle_discounted=c, timestamp=_T - age) for c, age in signed_at_age]


def _share(rows: list[AttestationRecord]) -> float:
    return contested_share(rows, math=make_math(), t_now=_T)


def test_snapshot_unattested_ledger_is_vacuous() -> None:
    view = LedgerView(rows=[], oracle_count=0, last_attested=None)

    snapshot = take_snapshot(view, math=make_math(), t_now=_T)

    assert snapshot == EpistemicSnapshot(c_herd=0.0, oracle_count=0, last_attested=None)


def test_contested_share_empty_ledger_is_zero() -> None:
    assert _share([]) == 0.0


@pytest.mark.parametrize("direction", [1.0, -1.0], ids=["belief", "disbelief"])
def test_contested_share_one_sided_ledger_is_zero(direction: float) -> None:
    """Agreement cancels nothing, however strong, stale, or negative it is."""
    rows = _rows((direction * 0.7, 0), (direction * 0.4, _HOUR), (direction * 0.2, 30 * _HOUR))

    assert _share(rows) == pytest.approx(0.0, abs=1e-12)


def test_contested_share_even_split_outranks_one_weak_dissenter() -> None:
    """A deadlock cancels all of what was said; a lone hedge against ten barely any."""
    even_split = _rows((0.5, 0), (-0.5, 0))
    one_weak_dissenter = _rows(*[(0.5, 0)] * 10, (-0.05, 0))

    assert _share(even_split) > _share(one_weak_dissenter)


def test_contested_share_own_reversal_reads_as_contested() -> None:
    """One oracle at +c, then at -c: the share reads rows, not who wrote them.

    Deliberate: the herd state is cancelled either way, so a reversal and a
    two-oracle dispute look alike here.
    """
    reversal = [
        make_attestation(c_oracle_discounted=0.6, timestamp=_T - _HOUR, oracle_id="oracle-1"),
        make_attestation(c_oracle_discounted=-0.6, timestamp=_T, oracle_id="oracle-1"),
    ]

    assert _share(reversal) > 0.0


def test_contested_share_dogmatic_row_ignores_an_undogmatic_dissenter() -> None:
    """Fusion keeps only dogmatic rows when one is present (Def. 12.5 Case I)."""
    assert _share(_rows((1.0, 0), (-0.5, 0))) == 0.0


def test_contested_share_opposed_dogmatic_rows_cancel_completely() -> None:
    assert _share(_rows((1.0, 0), (-1.0, 0))) == 1.0


def test_contested_share_dogmatic_majority_loses_twice_the_minority() -> None:
    assert _share(_rows((1.0, 0), (1.0, 0), (-1.0, 0))) == pytest.approx(2 / 3)


@given(signed_at_age=st.lists(_signed_at_age, max_size=8))
def test_contested_share_stays_in_the_unit_interval(signed_at_age: list[tuple[float, int]]) -> None:
    """The lower bound is the clamp's; the upper one is unclamped and informative."""
    assert 0.0 <= _share(_rows(*signed_at_age)) <= 1.0


@given(signed_at_age=st.lists(_undogmatic_at_age, max_size=8))
def test_contested_share_undogmatic_ledger_equals_the_cancelled_evidence_mass(
    signed_at_age: list[tuple[float, int]],
) -> None:
    """The share is the mass uncertainty maximization takes out of b and d.

    Independent derivation in evidence space (W = 2, a = 0.5): a decayed row
    of magnitude m carries evidence 2m / (1 - m). ACBF adds evidence, so with
    R for and S against, b = R / (R + S + 2) and d = S / (R + S + 2).
    Maximization (Eq. 3.27) removes min(b, d) from each. The never-negative
    property cannot see past the clamp; this one can.
    """
    evidence_for = evidence_against = 0.0
    for c, age in signed_at_age:
        magnitude = abs(c) * exp(-log(2) / _HALF_LIFE * age)
        evidence = 2 * magnitude / (1 - magnitude)
        if c > 0:
            evidence_for += evidence
        else:
            evidence_against += evidence
    cancelled = 2 * min(evidence_for, evidence_against) / (evidence_for + evidence_against + 2)

    assert _share(_rows(*signed_at_age)) == pytest.approx(cancelled, abs=1e-9)
