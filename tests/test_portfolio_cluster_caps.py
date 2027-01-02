"""Tests for per-cluster cap overrides (EQUITY_CLUSTER_CAP / CLUSTER_CAPS)
in portfolio.py and daily_eval.py."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import portfolio


def _load_daily_eval():
    path = ROOT / ".agents" / "skills" / "daily-sleeve-eval" / "scripts" / "daily_eval.py"
    spec = importlib.util.spec_from_file_location("daily_eval_mod", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestParseClusterCapOverrides:
    def test_unset_returns_empty(self, monkeypatch):
        monkeypatch.delenv("CLUSTER_CAPS", raising=False)
        monkeypatch.delenv("EQUITY_CLUSTER_CAP", raising=False)
        assert portfolio._parse_cluster_cap_overrides() == {}

    def test_equity_cluster_cap_only(self, monkeypatch):
        monkeypatch.delenv("CLUSTER_CAPS", raising=False)
        monkeypatch.setenv("EQUITY_CLUSTER_CAP", "6.0")
        assert portfolio._parse_cluster_cap_overrides() == {"equity": 6.0}

    def test_equity_cluster_cap_off_ignored(self, monkeypatch):
        monkeypatch.delenv("CLUSTER_CAPS", raising=False)
        for val in ("", "off", "OFF", "none", "false"):
            monkeypatch.setenv("EQUITY_CLUSTER_CAP", val)
            assert portfolio._parse_cluster_cap_overrides() == {}

    def test_cluster_caps_map_and_equity_precedence(self, monkeypatch):
        monkeypatch.setenv("CLUSTER_CAPS", "equity:8.0, crypto:2.5")
        monkeypatch.setenv("EQUITY_CLUSTER_CAP", "6.0")
        assert portfolio._parse_cluster_cap_overrides() == {"equity": 6.0, "crypto": 2.5}

    def test_invalid_values_raise(self, monkeypatch):
        monkeypatch.delenv("EQUITY_CLUSTER_CAP", raising=False)
        monkeypatch.setenv("CLUSTER_CAPS", "equity=6")
        with pytest.raises(ValueError, match="cluster:cap"):
            portfolio._parse_cluster_cap_overrides()

        monkeypatch.delenv("CLUSTER_CAPS", raising=False)
        monkeypatch.setenv("EQUITY_CLUSTER_CAP", "0")
        with pytest.raises(ValueError, match="> 0"):
            portfolio._parse_cluster_cap_overrides()


class TestApplyClusterCaps:
    def test_equity_only_cap_leaves_other_clusters_untouched(self, monkeypatch):
        """32-sleeve FLAT_EQ_CAP_6 layout: 11 equity + 21 FX/crypto/metals.
        Equity cluster sums to ws=6.0 (0.5455 each); every other sleeve stays at ws=1.0;
        deployed risk = (21 + 6) / 32 = 0.84375 (no renormalisation)."""
        monkeypatch.setattr(portfolio, "CLUSTER_CAP", 99.0)
        monkeypatch.setattr(portfolio, "CLUSTER_CAP_OVERRIDES", {"equity": 6.0})

        eq_sids = [f"de30eur_auto_20260101_000000_i{i}" for i in range(11)]
        fx_sids = [f"eurusd_auto_20260101_000000_i{i}" for i in range(15)]
        cr_sids = [f"btcusd_auto_20260101_000000_i{i}" for i in range(4)]
        mt_sids = [f"xcuusd_auto_20260101_000000_i{i}" for i in range(2)]
        all_sids = eq_sids + fx_sids + cr_sids + mt_sids
        n = len(all_sids)
        raw = {s: 1.0 / n for s in all_sids}

        capped = portfolio._apply_cluster_caps(raw)

        # Equity cluster capped to exactly 6.0 weight_scale
        assert sum(capped[s] * n for s in eq_sids) == pytest.approx(6.0)
        for s in eq_sids:
            assert capped[s] * n == pytest.approx(6.0 / 11.0)

        # All non-equity sleeves stay untouched at weight_scale == 1.0
        for s in fx_sids + cr_sids + mt_sids:
            assert capped[s] * n == pytest.approx(1.0)

        # No renormalisation: freed equity heat is dropped
        assert sum(capped.values()) == pytest.approx((21.0 + 6.0) / 32.0)

    def test_zero_weight_cluster_does_not_divide_by_zero(self, monkeypatch):
        monkeypatch.setattr(portfolio, "CLUSTER_CAP", 99.0)
        monkeypatch.setattr(portfolio, "CLUSTER_CAP_OVERRIDES", {"equity": 6.0})
        raw = {
            "de30eur_auto_20260101_000000_i1": 0.0,
            "eurusd_auto_20260101_000000_i1": 1.0,
        }
        capped = portfolio._apply_cluster_caps(raw)
        assert capped["de30eur_auto_20260101_000000_i1"] == 0.0
        assert capped["eurusd_auto_20260101_000000_i1"] == pytest.approx(1.0)

    def test_explicit_cluster_caps_arg_overrides_module_global(self, monkeypatch):
        monkeypatch.setattr(portfolio, "CLUSTER_CAP", 99.0)
        monkeypatch.setattr(portfolio, "CLUSTER_CAP_OVERRIDES", {})
        sids = [f"spx500usd_auto_20260101_000000_i{i}" for i in range(4)] + [
            "eurusd_auto_20260101_000000_i1"
        ]
        n = len(sids)
        raw = {s: 1.0 / n for s in sids}
        capped = portfolio._apply_cluster_caps(raw, cluster_caps={"equity": 2.0})
        assert sum(capped[s] * n for s in sids[:4]) == pytest.approx(2.0)
        assert capped[sids[4]] * n == pytest.approx(1.0)


def test_main_writes_cluster_caps_and_fragile_haircut_to_state(tmp_path, monkeypatch):
    fake = [
        {"id": f"de30eur_auto_20260101_000000_i{i}", "instrument": "DE30_EUR", "status": "paper_trading",
         "timeframe": "D", "walk_forward_gt_score": 0.8, "best_params": "{}", "torture_flags": "[]"}
        for i in range(4)
    ] + [
        {"id": "eurusd_auto_20260101_000000_i1", "instrument": "EUR_USD", "status": "paper_trading",
         "timeframe": "D", "walk_forward_gt_score": 0.8, "best_params": "{}", "torture_flags": "[]"},
    ]
    idx = pd.date_range("2020-01-01", periods=400, freq="D")
    rng = pd.Series([0.001 if i % 2 == 0 else -0.0005 for i in range(400)], index=idx)
    sig = pd.Series([1 if i % 3 else 0 for i in range(400)], index=idx)

    monkeypatch.setattr(portfolio, "load_strategies", lambda *a, **k: fake)
    monkeypatch.setattr(portfolio, "ensure_event_calendar", lambda *a, **k: None)
    monkeypatch.setattr(portfolio, "build_strategy_returns", lambda r, s, e: (rng.copy(), sig.copy()))
    monkeypatch.setattr(portfolio, "recent_decay_status", lambda ret, s, wf: {"status": "OK", "kelly_scale": 1.0})
    monkeypatch.setattr(portfolio, "WEIGHTING", "equal")
    monkeypatch.setattr(portfolio, "CLUSTER_CAP", 99.0)
    monkeypatch.setattr(portfolio, "CLUSTER_CAP_OVERRIDES", {"equity": 2.0})
    monkeypatch.setenv("FRAGILE_HAIRCUT", "off")

    state_file = tmp_path / "portfolio_state.json"
    monkeypatch.setattr(portfolio, "PORTFOLIO_STATE_FILE", str(state_file))
    monkeypatch.setattr(sys, "argv", ["portfolio.py", "--write"])

    portfolio.main()

    written = json.loads(state_file.read_text())
    assert written["weighting"] == "equal"
    assert written["fragile_haircut"] is False
    assert written["cluster_cap"] == 99.0
    assert written["cluster_caps"] == {"equity": 2.0}
    assert written["equity_cluster_cap"] == 2.0
    n = written["n_strategies"]
    assert n == 5
    eq_ws = sum(written["weights"][f"de30eur_auto_20260101_000000_i{i}"] * n for i in range(4))
    assert eq_ws == pytest.approx(2.0)
    assert written["weights"]["eurusd_auto_20260101_000000_i1"] * n == pytest.approx(1.0)


def test_daily_eval_arm_weights_honors_equity_cluster_cap():
    de = _load_daily_eval()
    cfg = de._parse_live_config(
        {"CLUSTER_CAP": "99", "BASE_RISK": "0.006"},
        live_state_raw={"equity_cluster_cap": 6.0},
    )
    assert cfg["cluster_caps"] == {"equity": 6.0}

    eq_sids = [f"nas100usd_auto_20260101_000000_i{i}" for i in range(10)]
    fx_sids = [f"gbpusd_auto_20260101_000000_i{i}" for i in range(10)]
    sids = eq_sids + fx_sids
    w, dep = de._arm_weights(sids, 99.0, portfolio, cluster_caps=cfg["cluster_caps"])
    assert sum(w[s] * len(sids) for s in eq_sids) == pytest.approx(6.0)
    assert sum(w[s] * len(sids) for s in fx_sids) == pytest.approx(10.0)
    assert dep == pytest.approx(16.0 / 20.0)
