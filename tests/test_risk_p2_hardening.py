"""Regression tests for P2 risk model hardening, cleanup, and parity."""
from datetime import datetime, timezone
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))


def test_guard_tick_escalates_daily_latch_to_total_and_reflattens(tmp_path, monkeypatch):
    """If a daily halt is latched today and residual exposure breaches TOTAL,
    guard_tick must upgrade the halt file to 'total' and re-run flatten_all."""
    import fix_runner as F
    import prop_guard as PG

    halt_file = tmp_path / 'trading_halt.json'
    today = PG._trading_day(datetime.now(timezone.utc))
    F._atomic_write_json(halt_file, {
        'kind': 'daily', 'day': today, 'dd': -0.025, 'equity': 97500.0,
    })

    monkeypatch.setattr(F, 'GUARD_ENABLED', True)
    monkeypatch.setattr(F, 'HALT_FILE', str(halt_file))
    monkeypatch.setattr(F, 'GUARD_DAILY_LIM', 0.03)
    monkeypatch.setattr(F, 'GUARD_TOTAL_LIM', 0.10)
    monkeypatch.setattr(F, 'GUARD_FRACTION', 0.80)
    monkeypatch.setattr(F, '_guard_equity', lambda adapters: (91500.0, 91500.0))
    monkeypatch.setattr(PG, 'update', lambda nav, balance=None: {
        'day_anchor': 99000.0,
        'day_low': 91500.0,
        'anchor_nav': 100000.0,
        'peak_low': 91500.0,
    })

    flattened = []
    monkeypatch.setattr(
        F, 'flatten_all',
        lambda state, adapters, live, reason, preserve_signal=False: flattened.append(
            (reason, preserve_signal)
        ) or {},
    )

    res = F.guard_tick({'s1': {'pos_id': 'P1', 'units': 1000, 'signal': 1}}, {}, live=True)
    assert res is True
    assert len(flattened) == 1
    assert 'total' in flattened[0][0]
    assert flattened[0][1] is True
    written = json.loads(halt_file.read_text())
    assert written['kind'] == 'total'

    # Once 'total' is already latched, a second tick must NOT re-flatten.
    res2 = F.guard_tick({'s1': {'pos_id': 'P1', 'units': 1000, 'signal': 1}}, {}, live=True)
    assert res2 is True
    assert len(flattened) == 1


def test_portfolio_decay_handles_intraday_sig_with_daily_ret_and_empty_ret():
    """Intraday (H4) signal index + daily return index must slice by timestamp
    rather than positional iloc, and empty ret must return cleanly (no infinite loop)."""
    import portfolio as P

    # 200 calendar days of daily returns (naive midnight dates)
    daily_idx = pd.date_range('2025-01-01', periods=200, freq='D')
    ret = pd.Series(0.002, index=daily_idx)
    ret.iloc[-120:] = -0.005

    # H4 signal index (6 bars/day = 1200 bars, UTC tz-aware) with 35 distinct entries
    h4_idx = pd.date_range('2025-01-01', periods=200 * 6, freq='4h', tz='UTC')
    sig = pd.Series(0, index=h4_idx)
    for k in range(35):
        bar = 240 + k * 25
        sig.iloc[bar:bar + 6] = 1

    w = P.recent_decay_window(sig)
    assert w['start'] >= len(ret), "Test setup must ensure positional start > len(ret)"

    status = P.recent_decay_status(ret, sig, wf_score=1.0)
    assert status['status'] == 'DECAYED'
    assert status['recent_ret'] < 0

    sched = P.scheduled_decay_scale(ret, sig, wf_score=1.0)
    assert len(sched) == len(ret)
    assert (sched == P.DECAY_CONVICTION_SCALE).any()

    # Empty ret must return immediately without hanging on NaT comparison
    empty_ret = pd.Series([], index=pd.DatetimeIndex([]), dtype=float)
    empty_sched = P.scheduled_decay_scale(empty_ret, sig, wf_score=1.0)
    assert empty_sched.empty


def test_conditional_corr_handles_intraday_duplicate_date_signals():
    """Intraday normalized signals produce duplicate dates per day;
    compute_conditional_correlation_matrix must collapse them via groupby().any()."""
    import portfolio as P

    days = pd.date_range('2025-01-01', periods=100, freq='D')
    rng = np.random.default_rng(7)
    base = rng.normal(0.0, 0.01, len(days))
    ret_a = pd.Series(base, index=days)
    ret_b = pd.Series(base * 0.9 + rng.normal(0.0, 0.002, len(days)), index=days)

    # Simulate build_strategy_returns normalizing H4 timestamps -> 6 duplicate rows per day
    dup_idx = days.repeat(6)
    sig_a = pd.Series(1, index=dup_idx)
    sig_b = pd.Series(1, index=dup_idx)

    mat = P.compute_conditional_correlation_matrix(
        {'a': ret_a, 'b': ret_b},
        signals_dict={'a': sig_a, 'b': sig_b},
    )
    assert mat.loc['a', 'b'] > 0.8


def test_risk_circuit_breaker_honors_lookback_days():
    """DrawdownCircuitBreaker ages out losses older than limits.lookback_days."""
    import risk

    cb = risk.DrawdownCircuitBreaker(risk.DrawdownLimits(
        max_drawdown_pct=0.05,
        recovery_threshold_pct=0.02,
        lookback_days=5,
        min_observations=3,
    ))
    cb.feed_return(0.01)
    cb.feed_return(0.01)
    res = cb.feed_return(-0.08)
    assert res['action'] == 'halt'
    assert not cb.is_active
    for _ in range(5):
        res = cb.feed_return(0.001)
    assert cb.is_active
    assert res['current_drawdown'] == pytest.approx(0.0, abs=1e-9)


def test_risk_portfolio_returns_outer_join_and_geometric_calmar():
    """compute_portfolio_returns preserves non-overlapping dates and
    compute_calmar_ratio uses geometric CAGR with wipeout guards."""
    import risk

    idx_a = pd.date_range('2025-01-01', periods=3, freq='D')
    idx_b = pd.date_range('2025-01-03', periods=3, freq='D')
    ra = pd.Series([0.02, 0.02, 0.02], index=idx_a)
    rb = pd.Series([0.04, 0.04, 0.04], index=idx_b)
    port = risk.compute_portfolio_returns({'a': ra, 'b': rb}, {'a': 0.5, 'b': 0.5})
    assert len(port) == 5
    assert port.loc[pd.Timestamp('2025-01-01')] == pytest.approx(0.01)
    assert port.loc[pd.Timestamp('2025-01-03')] == pytest.approx(0.03)
    assert port.loc[pd.Timestamp('2025-01-05')] == pytest.approx(0.02)

    # Alternating +50% / -40% has positive arithmetic mean (+5%/day)
    # but negative geometric growth (0.90 per 2-day cycle)
    assert risk.compute_calmar_ratio(pd.Series([0.50, -0.40] * 10)) < 0.0
    # Single and even-count wipeout bars both return -1.0
    assert risk.compute_calmar_ratio(pd.Series([0.1, -1.0, 0.0])) == -1.0
    assert risk.compute_calmar_ratio(pd.Series([-1.5, -1.5, 0.1])) == -1.0


def test_diagnostic_mc_scripts_import_cleanly_and_fetch_warmup(monkeypatch, capsys):
    """prop_daily_breach_mc and prop_pass_curve_mc import without side effects
    and pass P.DEFAULT_START to build_strategy_returns for pre-START warmup."""
    import portfolio as P

    m1 = importlib.import_module('prop_daily_breach_mc')
    m2 = importlib.import_module('prop_pass_curve_mc')

    days = pd.date_range('2020-01-01', periods=300, freq='D')
    ret = pd.Series(0.001, index=days)
    sig = pd.Series(1, index=days)

    for mod in (m1, m2):
        fetched_starts = []
        monkeypatch.setattr(P, 'load_strategies', lambda *a, **kw: [
            {'id': 's1', 'instrument': 'EUR_USD', 'walk_forward_gt_score': 1.0}
        ])
        monkeypatch.setattr(
            P, 'build_strategy_returns',
            lambda r, start, end: (fetched_starts.append(start) or (ret, sig)),
        )
        monkeypatch.setattr(mod, 'N_SIM', 2)
        monkeypatch.setattr(mod, 'HORIZONS', [5])
        monkeypatch.setattr(mod, 'BLOCKS', [2])
        monkeypatch.setattr(mod, 'SCALES', [1.0])
        mod.main()
        err = capsys.readouterr().err
        assert 'DIAGNOSTIC ONLY' in err
        assert fetched_starts == [P.DEFAULT_START]


def test_mc_guard_truncation_lo_daily_reflects_deep_overhang():
    """If a resampled bar already has a midnight overhang deeper than daily wall,
    guard truncation clamping x to <= -slip must reflect the actual breached
    lo_daily rather than overwriting it with caught_at."""
    import prop_guarded_mc as G
    import prop_ruin_mc as R

    class _ZeroRng:
        def integers(self, lo, hi=None, size=None):
            return 0 if size is None else np.zeros(size, dtype=int)
        def random(self):
            return 0.99  # guard catches

    rets = np.array([-0.015])
    lo_daily = np.array([-0.045])
    lo_eq = np.array([-0.01036])

    a = SimpleNamespace(
        mode='slipped', halt=-0.024, slip=0.004, p_miss=0.0,
        daily=-0.03, block=1, max_days=1, consistency=0.5,
        bootstrap='moving', tail_shock_prob=0.0, tail_shock_mult=1.5,
        post_halt_flat=1,
    )
    acct = G._Acct()
    outcome, _days = G.run_step(
        0.10, rets, _ZeroRng(), a, total=-0.10, acct=acct,
        intraday=lo_daily, intraday_eq=lo_eq,
    )
    assert outcome == 'daily'

    ruin = R.run_paths(
        rets, lo_daily, _ZeroRng(), targets=(0.10,), daily=-0.03, total=-0.10,
        halt_frac=0.80, slip=0.004, p_miss=0.0, guard=True, block=1, paths=1,
        max_days=1, intra_eq=lo_eq,
    )
    assert ruin['ruin_daily_pct'] == pytest.approx(100.0)
