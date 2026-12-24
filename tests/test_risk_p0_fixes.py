"""Regression tests for council-identified P0 risk model & execution fixes."""
import json
import os
import pickle
import subprocess
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import fix_runner as fr
import oanda_book_simulator as obs
import prop_guard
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
# P0.1: Chronological underwater DD, abs(dd) bug, fail-closed halt, atomic I/O
# ---------------------------------------------------------------------------

def test_dip_then_rally_to_new_high_does_not_trigger_total_halt(tmp_path, monkeypatch):
    """Morning dip (-7% off 105k peak) followed by afternoon rally to 107k
    (and even a pullback to 106k) must NEVER trigger a permanent total halt."""
    monkeypatch.setattr(prop_guard, "STATE_FILE", str(tmp_path / "pg.json"))
    monkeypatch.setattr(prop_guard, "_fetch_balance", lambda: None)
    monkeypatch.setattr(prop_guard, "START_BALANCE", 100_000.0)
    monkeypatch.setattr(prop_guard, "PEAK_ANCHOR", "peak")

    cfg = M.RiskConfig(daily_limit=0.03, total_limit=0.10, halt_fraction=0.80)
    # Seed peak at 105k, then dip to 97.6k (daily anchor set at 99k so daily stays safe),
    # then rally to 107k, then pull back to 106k.
    prop_guard.update(nav=105_000.0, balance=105_000.0)
    # Simulate next day starting at 99k so a 97.6k dip is only -1.4% daily (not daily halt)
    st = prop_guard._load_state()
    st["day_anchor_nav"] = 99_000.0
    st["day_low_nav"] = 99_000.0
    prop_guard._save_state(st)

    m_dip = prop_guard.update(nav=97_600.0, balance=99_000.0)
    assert m_dip["anchor_nav"] == 105_000.0
    assert m_dip["peak_low"] == 97_600.0
    assert fr.halt_decision(m_dip["nav"], m_dip["day_anchor"], m_dip["anchor_nav"],
                            day_low=m_dip["day_low"], total_low=m_dip["peak_low"]) is None

    m_rally = prop_guard.update(nav=107_000.0, balance=99_000.0)
    assert m_rally["anchor_nav"] == 107_000.0
    assert m_rally["peak_low"] == 107_000.0
    assert m_rally["day_low"] == 97_600.0
    assert fr.halt_decision(m_rally["nav"], m_rally["day_anchor"], m_rally["anchor_nav"],
                            day_low=m_rally["day_low"], total_low=m_rally["peak_low"]) is None
    assert M.halt_decision(m_rally["nav"], m_rally["day_anchor"], m_rally["anchor_nav"],
                           cfg, day_low=m_rally["day_low"], total_low=m_rally["peak_low"]) is None

    # Pullback to 106k: equity < peak_nav, day_low is still 97.6k (pre-peak!),
    # peak_low is 106k -> must NOT trigger total halt.
    m_pb = prop_guard.update(nav=106_000.0, balance=99_000.0)
    assert m_pb["peak_low"] == 106_000.0
    assert fr.halt_decision(m_pb["nav"], m_pb["day_anchor"], m_pb["anchor_nav"],
                            day_low=m_pb["day_low"], total_low=m_pb["peak_low"]) is None
    assert M.halt_decision(m_pb["nav"], m_pb["day_anchor"], m_pb["anchor_nav"],
                           cfg, day_low=m_pb["day_low"], total_low=m_pb["peak_low"]) is None


def test_real_post_peak_breach_still_halts_after_partial_bounce(tmp_path, monkeypatch):
    monkeypatch.setattr(prop_guard, "STATE_FILE", str(tmp_path / "pg.json"))
    monkeypatch.setattr(prop_guard, "_fetch_balance", lambda: None)
    monkeypatch.setattr(prop_guard, "START_BALANCE", 100_000.0)
    monkeypatch.setattr(prop_guard, "PEAK_ANCHOR", "peak")

    prop_guard.update(nav=107_000.0, balance=107_000.0)
    # Drop 8.04% off 107k peak -> 98.4k, then bounce to 99k (-7.48%)
    prop_guard.update(nav=98_400.0, balance=107_000.0)
    m = prop_guard.update(nav=99_000.0, balance=107_000.0)
    assert m["peak_low"] == 98_400.0
    assert fr.halt_decision(m["nav"], m["day_anchor"], m["anchor_nav"],
                            day_low=m["day_low"], total_low=m["peak_low"]) == "total"


def test_prop_guard_positive_gain_never_flags_breach(tmp_path, monkeypatch):
    """Positive total_dd_now (profit under PEAK_ANCHOR='start') must not trigger
    warn/breach/halt because of abs(dd)."""
    flag = tmp_path / "halt.flag"
    monkeypatch.setattr(prop_guard, "HALT_FLAG_FILE", str(flag))
    monkeypatch.setattr(prop_guard, "HALT_ENABLED", True)
    m = {
        "nav": 115_000.0,
        "daily_dd_worst": 0.04,
        "total_dd_now": 0.15,
        "total_dd_worst_since_peak": 0.15,
    }
    assert prop_guard._status_icon(0.15, 0.10) == "✅"
    prop_guard._update_halt_flag(m)
    assert not flag.exists()


def test_corrupt_or_nondict_halt_file_fails_closed_and_guard_still_flattens(tmp_path, monkeypatch):
    hf = tmp_path / "trading_halt.json"
    monkeypatch.setattr(fr, "HALT_FILE", str(hf))
    for bad in ("{corrupt json", "null", "[]", '"str"'):
        hf.write_text(bad)
        h = fr._read_halt()
        assert h is not None and h["kind"] == "total" and h["day"] == "corrupt"
        assert fr.halt_is_active(h, "2026-12-23") is True

    # Crucial regression: corrupt HALT_FILE must NOT make guard_tick skip flatten_all!
    hf.write_text("{corrupt json")
    monkeypatch.setattr(fr, "GUARD_ENABLED", True)
    monkeypatch.setattr(fr, "_guard_equity", lambda _a: (100_000.0, 97_000.0))
    monkeypatch.setattr(prop_guard, "update", lambda nav, balance: {
        "day_anchor": 100_000.0, "anchor_nav": 100_000.0,
        "day_low": 97_000.0, "peak_low": 97_000.0,
    })
    flattened = []
    monkeypatch.setattr(fr, "flatten_all", lambda *a, **kw: flattened.append(kw) or ([], []))
    assert fr.guard_tick({}, None, False) is True
    assert len(flattened) == 1 and flattened[0].get("preserve_signal") is True
    # Corrupt file was overwritten with a real valid halt record
    repaired = json.loads(hf.read_text())
    assert repaired["kind"] == "daily" and repaired["day"] != "corrupt"


def test_guard_tick_returns_none_when_prop_guard_update_fails(monkeypatch):
    monkeypatch.setattr(fr, "GUARD_ENABLED", True)
    monkeypatch.setattr(fr, "_guard_equity", lambda _a: (100_000.0, 99_000.0))
    monkeypatch.setattr(prop_guard, "update", lambda nav, balance: {})
    assert fr.guard_tick({}, None, False) is None


def test_halt_decision_prior_peak_intraday_total_breach_not_downgraded():
    """With total_low=None (e.g., prior-peak caller), an intraday dip to -10%
    that recovers to equity == start_equity must still report 'total', not 'daily'."""
    cfg = M.RiskConfig(daily_limit=0.03, total_limit=0.10, halt_fraction=0.80)
    assert fr.halt_decision(100_000.0, 100_000.0, 100_000.0, day_low=90_000.0) == "total"
    assert M.halt_decision(100_000.0, 100_000.0, 100_000.0, cfg, day_low=90_000.0) == "total"


def test_run_once_halt_check_exception_fails_closed(monkeypatch):
    """If the halt check raises inside run_once, trade must flip to False."""
    monkeypatch.setattr(fr, "GUARD_ENABLED", True)
    monkeypatch.setattr(fr, "_read_halt", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(fr, "latest", lambda s: (1, 100.0, 1.0, 1.0))
    monkeypatch.setattr(fr, "min_lot_implied_risk", lambda s, a, e: (1.0, (1.0, 1.0), 0.001))
    called = []
    monkeypatch.setattr(fr, "size_units", lambda *a, **kw: called.append(1) or (10.0, (1.0, 1.0)))
    sleeve = {"sid": "s1", "inst": "EUR_USD", "ws": 1.0, "params": {}, "corr_peers": []}
    fr.run_once([sleeve], {}, False, None, trade=True)
    assert called == [], "fail-closed halt check must suppress new entries"


def test_atomic_write_json_preserves_prior_file_and_cleans_tmp_on_error(tmp_path):
    target = tmp_path / "state.json"
    fr._atomic_write_json(str(target), {"ok": True}, indent=2)
    with pytest.raises(TypeError):
        fr._atomic_write_json(str(target), {"bad": object()}, indent=2)
    assert json.loads(target.read_text()) == {"ok": True}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


# ---------------------------------------------------------------------------
# P0.2: Zero-weight sleeves, _corr_scale, q2usd, atr_window, roll_flat_resume, NAV
# ---------------------------------------------------------------------------

def test_zero_weight_sleeves_return_zero_units_everywhere(monkeypatch):
    monkeypatch.setattr(fr, "q2usd", lambda inst: 1.0)
    sleeve = {"sid": "zero", "inst": "EUR_USD", "ws": 0.0, "params": {"stop_mult": 2.0}}
    u, _ = fr.size_units(sleeve, atr=0.01, equity=100_000.0, kelly=1.0)
    assert u == 0.0
    assert obs.risk_units(100_000.0, 0.01, 2.0, 0.0, 1.0, 1.0, 1.0,
                          instrument="EUR_USD", venue="ctrader") == 0.0
    cfg = M.RiskConfig()
    assert rms._units_from_fraction(0.0, 100_000.0, 0.01, 2.0, 1.0,
                                    "EUR_USD", cfg, "ctrader", True) == 0.0


def test_corr_scale_uses_incoming_signal_and_live_peer_positions():
    sleeve = {"sid": "a", "corr_peers": ["b"]}
    # Opening +1 from flat when peer b is LIVE long -> 0.5
    state_live = {
        "a": fr.FLAT(0),
        "b": {"signal": 1, "pos_id": "P2", "side": 1},
    }
    assert fr._corr_scale(sleeve, state_live, sig=1) == 0.5
    # Peer b was stopped out (pos_id=None, stale signal=1) -> 1.0
    state_stopped = {
        "a": fr.FLAT(0),
        "b": {"signal": 1, "pos_id": None, "side": 0},
    }
    assert fr._corr_scale(sleeve, state_stopped, sig=1) == 1.0
    # Reversing +1 -> -1 when peer b is LIVE long -> incoming is -1 (opposite) -> 1.0
    state_rev = {
        "a": {"signal": 1, "pos_id": "P1", "side": 1},
        "b": {"signal": 1, "pos_id": "P2", "side": 1},
    }
    assert fr._corr_scale(sleeve, state_rev, sig=-1) == 1.0
    # Reversing +1 -> -1 when peer b is LIVE short -> incoming is -1 (same) -> 0.5
    state_rev_same = {
        "a": {"signal": 1, "pos_id": "P1", "side": 1},
        "b": {"signal": -1, "pos_id": "P2", "side": -1},
    }
    assert fr._corr_scale(sleeve, state_rev_same, sig=-1) == 0.5


def test_q2usd_does_not_cache_transient_failure_or_nan(monkeypatch):
    fr._q2u_cache.clear()
    calls = {"n": 0}

    def fake_candles(pair, start, end, granularity="D"):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient OANDA outage")
        if calls["n"] == 2:
            return pd.DataFrame({"close": [float("nan")]})
        return pd.DataFrame({"close": [125.0]})

    monkeypatch.setattr(fr, "get_candles_date_range", fake_candles)
    assert fr.q2usd("EUR_JPY") == pytest.approx(fr._FALLBACK["JPY"])
    assert fr.q2usd("EUR_JPY") == pytest.approx(fr._FALLBACK["JPY"])
    assert fr.q2usd("EUR_JPY") == pytest.approx(1.0 / 125.0)
    assert calls["n"] == 3
    # Fourth call hits the same-day cache
    assert fr.q2usd("EUR_JPY") == pytest.approx(1.0 / 125.0)
    assert calls["n"] == 3


def test_roll_flat_resume_clamps_to_maxrisk_on_carried_stop(monkeypatch):
    monkeypatch.setattr(fr, "q2usd", lambda inst: 1.0)
    monkeypatch.setattr(fr, "MAXRISK", 0.02)
    monkeypatch.setattr(fr, "size_units", lambda *a, **kw: (500.0, (1.0, 1.0)))
    st = {
        "carry_stop": 90.0, "carry_units": 500.0, "carry_side": 1,
        "carry_day": fr.datetime.now(fr.timezone.utc).strftime("%Y-%m-%d"),
    }
    sleeve = {"sid": "s", "inst": "NAS100_USD", "ws": 1.0, "params": {}}
    # entry_ref=110, carried stop=90 -> dist=20. 500u * 20 = 10,000 = 10% > 2% MAXRISK!
    # Max allowed units at 2% of 100k = 2000 / 20 = 100u.
    v, stop, units = fr.roll_flat_resume(st, 1, 110.0, sleeve=sleeve, atr=1.0, equity=100_000.0)
    assert v == "resume"
    assert stop == 90.0
    assert units == 100.0


def test_ctrader_nav_includes_unrealized_and_falls_back_to_balance():
    class _Cl:
        def __init__(self, fail=False):
            self.fail = fail

        def get_trader(self):
            return {"balance": 100_000.0}

        def get_unrealized_pnl(self):
            if self.fail:
                raise RuntimeError("timeout")
            return {1: {"net": -1_250.0}, 2: {"net": 250.0}}

    assert fr._ctrader_nav(_Cl(fail=False)) == pytest.approx(99_000.0)
    assert fr._ctrader_nav(_Cl(fail=True)) == pytest.approx(100_000.0)


# ---------------------------------------------------------------------------
# P0.4: Simulator bar-loop order, gap-through-stop, CLI, and MC math fixes
# ---------------------------------------------------------------------------

def test_simulator_entry_bar_marks_pnl_and_can_stop_out():
    """New entry from flat on bar 1 must earn bar 1 open->close (and stop out
    if bar 1 crosses the stop) in BOTH oanda_book_simulator and risk_model_sim."""
    dates = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"])
    frame = pd.DataFrame({
        "date": dates,
        "open": [100.0, 100.0, 105.0],
        "high": [100.0, 106.0, 106.0],
        "low": [100.0, 99.0, 104.0],
        "close": [100.0, 105.0, 105.0],
    })
    s_obs = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1, 1]),
                   pd.Series([2.0, 2.0, 2.0]), 1.0, set(), 2.0,
                   pd.Series([1.0, 1.0, 1.0]), prev_target=None)
    res_obs = simulate([s_obs], dates[1], dates[2], venue="ctrader",
                       risk=0.01, max_risk=0.02, skip_min_lot=False)
    # Bar 1 opens long at 100, closes 105 -> must book +5 * units on bar 1!
    assert res_obs.pnl.iloc[0] > 0

    s_rms = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1, 1]),
                   pd.Series([2.0, 2.0, 2.0]), 1.0, set(), 2.0,
                   pd.Series([1.0, 1.0, 1.0]), prev_target=None)
    cfg = rms.config_from(0.01, 0.02, 0.80, components=())
    res_rms, _ = rms.run(cfg, pickle.dumps([s_rms]), dates[1], dates[2],
                         venue="ctrader", skip_min_lot=False, guard=False)
    assert res_rms.equity.values == pytest.approx(res_obs.equity.values, abs=1e-9)
    # Same-bar entry MAE (-1.0 * units) must appear in intraday_low_cotimed
    assert res_rms.intraday_low_cotimed.iloc[0] < res_rms.day_base.iloc[0]

    # Same-bar stop-out: entry at 100 with stop=96, bar 1 dips to low=95 -> stops out on bar 1
    frame_stop = frame.copy()
    frame_stop.loc[1, "low"] = 95.0
    s_stop = Sleeve("s", "NAS100_USD", frame_stop, pd.Series([1, 1, 1]),
                    pd.Series([2.0, 2.0, 2.0]), 1.0, set(), 2.0,
                    pd.Series([1.0, 1.0, 1.0]), prev_target=None)
    res_stop = simulate([s_stop], dates[1], dates[2], venue="ctrader",
                        risk=0.01, max_risk=0.02, skip_min_lot=False)
    assert s_stop.entries == 1 and s_stop.direction == 0
    assert res_stop.pnl.iloc[0] < 0


def test_simulator_gap_through_stop_fills_at_open():
    """An overnight gap opening below a long's stop must fill at row.open,
    not at the unachievable stop price."""
    dates = pd.to_datetime(["2026-01-01", "2026-01-02"])
    frame = pd.DataFrame({
        "date": dates,
        "open": [100.0, 90.0],   # gapped past 95.0 stop!
        "high": [100.0, 92.0],
        "low": [100.0, 88.0],
        "close": [100.0, 91.0],
    })
    s_obs = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1]),
                   pd.Series([2.5, 2.5]), 1.0, set(), 2.0,
                   pd.Series([1.0, 1.0]), units=10.0, direction=1,
                   prev_target=1, entry=100.0, stop=95.0)
    res_obs = simulate([s_obs], dates[1], dates[1], venue="ctrader", skip_min_lot=False)
    # Filled at open=90, NOT stop=95 -> loss = -100, not -50.
    assert res_obs.pnl.iloc[0] == pytest.approx(-100.0)
    assert s_obs.direction == 0

    s_rms = Sleeve("s", "NAS100_USD", frame, pd.Series([1, 1]),
                   pd.Series([2.5, 2.5]), 1.0, set(), 2.0,
                   pd.Series([1.0, 1.0]), units=10.0, direction=1,
                   prev_target=1, entry=100.0, stop=95.0)
    cfg = rms.config_from(0.005, 0.02, 0.80, components=())
    res_rms, _ = rms.run(cfg, pickle.dumps([s_rms]), dates[1], dates[1],
                         venue="ctrader", skip_min_lot=False, guard=False)
    assert res_rms.pnl.iloc[0] == pytest.approx(-100.0)
    assert res_rms.intraday_low_cotimed.iloc[0] == pytest.approx(99_900.0)


def test_oanda_book_simulator_cli_exposes_respect_state_decay():
    proc = subprocess.run(
        [sys.executable, os.path.join(os.path.dirname(SCRIPTS_DIR), "oanda_book_simulator.py"), "--help"],
        capture_output=True, text=True, check=True,
    )
    assert "--respect-state-decay" in proc.stdout


def test_prop_guarded_mc_triggers_between_caught_and_halt_and_requires_acct():
    class _StubRng:
        def integers(self, lo, hi): return 0
        def random(self): return 0.99

    # Day is -2.6%: past halt (-2.4%) but above caught_at (-2.8%).
    # Must trigger guard in both perfect (-2.4%) and slipped (-2.8%), and apply post_halt_flat.
    r = np.array([-0.026, 0.10, 0.0])
    a_perf = SimpleNamespace(mode="perfect", halt=-0.024, slip=0.004, p_miss=0.0,
                             post_halt_flat=1, daily=-0.03, total=-0.10,
                             total_mode="underwater", consistency=0.50, max_days=2, block=2)
    acct_p = pg._Acct()
    pg.run_step(0.50, r, _StubRng(), a_perf, acct=acct_p)
    assert acct_p.equity == pytest.approx(1.0 - 0.024, abs=1e-9)

    a_slip = SimpleNamespace(**{**a_perf.__dict__, "mode": "slipped"})
    acct_s = pg._Acct()
    pg.run_step(0.50, r, _StubRng(), a_slip, acct=acct_s)
    assert acct_s.equity == pytest.approx(1.0 - 0.028, abs=1e-9)

    # Underwater mode without acct must raise, never silently skip total-DD checks.
    with pytest.raises(ValueError):
        pg.run_step(0.50, r, _StubRng(), a_perf, acct=None)


def test_prop_ruin_mc_catches_slipped_halt_past_daily_wall_and_renewal_math():
    # halt_frac=0.90, daily=0.03, slip=0.004 -> caught_at = -3.1% <= -3.0% daily wall!
    close = np.array([-0.028, 0.01, 0.01])
    intra = np.array([-0.028, 0.01, 0.01])
    rng = np.random.default_rng(1)
    out = prm.run_paths(close, intra, rng, targets=(0.10,), daily=0.03, total=0.10,
                        halt_frac=0.90, slip=0.004, p_miss=0.0, guard=True,
                        block=1, paths=50, max_days=10)
    assert out["ruin_daily_pct"] > 0.0

    # Renewal expectation check: 50% pass in 1 day, 50% fail in 1 day -> E[days] = 1 + (0.5/0.5)*1 = 2.0
    # (old buggy formula gave 1/0.5 + 1*1 = 3.0).
    c2 = np.array([0.12, -0.05])
    i2 = np.array([0.12, -0.05])
    out2 = prm.run_paths(c2, i2, np.random.default_rng(42), targets=(0.10,), daily=0.03,
                         total=0.10, halt_frac=0.80, slip=0.004, p_miss=0.0, guard=False,
                         block=1, paths=2000, max_days=10, consistency=1.0)
    assert out2["expected_days_per_funded"] == pytest.approx(2.0, abs=0.15)


def test_risk_model_sweep_mc_runs_and_detects_underwater_total_dq():
    # Sequence with repeated -6% days (daily wall set wide to isolate underwater total DQ)
    rets = np.array([0.05, -0.06, -0.06, 0.01, 0.01])
    res = sweep.mc(rets, halt_fraction=0.80, mode="none", p_miss=0.0, block=2,
                   daily=-0.50, total=-0.10, targets=(0.20,), paths=200)
    assert res["total_dq_pct"] > 0.0


def test_atomic_write_json_preserves_symlink_target(tmp_path):
    """Regression: docker-entrypoint symlinks /app/fix_runner_state.json -> /data/...
    os.replace() on the symlink path directly severs the symlink into the container
    layer, leaving the mounted volume stale across restarts.
    """
    import json
    import os
    import fix_runner
    import prop_guard

    for fn, name in ((fix_runner._atomic_write_json, "fix_runner_state.json"),
                     (prop_guard._atomic_write_json, "prop_guard_state.json")):
        vol_dir = tmp_path / "data"
        app_dir = tmp_path / "app"
        vol_dir.mkdir(exist_ok=True)
        app_dir.mkdir(exist_ok=True)
        target = vol_dir / name
        target.write_text('{"old": 1}')
        link = app_dir / name
        os.symlink(target, link)

        fn(str(link), {"updated": 2})

        assert link.is_symlink(), f"{name}: symlink was severed by _atomic_write_json"
        assert os.path.realpath(link) == str(target)
        assert json.loads(target.read_text()) == {"updated": 2}
        assert json.loads(link.read_text()) == {"updated": 2}
