"""Epistemic snapshot tests: one ledger view read as herd state.

``test_retrieve.py`` and ``test_observe.py`` pin the snapshot through its
callers (decay, the fetch window, full-history aggregates); the tests here
cover what only the function itself can show.
"""

from lore.orchestrator._snapshot import EpistemicSnapshot, take_snapshot
from lore.repositories import LedgerView

from .conftest import make_math

_T = 2_000_000_000


def test_snapshot_unattested_ledger_is_vacuous() -> None:
    view = LedgerView(rows=[], oracle_count=0, last_attested=None)

    snapshot = take_snapshot(view, math=make_math(), t_now=_T)

    assert snapshot == EpistemicSnapshot(c_herd=0.0, oracle_count=0, last_attested=None)
