"""Guard halt must not reopen the book on the next day.

Default post_halt_flat=1 models the live guard state: after a daily halt the
book is flat for the next bar. K=0 keeps the old reopen-next-day model.
"""
import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import prop_guarded_mc as pg  # noqa: E402


class _Rng:
    def __init__(self, idx):
        self.idx = list(idx)
        self.calls = 0

    def integers(self, lo, hi):
        v = self.idx[self.calls]
        self.calls += 1
        return v


def _args(**kw):
    a = SimpleNamespace(
        mode="slipped", halt=-0.024, slip=0.004, daily=-0.99, total=-0.10,
        total_mode="underwater", consistency=0.50, max_days=2, block=1,
    )
    a.__dict__.update(kw)
    return a


def test_guard_halts_day_then_skips_next_day_by_default():
    rng = _Rng([0, 1])
    acct = pg._Acct()
    out, days = pg.run_step(0.50, np.array([-0.05, 0.10, 0.0]), rng, _args(), acct=acct)
    assert (out, days) == ("timeout", 2)
    assert acct.equity == pytest.approx((1 - 0.028), abs=1e-9)


def test_explicit_zero_restores_reopen_next_day():
    rng = _Rng([0, 1])
    acct = pg._Acct()
    out, days = pg.run_step(0.50, np.array([-0.05, 0.10, 0.0]), rng,
                            _args(post_halt_flat=0), acct=acct)
    assert (out, days) == ("timeout", 2)
    assert acct.equity == pytest.approx((1 - 0.028) * 1.10, abs=1e-9)
