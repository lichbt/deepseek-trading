"""Tests for passed_dashboard --state override and non-destructive ds81 sync."""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import passed_dashboard as pdash  # noqa: E402


def _seed_min_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE strategies (
            id TEXT PRIMARY KEY,
            instrument TEXT,
            timeframe TEXT,
            status TEXT,
            archetype TEXT,
            created_at TEXT,
            academic_anomaly TEXT,
            slot_label TEXT,
            refine_depth INTEGER
        );
        CREATE TABLE validation_results (
            strategy_id TEXT PRIMARY KEY,
            is_gt_score REAL,
            walk_forward_gt_score REAL,
            holdout_gt_score REAL,
            final_status TEXT,
            torture_flags TEXT,
            tested_at TEXT
        );
        CREATE TABLE evaluations (
            strategy_id TEXT,
            run_at TEXT,
            r12 REAL,
            sharpe REAL,
            maxdd REAL,
            inmkt REAL,
            tot_return REAL,
            decay_status TEXT,
            entries_in_window INTEGER,
            near_miss INTEGER
        );
        CREATE TABLE live_status (
            strategy_id TEXT PRIMARY KEY,
            start_date TEXT,
            current_signal INTEGER,
            current_position REAL,
            current_gt_score REAL
        );
        INSERT INTO strategies (id, instrument, timeframe, status, archetype, created_at)
        VALUES ('live_on_ds81', 'EUR_USD', 'D', 'passed', 'macro', '2026-12-20'),
               ('candidate_only', 'USD_JPY', 'D', 'passed', 'macro', '2026-12-20');
        """
    )
    con.commit()
    return con


def test_state_flag_overrides_live_weights_and_deploy_classification(tmp_path, monkeypatch):
    db_path = tmp_path / "research.db"
    _seed_min_db(db_path).close()

    synced_state = tmp_path / "book_state.json"
    synced_state.write_text(json.dumps({
        "weighting": "equal",
        "weights": {"live_on_ds81": 0.025},
    }))
    out_html = tmp_path / "passed_sleeves.html"

    monkeypatch.setattr(pdash, "DB", db_path)
    monkeypatch.setattr(pdash, "OUT", out_html)
    monkeypatch.setattr(pdash, "STATE", tmp_path / "missing_default.json")
    monkeypatch.setattr(
        sys, "argv",
        ["passed_dashboard.py", "--no-backtest", "--check", "--state", str(synced_state)],
    )

    pdash.main()

    assert pdash.STATE == synced_state
    assert pdash.live_weights() == {"live_on_ds81": 0.025}
    html = out_html.read_text()
    assert '"id": "live_on_ds81"' in html
    assert '"runtime": true' in html


def test_sync_script_writes_state_to_gitignored_reports_path():
    script = (ROOT / "scripts" / "sync_passed_dashboard.sh").read_text()
    assert "STATE=reports/book_state.json" in script
    assert '--state "$STATE"' in script
    assert "portfolio_state.json portfolio_state.json" not in script


def _stale_btc_like_frame():
    """Synthetic BTC_USD frame mimicking OANDA's Mar-Apr 2023 17-day frozen feed."""
    import pandas as pd

    rows = []
    dates = pd.bdate_range("2023-02-01", periods=55)
    # 20 normal volatile bars (~5% range around 20,000)
    for i in range(20):
        c = 20000.0 + ((-1) ** i) * 300.0
        rows.append({"date": dates[i], "open": c - 100.0, "high": c + 500.0,
                     "low": c - 500.0, "close": c})
    # 17 consecutive stale flat bars frozen at 20,095.0 (collapses ATR14 -> 0)
    for i in range(20, 37):
        rows.append({"date": dates[i], "open": 20095.0, "high": 20095.0,
                     "low": 20095.0, "close": 20095.0})
    # Feed resumes with a +40% gap to 28,162.0 followed by normal bars
    rows.append({"date": dates[37], "open": 20095.0, "high": 28318.0,
                 "low": 20095.0, "close": 28162.0})
    for i in range(38, 55):
        c = 28162.0 + (i - 37) * 50.0
        rows.append({"date": dates[i], "open": c - 100.0, "high": c + 400.0,
                     "low": c - 400.0, "close": c})
    return pd.DataFrame(rows)


def test_evaluate_build_data_drops_stale_flat_bars(monkeypatch):
    import evaluate_strategy as E

    raw = _stale_btc_like_frame()
    monkeypatch.setattr(E, "_CANDLE_CACHE", {})
    monkeypatch.setattr(E, "get_candles_date_range", lambda inst, s, e, tf: raw.copy())

    st = {"inst": "BTC_USD", "arch": "standard", "instrument2": None, "tf": "D"}
    cleaned = E.build_data(st, start="2023-02-01", end="2023-04-30")

    # 16 repeated 20095.0 bars after the first must be dropped (55 - 16 = 39)
    assert len(cleaned) == len(raw) - 16
    assert (cleaned["close"] == 20095.0).sum() == 1


def test_passed_dashboard_backtest_drops_stale_flat_bars_preventing_atr_spike(monkeypatch):
    import evaluate_strategy as E

    raw = _stale_btc_like_frame()
    # Strategy enters long on low realized vol (mirrors btcusd_auto_20260708_115225_i9)
    code = (
        "import numpy as np, pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    ret = df['close'].pct_change()\n"
        "    vol = ret.rolling(5).std()\n"
        "    return pd.Series(np.where(vol < 0.005, 1, 0), index=df.index)\n"
    )
    st = {
        "id": "btcusd_test_stale",
        "code": code,
        "tf": "D",
        "arch": "standard",
        "instrument2": None,
        "inst": "BTC_USD",
        "params": {"atr_window": 14, "stop_mult": 3.0},
    }
    monkeypatch.setattr(E, "FULL_START", "2023-02-01")
    monkeypatch.setattr(E, "FULL_END", "2023-04-30")
    monkeypatch.setattr(E, "load", lambda sid, con: st)
    # Even if build_data returns uncleaned data, passed_dashboard.backtest drops stale bars
    monkeypatch.setattr(E, "build_data", lambda _st: raw.set_index("date", drop=False))
    monkeypatch.setattr(pdash, "_live_state", lambda: ({"btcusd_test_stale": 0.03}, 30, {}, {}))

    bt = pdash.backtest("btcusd_test_stale", con=object())
    assert bt is not None
    assert bt["venue"] == "ctrader"
    # Without stale-bar removal, ATR collapses to ~$5.7 -> huge position -> +300% spike.
    # With stale-bar removal, realized vol never collapses to 0 and equity stays sane.
    assert bt["tot"] < 0.5
    assert max(p[1] for p in bt["curve"]) < 1.5


def test_equity_curve_anchors_to_first_bar_not_global_start():
    import numpy as np
    import pandas as pd

    # Newer instrument (e.g. LTC_USD starting 2020-01-02) with a leading NaN bar
    idx = pd.date_range("2020-01-01", periods=21, freq="D")
    eq = [np.nan] + [100_000.0 + i * 100.0 for i in range(20)]
    result = pd.DataFrame({"equity": eq}, index=idx)
    curve = pdash._build_equity_curve(result, start="2015-01-01", initial_equity=100_000.0)
    assert curve[0] == ["2020-01-01", 1.0]
    assert curve[1][0] > "2020-01-01"

    # Sunday first bar still gets an anchor strictly before the first weekly label
    sun_idx = pd.date_range("2020-01-05", periods=10, freq="D")
    sun_res = pd.DataFrame({"equity": [100_000.0] * len(sun_idx)}, index=sun_idx)
    sun_curve = pdash._build_equity_curve(sun_res, start="2015-01-01", initial_equity=100_000.0)
    assert sun_curve[0] == ["2020-01-04", 1.0]
    assert sun_curve[1][0] == "2020-01-05"


def test_wheat_unroutable_falls_back_to_oanda_venue_for_equity_curve(monkeypatch):
    import pandas as pd
    import evaluate_strategy as E

    assert pdash._replay_venue("WHEAT_USD") == "oanda"
    assert pdash._replay_venue("EUR_USD") == "ctrader"

    dates = pd.bdate_range("2023-01-02", periods=60)
    rows = []
    for i, d in enumerate(dates):
        c = 5.50 + i * 0.02 + (0.05 if i % 3 == 0 else -0.02)
        rows.append({
            "date": d,
            "open": c - 0.03,
            "high": c + 0.08,
            "low": c - 0.08,
            "close": c,
        })
    raw = pd.DataFrame(rows)

    code = (
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    sig = pd.Series(0, index=df.index)\n"
        "    sig.iloc[20:45] = 1\n"
        "    return sig\n"
    )
    st = {
        "id": "wheatusd_test_oanda_fallback",
        "code": code,
        "tf": "D",
        "arch": "standard",
        "instrument2": None,
        "inst": "WHEAT_USD",
        "params": {"atr_window": 14, "stop_mult": 2.0},
    }
    monkeypatch.setattr(E, "FULL_START", "2023-01-02")
    monkeypatch.setattr(E, "FULL_END", "2023-04-30")
    monkeypatch.setattr(E, "load", lambda sid, con: st)
    monkeypatch.setattr(E, "build_data", lambda _st: raw.set_index("date", drop=False))
    monkeypatch.setattr(pdash, "_live_state", lambda: ({}, 1, {}, {}))

    bt = pdash.backtest("wheatusd_test_oanda_fallback", con=object())
    assert bt is not None
    assert bt["venue"] == "oanda"
    assert bt["entries"] > 0
    assert bt["inmkt"] > 0
    assert any(p[1] != 1.0 for p in bt["curve"])
