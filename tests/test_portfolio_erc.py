"""Tests for WEIGHTING=erc (ATR-1R Covariance Risk Parity) in portfolio.py and daily_eval.py."""
import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import portfolio


@pytest.fixture
def synthetic_book(monkeypatch):
    """Four sleeves: two strongly correlated high-vol sleeves + one low-vol + one uncorrelated."""
    monkeypatch.setattr(
        portfolio,
        "recent_decay_status",
        lambda ret, sig, wf: {"status": "OK", "kelly_scale": 1.0},
    )
    rng = np.random.default_rng(42)
    idx = pd.date_range("2022-01-01", periods=300, freq="B")
    f_common = rng.normal(0.0, 0.8, len(idx))
    f_indep = rng.normal(0.0, 0.8, len(idx))
    f_quiet = rng.normal(0.0, 0.35, len(idx))
    return {
        "corr_a": pd.Series(f_common + rng.normal(0.0, 0.15, len(idx)), index=idx),
        "corr_b": pd.Series(f_common + rng.normal(0.0, 0.15, len(idx)), index=idx),
        "indep": pd.Series(f_indep, index=idx),
        "quiet": pd.Series(f_quiet, index=idx),
    }


def test_erc_penalizes_correlated_pair_and_rewards_uncorrelated_quiet(monkeypatch, synthetic_book):
    monkeypatch.setattr(portfolio, "WEIGHTING", "erc")
    w, _, _ = portfolio.inverse_vol_weights(synthetic_book, risk_returns_dict=synthetic_book)
    assert sum(w.values()) == pytest.approx(1.0)
    # Correlated high-vol sleeves get less weight than independent equal-vol sleeve,
    # and the quiet low-vol sleeve gets the most weight (clamped <= max_ws).
    assert w["corr_a"] < w["indep"] < w["quiet"]
    assert w["corr_b"] < w["indep"]


def test_erc_respects_weight_scale_bounds_and_sums_to_one(monkeypatch, synthetic_book):
    monkeypatch.setattr(portfolio, "WEIGHTING", "erc")
    monkeypatch.setattr(portfolio, "ERC_MIN_WS", 0.35)
    monkeypatch.setattr(portfolio, "ERC_MAX_WS", 1.50)
    w, _, _ = portfolio.inverse_vol_weights(synthetic_book, risk_returns_dict=synthetic_book)
    n = len(w)
    assert sum(w.values()) == pytest.approx(1.0)
    for sid, val in w.items():
        ws = val * n
        assert 0.35 - 1e-6 <= ws <= 1.50 + 1e-6, f"{sid} ws={ws}"


def test_erc_keeps_zero_history_sleeve_at_zero(monkeypatch, synthetic_book):
    monkeypatch.setattr(portfolio, "WEIGHTING", "erc")
    idx = synthetic_book["corr_a"].index
    synthetic_book["untraded"] = pd.Series(0.0, index=idx)
    w, _, _ = portfolio.inverse_vol_weights(synthetic_book, risk_returns_dict=synthetic_book)
    assert w["untraded"] == 0.0
    assert sum(w.values()) == pytest.approx(1.0)


def test_erc_bypasses_manual_conviction(monkeypatch, synthetic_book):
    monkeypatch.setattr(portfolio, "WEIGHTING", "erc")
    w1, _, _ = portfolio.inverse_vol_weights(synthetic_book, risk_returns_dict=synthetic_book)
    monkeypatch.setitem(portfolio.CONVICTION, "indep", 0.10)
    w2, _, _ = portfolio.inverse_vol_weights(synthetic_book, risk_returns_dict=synthetic_book)
    assert w1["indep"] == pytest.approx(w2["indep"])


def test_erc_fallback_without_risk_returns_dict(monkeypatch, synthetic_book):
    monkeypatch.setattr(portfolio, "WEIGHTING", "erc")
    # Even if raw returns have 10x different instrument scale (BTC vs EURGBP),
    # fallback active-vol normalisation prevents raw instrument vol from dominating.
    scaled = dict(synthetic_book)
    scaled["indep"] = synthetic_book["indep"] * 10.0
    w_raw, _, _ = portfolio.inverse_vol_weights(synthetic_book)
    w_scaled, _, _ = portfolio.inverse_vol_weights(scaled)
    assert w_raw["indep"] == pytest.approx(w_scaled["indep"], rel=1e-3)


def test_erc_with_equity_cluster_cap_drops_freed_risk(monkeypatch, synthetic_book):
    monkeypatch.setattr(portfolio, "WEIGHTING", "erc")
    w, _, _ = portfolio.inverse_vol_weights(synthetic_book, risk_returns_dict=synthetic_book)
    insts = {
        "corr_a": "SPX500_USD",
        "corr_b": "NAS100_USD",
        "indep": "DE30_EUR",
        "quiet": "EUR_USD",
    }
    capped = portfolio._apply_cluster_caps(w, instruments=insts, cluster_caps={"equity": 1.5})
    n = len(capped)
    eq_ws = sum(capped[k] * n for k in ("corr_a", "corr_b", "indep"))
    assert eq_ws == pytest.approx(1.5, rel=1e-4)
    # Non-equity sleeve untouched (freed risk dropped, not redistributed)
    assert capped["quiet"] == pytest.approx(w["quiet"])


def test_atr_1r_daily_normalizes_by_causal_stop_distance():
    idx = pd.date_range("2024-01-01", periods=40, freq="B")
    close = pd.Series(100.0 + np.linspace(0, 5, 40), index=idx)
    data = pd.DataFrame({
        "date": idx,
        "open": close,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
    })
    raw_ret = pd.Series(0.02, index=idx)
    s_tight = portfolio._atr_1r_daily(data, raw_ret, {"atr_window": 14, "stop_mult": 1.0}, "tight")
    s_wide = portfolio._atr_1r_daily(data, raw_ret, {"atr_window": 14, "stop_mult": 2.0}, "wide")
    # 2x wider stop_mult -> half as many R for the same price return
    assert s_tight.iloc[-1] == pytest.approx(2.0 * s_wide.iloc[-1], rel=1e-6)


def test_daily_eval_arm_weights_supports_erc_and_cluster_cap(synthetic_book):
    de_path = (
        Path(__file__).resolve().parent.parent
        / ".agents" / "skills" / "daily-sleeve-eval" / "scripts" / "daily_eval.py"
    )
    spec = importlib.util.spec_from_file_location("daily_eval_erc_test", str(de_path))
    de = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(de)

    insts = {
        "corr_a": "SPX500_USD",
        "corr_b": "NAS100_USD",
        "indep": "DE30_EUR",
        "quiet": "EUR_USD",
    }
    w, dep = de._arm_weights(
        list(synthetic_book.keys()),
        cluster_cap=99.0,
        portfolio_mod=portfolio,
        cluster_caps={"equity": 1.5},
        instruments=insts,
        weighting="erc",
        risk_returns_by_sid=synthetic_book,
    )
    n = len(w)
    assert sum(w[k] * n for k in ("corr_a", "corr_b", "indep")) == pytest.approx(1.5, rel=1e-4)
    assert dep < 1.0
    assert w["corr_a"] < w["indep"]
