"""Tests for risk.py."""

import pytest
import numpy as np
import pandas as pd

import risk


def _pos_returns(n=252, seed=42):
    """Generate positively-skewed return series."""
    rng = np.random.default_rng(seed)
    return pd.Series(rng.normal(0.001, 0.02, n))


class TestDrawdown:
    def test_max_drawdown_positive(self):
        rets = pd.Series([0.01, 0.02, -0.05, 0.01])
        dd_val = risk.compute_max_drawdown(rets)
        assert dd_val > 0

    def test_max_drawdown_zero_on_flat_up(self):
        rets = pd.Series([0.01, 0.02, 0.01, 0.005])
        dd_val = risk.compute_max_drawdown(rets)
        assert dd_val == pytest.approx(0.0, abs=0.01)


class TestDrawdownCircuitBreaker:
    def test_active_by_default(self):
        cb = risk.DrawdownCircuitBreaker()
        assert cb.is_active

    def test_trigger_on_big_loss(self):
        cb = risk.DrawdownCircuitBreaker(
            risk.DrawdownLimits(max_drawdown_pct=0.05, min_observations=5)
        )
        for _ in range(20):
            cb.feed_return(0.001)
        result = cb.feed_return(-0.10)
        assert result['action'] == 'halt'
        assert not cb.is_active

    def test_no_trigger_on_small_loss(self):
        cb = risk.DrawdownCircuitBreaker(
            risk.DrawdownLimits(max_drawdown_pct=0.5)
        )
        for _ in range(20):
            cb.feed_return(0.001)
        result = cb.feed_return(-0.02)
        assert result['action'] == 'continue'
        assert cb.is_active

    def test_recovery(self):
        cb = risk.DrawdownCircuitBreaker(
            risk.DrawdownLimits(
                max_drawdown_pct=0.05,
                recovery_threshold_pct=0.02,
                min_observations=5
            )
        )
        for _ in range(20):
            cb.feed_return(0.001)
        cb.feed_return(-0.10)  # trigger halt
        assert not cb.is_active
        for _ in range(10):
            result = cb.feed_return(0.02)
        assert result['action'] in ('resume', 'continue')
        assert cb.is_active

    def test_reset(self):
        cb = risk.DrawdownCircuitBreaker(
            risk.DrawdownLimits(max_drawdown_pct=0.05, min_observations=5)
        )
        for _ in range(20):
            cb.feed_return(0.001)
        cb.feed_return(-0.10)
        assert not cb.is_active
        cb.reset()
        assert cb.is_active


class TestEquityCurveMetrics:
    def test_calmar_ratio(self):
        # Deterministic series with genuine positive compounded return and a drawdown
        rets = pd.Series([0.01, -0.005, 0.015, -0.002] * 60)
        calmar = risk.compute_calmar_ratio(rets)
        assert calmar > 0

    def test_ulcer_index(self):
        rets = _pos_returns()
        ui = risk.compute_ulcer_index(rets)
        assert ui > 0
