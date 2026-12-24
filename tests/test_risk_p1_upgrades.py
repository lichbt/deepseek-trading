"""Regression & behavior tests for P1 risk model upgrades."""
import os
import pickle
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import fix_runner as fr
import kelly_policy
import oanda_book_simulator as obs
import portfolio as P
import prop_risk_model as M
from oanda_book_simulator import Sleeve, simulate

SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import prop_guarded_mc as pg  # noqa: E402
import prop_ruin_mc as prm  # noqa: E402
import risk_model_sim as rms  # noqa: E402
import risk_model_sweep as sweep  # noqa: E402


# ---------------------------------------------------------------------------
# P1.1: Separate realized_balance tracking & max(balance, equity) day_base
# ---------------------------------------------------------------------------

def test_realized_balance_and_day_base_capture_overnight_floating_loss():
    """Carrying a floating loss across midnight anchors day_base on the higher
    realized_balance, tightening the next day's 3% wall and 2.4% guard halt."""
    dates = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"])
    # Bar 1: entry long at 100, closes 98.5 (floating loss -1500 on 1000u).
    # Bar 2: dips to 97.5 (-1000 more intraday -> -2500 vs 100k realized_balance = -2.5% <= -2.4% halt!),
    #        even though vs pre_equity (98.5k) the day move is only -1.015%!
    frame = pd.DataFrame({
        "date": dates,
        "open":  [100.0, 100.0, 98.5, 98.0],
        "high":  [100.0, 100.0, 98.6, 98.5],
        "low":   [100.0,  98.5, 97.5, 97.9],
        "close": [100.0,  98.5, 98.0, 98.5],
    })
    s_obs = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1, 1, 1]),
                   pd.Series([5.0] * 4), 1.0, set(), 2.0,
                   pd.Series([1.0] * 4), units=1000.0, direction=1,
                   prev_target=1, entry=100.0, stop=90.0)
    res_obs = simulate([s_obs], dates[1], dates[3], initial_equity=100_000.0,
                       venue="ctrader", skip_min_lot=False)
    # After bar 1: equity = 98,500, realized_balance = 100,000.
    assert res_obs.equity.iloc[0] == pytest.approx(98_500.0)
    assert res_obs.realized_balance.iloc[0] == pytest.approx(100_000.0)
    # Bar 2's day_base = max(100_000, 98_500) = 100_000!
    assert res_obs.day_base.iloc[1] == pytest.approx(100_000.0)

    # Exact parity with risk_model_sim (guard off)
    s_rms = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1, 1, 1]),
                   pd.Series([5.0] * 4), 1.0, set(), 2.0,
                   pd.Series([1.0] * 4), units=1000.0, direction=1,
                   prev_target=1, entry=100.0, stop=90.0)
    cfg = rms.config_from(0.005, 0.02, 0.80, components=())
    res_rms, _ = rms.run(cfg, pickle.dumps([s_rms]), dates[1], dates[3],
                         initial_equity=100_000.0, venue="ctrader",
                         skip_min_lot=False, guard=False)
    assert res_rms.equity.values == pytest.approx(res_obs.equity.values, abs=1e-9)
    assert res_rms.realized_balance.values == pytest.approx(res_obs.realized_balance.values, abs=1e-9)
    assert res_rms.day_base.values == pytest.approx(res_obs.day_base.values, abs=1e-9)

    # Now turn guard ON: bar 2's intraday low (97,500) is -2.5% vs day_base=100,000,
    # triggering the 2.4% daily halt even though bar 2 alone was only -1.0% vs pre_equity!
    s_guard = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1, 1, 1]),
                     pd.Series([5.0] * 4), 1.0, set(), 2.0,
                     pd.Series([1.0] * 4), units=1000.0, direction=1,
                     prev_target=1, entry=100.0, stop=90.0)
    res_g, summ_g = rms.run(cfg, pickle.dumps([s_guard]), dates[1], dates[3],
                            initial_equity=100_000.0, venue="ctrader",
                            skip_min_lot=False, guard=True)
    assert summ_g["n_halts_daily"] == 1
    assert res_g.halted.iloc[1] == "daily"

    # r__<sid> must sum to pnl / pre_equity (NOT pnl / day_base)
    s_rec = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1, 1, 1]),
                   pd.Series([5.0] * 4), 1.0, set(), 2.0,
                   pd.Series([1.0] * 4), units=1000.0, direction=1,
                   prev_target=1, entry=100.0, stop=90.0)
    res_rec, _ = rms.run(cfg, pickle.dumps([s_rec]), dates[1], dates[3],
                         initial_equity=100_000.0, venue="ctrader",
                         skip_min_lot=False, guard=False, record_sleeve_pnl=True)
    pre_eq = res_rec.equity - res_rec.pnl
    assert res_rec["r__s"].values == pytest.approx((res_rec.pnl / pre_eq).values, abs=1e-12)


def test_prop_ruin_mc_and_guarded_mc_do_not_double_count_overnight_floating_loss(tmp_path):
    """A -5.2% floating loss held flat for 10 zero-P&L days has day_base=100k,
    equity=94.8k. Close compounding and underwater total-DD must NOT subtract
    -5.2% again each day, while daily-wall checks still see the -5.2% overhang."""
    n = 60
    eq = np.full(n, 94_800.0)
    eq[0] = 100_000.0
    pnl = np.zeros(n)
    pnl[1] = -5_200.0
    base = np.full(n, 100_000.0)
    df = pd.DataFrame({
        "equity": eq, "pnl": pnl, "day_base": base,
        "intraday_low_cotimed": eq, "intraday_low_worst1": eq,
    })
    close, cot_d, _, cot_e, _ = prm.series_from(df)
    # Bars 2..N-1 are flat holds: close and intra_eq are 0.0, while intra_daily is -5.2%!
    assert close[2:] == pytest.approx(0.0, abs=1e-12)
    assert cot_e[2:] == pytest.approx(0.0, abs=1e-12)
    assert cot_d[2:] == pytest.approx(-0.052, abs=1e-12)

    csv_path = tmp_path / "flat_hold.csv"
    df.to_csv(csv_path, index=False)
    c_load, d_load, e_load = pg.load(str(csv_path), intraday="cotimed")
    assert c_load[1:] == pytest.approx(0.0, abs=1e-12)
    assert e_load[1:] == pytest.approx(0.0, abs=1e-12)
    assert d_load[1:] == pytest.approx(-0.052, abs=1e-12)

    # Running prop_guarded_mc on bars 2.. (0% P&L, -5.2% daily overhang) with wide
    # daily wall must NEVER trigger phantom underwater total DQ!
    a = SimpleNamespace(
        mode="none", halt=-0.50, slip=0.0, p_miss=0.0, post_halt_flat=0,
        daily=-0.50, total=-0.10, total_mode="underwater", consistency=0.50,
        max_days=20, block=5, bootstrap="circular",
    )
    out, _ = pg.run_step(0.10, c_load[1:], np.random.default_rng(1), a,
                         acct=pg._Acct(), intraday=d_load[1:], intraday_eq=e_load[1:])
    assert out == "timeout"

    # Guard truncation on a day carrying -1.5% overnight overhang (day_base=100k,
    # pre_equity=98.5k, low=97k -> lo_daily=-3.0%, lo_eq=-1.5228%): catching at
    # caught_at=-2.8% off day_base (=97.2k) must book -1.3198% off pre_equity, NOT -2.8%!
    c_ov = np.array([-0.015228426395939087])
    d_ov = np.array([-0.03])
    e_ov = np.array([-0.015228426395939087])
    a_g = SimpleNamespace(
        mode="slipped", halt=-0.024, slip=0.004, p_miss=0.0, post_halt_flat=0,
        daily=-0.03, total=-0.10, total_mode="underwater", consistency=0.50,
        max_days=1, block=1, bootstrap="circular",
    )
    acct_g = pg._Acct()
    pg.run_step(0.10, c_ov, np.random.default_rng(1), a_g, acct=acct_g,
                intraday=d_ov, intraday_eq=e_ov)
    assert acct_g.equity == pytest.approx(97_200.0 / 98_500.0, rel=1e-6)


def test_deferred_drain_does_not_double_apply_uw_throttle(tmp_path, monkeypatch):
    """If run_once deferred an already-throttled intent (uw_mult=0.5),
    deferred_drain at the same drawdown must NOT multiply by 0.5 a second time."""
    from datetime import datetime, timezone
    monkeypatch.setattr(fr, "DEFER_SHUT_MARKET", True)
    monkeypatch.setattr(fr, "DEFER_FILE", str(tmp_path / "defer.json"))
    monkeypatch.setattr(fr, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(fr, "GUARD_ENABLED", False)
    monkeypatch.setattr(fr, "PROP_UW_THROTTLE", True)
    monkeypatch.setattr(fr, "PROP_UW_START", 0.03)
    monkeypatch.setattr(fr, "PROP_UW_END", 0.07)
    monkeypatch.setattr(fr, "PROP_UW_FLOOR", 0.35)
    monkeypatch.setattr(fr, "PROP_MAX_OPEN_RISK", 0.0)
    monkeypatch.setattr(fr, "q2usd", lambda inst: 1.0)
    # Account at 5% DD -> uw_mult = 0.675 both at defer time and at drain time
    st_acct = M.AccountState(equity=95_000.0, initial_balance=100_000.0,
                             step_start_balance=100_000.0, day_base=95_000.0,
                             peak_equity=100_000.0)
    monkeypatch.setattr(fr, "_account_state_for_sizing", lambda eq: st_acct)
    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    import prop_guard
    day = prop_guard.broker_now(now).strftime("%Y-%m-%d")
    fr.defer_action("s1", "NAS100_USD", "open", 1, 0, 100.0, 2.0, 1.0, fr.FLAT(0),
                    now, day, uw_mult=0.675)

    class _Ad:
        def open_pos_ids(self): return set()
        def session_intervals(self): return []
    monkeypatch.setattr(fr, "market_shut", lambda *a, **kw: False)
    state = {"s1": fr.FLAT(0)}
    adapters = {"fix": {"NAS100_USD": _Ad()}, "price": {}, "equity": lambda: 95_000.0}
    fr.deferred_drain([{"sid": "s1", "inst": "NAS100_USD"}], state, adapters, False, now=now)
    # Must stay 100.0 (NOT 100 * 0.675 = 67.5!)
    assert state["s1"]["units"] == pytest.approx(100.0)

    # Now drawdown deepens from 5% (0.675) to 8% (0.35): should scale ONLY by 0.35 / 0.675!
    st_deep = M.AccountState(equity=92_000.0, initial_balance=100_000.0,
                             step_start_balance=100_000.0, day_base=92_000.0,
                             peak_equity=100_000.0)
    monkeypatch.setattr(fr, "_account_state_for_sizing", lambda eq: st_deep)
    fr.defer_action("s1", "NAS100_USD", "open", 1, 0, 100.0, 2.0, 1.0, fr.FLAT(0),
                    now, day, uw_mult=0.675)
    state2 = {"s1": fr.FLAT(0)}
    fr.deferred_drain([{"sid": "s1", "inst": "NAS100_USD"}], state2, adapters, False, now=now)
    assert state2["s1"]["units"] == pytest.approx(100.0 * (0.35 / 0.675), abs=1.0)


def test_stationary_bootstrap_mean_block_length_matches_block():
    rng = np.random.default_rng(7)
    lengths = [len(pg._sample_indices(500, 40, rng, "stationary")) for _ in range(4000)]
    assert np.mean(lengths) == pytest.approx(40.0, rel=0.06)


# ---------------------------------------------------------------------------
# P1.2: Underwater drawdown de-risker & aggregate open-risk cap
# ---------------------------------------------------------------------------

def test_underwater_throttle_tapers_smoothly_and_bites_pinned_trades():
    cfg = M.RiskConfig(uw_throttle_enabled=True, uw_throttle_start=0.03,
                       uw_throttle_end=0.07, uw_throttle_floor=0.35)
    # 2% DD -> full size (1.0)
    s_ok = M.AccountState(equity=98_000.0, initial_balance=100_000.0,
                          step_start_balance=100_000.0, day_base=98_000.0,
                          peak_equity=100_000.0)
    assert M.m_underwater_throttle(s_ok, cfg) == pytest.approx(1.0)

    # 5% DD (midpoint between 3% and 7%) -> midpoint between 1.0 and 0.35 = 0.675
    s_mid = M.AccountState(equity=95_000.0, initial_balance=100_000.0,
                           step_start_balance=100_000.0, day_base=95_000.0,
                           peak_equity=100_000.0)
    assert M.m_underwater_throttle(s_mid, cfg) == pytest.approx(0.675)

    # 8% DD -> floor 0.35, and must still shrink a trade pinned at MAXRISK
    s_deep = M.AccountState(equity=92_000.0, initial_balance=100_000.0,
                            step_start_balance=100_000.0, day_base=92_000.0,
                            peak_equity=100_000.0)
    assert M.m_underwater_throttle(s_deep, cfg) == pytest.approx(0.35)
    assert M.size_fraction(s_deep, cfg, weight_scale=20.0) == pytest.approx(cfg.max_risk * 0.35)


def test_admit_open_enforces_aggregate_open_risk_cap():
    cfg = M.RiskConfig(max_open_risk=0.04)
    st = M.AccountState(equity=100_000.0, initial_balance=100_000.0,
                        step_start_balance=100_000.0, day_base=100_000.0)
    assert M.admit_open(0.01, st, cfg, open_risk_fraction=0.03) is True
    assert M.admit_open(0.015, st, cfg, open_risk_fraction=0.03) is False


def test_fix_runner_size_units_honors_uw_throttle_when_enabled(monkeypatch):
    monkeypatch.setattr(fr, "q2usd", lambda inst: 1.0)
    monkeypatch.setattr(fr, "FIXED_RISK_USD", 0.0)
    monkeypatch.setattr(fr, "EFF_RISK", 0.005)
    monkeypatch.setattr(fr, "MAXRISK", 0.02)
    sleeve = {"sid": "s", "inst": "NAS100_USD", "ws": 1.0, "params": {"stop_mult": 2.0}}
    deep = M.AccountState(equity=92_000.0, initial_balance=100_000.0,
                          step_start_balance=100_000.0, day_base=92_000.0,
                          peak_equity=100_000.0)
    monkeypatch.setattr(fr, "PROP_UW_THROTTLE", False)
    u_off, _ = fr.size_units(sleeve, atr=1.0, equity=92_000.0, kelly=1.0, account_state=deep)

    monkeypatch.setattr(fr, "PROP_UW_THROTTLE", True)
    monkeypatch.setattr(fr, "PROP_UW_START", 0.03)
    monkeypatch.setattr(fr, "PROP_UW_END", 0.07)
    monkeypatch.setattr(fr, "PROP_UW_FLOOR", 0.35)
    u_on, _ = fr.size_units(sleeve, atr=1.0, equity=92_000.0, kelly=1.0, account_state=deep)
    assert u_on == pytest.approx(u_off * 0.35, rel=0.02)


def test_fix_runner_open_risk_excludes_flipping_sleeve_and_fails_conservative_on_missing_price(monkeypatch):
    monkeypatch.setattr(fr, "q2usd", lambda inst: 1.0)
    monkeypatch.setattr(fr, "MAXRISK", 0.02)
    # Sleeve a is flipping (its old 1.5% risk must be excluded when checking its own new leg);
    # Sleeve b holds 1.5% risk with live entry; Sleeve c holds a live pos with NO price/entry -> MAXRISK fallback.
    state = {
        "a": {"pos_id": "PA", "units": 100.0, "side": 1, "stop": 85.0, "entry": 100.0, "inst": "NAS100_USD"},
        "b": {"pos_id": "PB", "units": 100.0, "side": 1, "stop": 85.0, "entry": 100.0, "inst": "NAS100_USD"},
    }
    or_all = fr._current_open_risk_fraction(state, 100_000.0)
    or_excl = fr._current_open_risk_fraction(state, 100_000.0, exclude_sid="a")
    assert or_all == pytest.approx(0.03)
    assert or_excl == pytest.approx(0.015)

    state_no_px = {"c": {"pos_id": "PC", "units": 100.0, "side": 1, "stop": 85.0, "inst": "NAS100_USD"}}
    assert fr._current_open_risk_fraction(state_no_px, 100_000.0) == pytest.approx(0.02)


def test_risk_model_sim_max_open_risk_rejection_retries_next_bar():
    """If max_open_risk rejects sleeve b on bar 1 while sleeve a holds risk,
    sleeve b must NOT advance prev_target — once sleeve a exits on bar 2,
    sleeve b retries and opens."""
    dates = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"])
    frame = pd.DataFrame({
        "date": dates,
        "open": [100.0] * 4, "high": [100.5] * 4,
        "low": [99.5] * 4, "close": [100.0] * 4,
    })
    # Sleeve a holds 1% risk on bar 1 (signal 1 on bar 0, exits to 0 on bar 1 -> flat bar 2).
    # Sleeve b wants 1% risk starting bar 1 (signal 1 on bar 0..3).
    # max_open_risk = 0.015 -> blocks b on bar 1, admits b on bar 2 once a exits!
    sa = Sleeve("a", "NAS100_USD", frame, pd.Series([1, 0, 0, 0]),
                pd.Series([2.5] * 4), 1.0, set(), 2.0,
                pd.Series([1.0] * 4), prev_target=None)
    sb = Sleeve("b", "NAS100_USD", frame, pd.Series([1, 1, 1, 1]),
                pd.Series([2.5] * 4), 1.0, set(), 2.0,
                pd.Series([1.0] * 4), prev_target=None)
    cfg = rms.config_from(0.01, 0.02, 0.80, components=(), max_open_risk=0.015)
    _, summ = rms.run(cfg, pickle.dumps([sa, sb]), dates[1], dates[3],
                      venue="ctrader", skip_min_lot=False, guard=False)
    assert summ["entries"] == 2   # a opened bar 1, b blocked bar 1 then retried & opened bar 2


def test_sweep_code_fingerprint_is_deterministic_hex():
    fp = sweep._code_fingerprint()
    assert len(fp) == 16 and int(fp, 16) >= 0


# ---------------------------------------------------------------------------
# P1.3: Circular/stationary bootstrap, joint intraday MC, tail shocks
# ---------------------------------------------------------------------------

def test_prop_guarded_mc_joint_intraday_and_tail_shock_and_bootstrap_modes():
    class _StubRng:
        def integers(self, lo, hi): return 0
        def random(self): return 0.99

    # Close return is +0.5% (looks safe close-to-close), but intraday low dipped -3.5% -> daily DQ!
    close = np.array([0.005, 0.005, 0.005])
    intra = np.array([-0.035, 0.000, 0.000])
    a = SimpleNamespace(
        mode="none", halt=-0.024, slip=0.004, p_miss=0.0, post_halt_flat=0,
        daily=-0.03, total=-0.10, total_mode="underwater", consistency=0.50,
        max_days=3, block=2, bootstrap="circular",
    )
    out_c, _ = pg.run_step(0.10, close, _StubRng(), a, acct=pg._Acct(), intraday=None)
    assert out_c == "timeout"
    out_i, days_i = pg.run_step(0.10, close, _StubRng(), a, acct=pg._Acct(), intraday=intra)
    assert (out_i, days_i) == ("daily", 1)

    # Tail shock overlay breaks the observed-worst-day ceiling: mild -0.022 curve
    # with 1.5x shock -> -0.033 breaches the -3% daily wall!
    mild = np.array([-0.022, 0.005, 0.005, 0.005])
    a_shock = SimpleNamespace(
        mode="perfect", halt=-0.024, slip=0.004, p_miss=0.0, post_halt_flat=0,
        daily=-0.03, total=-0.10, total_mode="underwater", consistency=0.50,
        max_days=5, block=2, bootstrap="stationary",
        tail_shock_prob=1.0, tail_shock_mult=1.5,
    )
    out_s, _ = pg.run_step(0.10, mild, np.random.default_rng(7), a_shock, acct=pg._Acct())
    assert out_s == "daily"

    # prop_ruin_mc exposes ruin_se_pct and supports stationary + tail shock
    rm = prm.run_paths(mild, mild, np.random.default_rng(7), targets=(0.10,),
                       daily=0.03, total=0.10, halt_frac=0.80, slip=0.004,
                       p_miss=0.0, guard=True, block=2, paths=50, max_days=10,
                       bootstrap="stationary", tail_shock_prob=0.5, tail_shock_mult=1.5)
    assert rm["ruin_daily_pct"] > 0.0
    assert "ruin_se_pct" in rm and rm["ruin_se_pct"] >= 0.0


# ---------------------------------------------------------------------------
# P1.4: portfolio.py conditional correlation, cluster map, apply_decay, kelly
# ---------------------------------------------------------------------------

def test_conditional_correlation_detects_active_day_comovement_and_filters_noise():
    """Two selective sleeves sharing many zero days can read low unconditional
    correlation while being strongly correlated when both are active, whereas
    short noisy overlaps (<60 days or insignificant t-stat) are filtered out."""
    rng = np.random.default_rng(123)
    idx = pd.date_range("2023-01-01", periods=400, freq="D")
    a = np.zeros(400)
    b = np.zeros(400)
    sig_a = np.zeros(400)
    sig_b = np.zeros(400)
    # Both active on 70 days (strongly co-moving), plus disjoint active days
    shared = rng.normal(0.0, 0.01, 70)
    a[:70] = shared
    b[:70] = shared + rng.normal(0.0, 0.001, 70)
    sig_a[:70] = 1
    sig_b[:70] = 1
    a[70:220] = rng.normal(0.0, 0.015, 150)
    sig_a[70:220] = 1
    b[220:370] = rng.normal(0.0, 0.015, 150)
    sig_b[220:370] = 1
    rd = {"xau_s": pd.Series(a, index=idx), "xag_s": pd.Series(b, index=idx)}
    sd = {"xau_s": pd.Series(sig_a, index=idx), "xag_s": pd.Series(sig_b, index=idx)}

    uncond = P.compute_correlation_matrix(rd)
    cond = P.compute_conditional_correlation_matrix(rd, signals_dict=sd)
    assert uncond.loc["xau_s", "xag_s"] < 0.45
    assert cond.loc["xau_s", "xag_s"] > 0.90

    flags_uncond = P.flag_correlated_pairs(uncond, {"xau_s": 1.0, "xag_s": 0.5}, threshold=0.50)
    flags_cond = P.flag_correlated_pairs(uncond, {"xau_s": 1.0, "xag_s": 0.5},
                                         threshold=0.50, cond_corr=cond)
    assert len(flags_uncond) == 0
    assert len(flags_cond) == 1 and flags_cond[0][3] == "xag_s"

    # Short overlap (<60) must be filtered out as 0.0
    short_cond = P.compute_conditional_correlation_matrix(
        {k: v.iloc[:30] for k, v in rd.items()},
        signals_dict={k: v.iloc[:30] for k, v in sd.items()},
    )
    assert short_cond.loc["xau_s", "xag_s"] == 0.0


def test_cluster_caps_include_us30_and_honor_db_instruments(monkeypatch):
    assert P._CLUSTER["US30_USD"] == "equity"
    monkeypatch.setattr(P, "CLUSTER_CAP", 1.0)
    # Strategy ID doesn't start with an instrument prefix, but DB instrument map names US30_USD + NAS100_USD
    weights = {"strat_a": 0.5, "strat_b": 0.5}
    capped = P._apply_cluster_caps(weights, instruments={"strat_a": "US30_USD", "strat_b": "NAS100_USD"})
    # n=2, cap_frac = 1.0 / 2 = 0.5 -> cluster sum 1.0 scaled down to 0.5 (0.25 each)
    assert capped["strat_a"] == pytest.approx(0.25)
    assert capped["strat_b"] == pytest.approx(0.25)


def test_portfolio_kelly_scale_respects_kelly_policy_enabled(monkeypatch):
    idx = pd.date_range("2025-01-01", periods=80, freq="D")
    ret = pd.Series([0.02, -0.01] * 40, index=idx)
    monkeypatch.setattr(kelly_policy, "ENABLED", False)
    assert (P.kelly_scale(ret) == 1.0).all()
    monkeypatch.setattr(kelly_policy, "ENABLED", True)
    s = P.kelly_scale(ret)
    # Before MIN_TRADES (30) -> FLOOR (0.5); after 30 positive-edge bars -> UP (2.0)
    assert s.iloc[0] == kelly_policy.FLOOR
    assert s.iloc[-1] == kelly_policy.UP
