"""
Drawdown & Equity-Curve Risk Metrics + Paper-Book Circuit Breaker.

NOTE: Production prop-account risk policy and live circuit breakers live in
`prop_risk_model.py`, `prop_guard.py`, and `fix_runner.py` — NOT here. This
module provides drawdown/Calmar/Ulcer metrics for validation and the
paper-book `DrawdownCircuitBreaker` used by `live_test.py`.
"""

import numpy as np
import pandas as pd
from typing import Dict
from dataclasses import dataclass


# ============================================================================
# MAX DRAWDOWN CIRCUIT BREAKER
# ============================================================================

@dataclass
class DrawdownLimits:
    """Configuration for drawdown circuit breaker."""
    max_drawdown_pct: float = 0.20      # halt if drawdown exceeds 20%
    recovery_threshold_pct: float = 0.10  # resume only if drawdown recovers above 10%
    lookback_days: int = 252            # rolling window for drawdown calc
    min_observations: int = 20          # need at least this many returns


def compute_drawdown_series(returns: pd.Series) -> pd.Series:
    """
    Compute drawdown series from returns.

    Args:
        returns: Period returns (can be cumulative or standalone)

    Returns:
        Drawdown as positive fraction (0.05 = 5% drawdown)
    """
    returns = returns.dropna()
    if len(returns) < 2:
        return pd.Series(0.0, index=returns.index)

    cumulative = (1.0 + returns).cumprod()
    running_max = cumulative.cummax()
    drawdown = (running_max - cumulative) / running_max
    return drawdown


def compute_current_drawdown(returns: pd.Series) -> float:
    """
    Compute the CURRENT drawdown (from peak to latest value).
    Returns 0 if at or above the all-time high.
    """
    returns = returns.dropna()
    if len(returns) < 2:
        return 0.0
    cumulative = (1.0 + returns).cumprod()
    running_max = cumulative.cummax()
    return float((running_max.iloc[-1] - cumulative.iloc[-1]) / running_max.iloc[-1])


def compute_max_drawdown(returns: pd.Series) -> float:
    """Compute the maximum drawdown from a return stream."""
    dd = compute_drawdown_series(returns)
    return float(dd.max()) if len(dd) > 0 else 0.0


class DrawdownCircuitBreaker:
    """
    Monitors rolling drawdown (over `limits.lookback_days`) and halts trading
    when limits are breached.

    States: ACTIVE -> HALTED -> ACTIVE

    Note: when HALTED, feeding shadow/paper strategy returns lets drawdown
    recover naturally (transitioning back to ACTIVE at `recovery_threshold_pct`).
    Flat 0.0 returns do not clear drawdown until the loss ages out of
    `limits.lookback_days` (or never if `lookback_days` is disabled); call
    `reset()` for immediate manual resumption.
    """

    def __init__(self, limits: DrawdownLimits = None):
        self.limits = limits or DrawdownLimits()
        self._state = 'ACTIVE'
        self._returns = []
        self._halt_reason = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_active(self) -> bool:
        return self._state == 'ACTIVE'

    def feed_return(self, ret: float) -> Dict[str, any]:
        """
        Feed a new daily return. Returns dict with state, drawdown, action.

        Returns:
            {'state': str, 'current_drawdown': float, 'action': str, 'reason': str|None}
        """
        self._returns.append(ret)
        window = (self._returns[-self.limits.lookback_days:]
                  if self.limits.lookback_days and self.limits.lookback_days > 0
                  else self._returns)
        rets = pd.Series(window)

        if len(rets) < self.limits.min_observations:
            return {'state': self._state, 'current_drawdown': 0.0, 'action': 'hold', 'reason': None}

        current_dd = compute_current_drawdown(rets)

        if self._state == 'ACTIVE':
            if current_dd >= self.limits.max_drawdown_pct:
                self._state = 'HALTED'
                self._halt_reason = f'drawdown {current_dd:.2%} >= {self.limits.max_drawdown_pct:.0%}'
                return {'state': self._state, 'current_drawdown': current_dd, 'action': 'halt', 'reason': self._halt_reason}
            return {'state': self._state, 'current_drawdown': current_dd, 'action': 'continue', 'reason': None}

        elif self._state == 'HALTED':
            if current_dd <= self.limits.recovery_threshold_pct:
                self._state = 'ACTIVE'
                self._halt_reason = None
                return {'state': self._state, 'current_drawdown': current_dd, 'action': 'resume', 'reason': None}
            return {'state': self._state, 'current_drawdown': current_dd, 'action': 'halted', 'reason': self._halt_reason}

        return {'state': self._state, 'current_drawdown': current_dd, 'action': 'hold', 'reason': None}

    def reset(self):
        self._state = 'ACTIVE'
        self._returns = []
        self._halt_reason = None


# ============================================================================
# EQUITY CURVE RISK METRICS
# ============================================================================

def compute_calmar_ratio(returns: pd.Series, periods_per_year: float = 252.0) -> float:
    """
    Calmar Ratio = annualized geometric return (CAGR) / max drawdown.

    Higher is better. Typical threshold: > 0.5 is acceptable.
    """
    returns = returns.dropna()
    if len(returns) < 2:
        return 0.0

    total_growth = float((1.0 + returns).prod())
    if bool((returns <= -1.0).any()) or total_growth <= 0.0:
        return -1.0
    ann_return = total_growth ** (periods_per_year / len(returns)) - 1.0
    max_dd = compute_max_drawdown(returns)
    if max_dd < 1e-6:
        return 0.0
    return ann_return / max_dd


def compute_ulcer_index(returns: pd.Series) -> float:
    """
    Ulcer Index: measures depth and duration of drawdowns.

    UI = sqrt(mean(drawdown^2))

    Lower is better.
    """
    returns = returns.dropna()
    if len(returns) < 2:
        return 0.0

    dd = compute_drawdown_series(returns)
    return float(np.sqrt(np.mean(dd ** 2)))
