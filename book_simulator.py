#!/usr/bin/env python3
"""Canonical cTrader prop-book simulator entry point.

Unifies the cTrader cost card (`ctrader_costs`), sleeve loading/sizing
(`oanda_book_simulator`), and account-aware guarded replay
(`scripts/risk_model_sim`) under a single cTrader-first module and CLI.

Legacy callers importing `oanda_book_simulator` or running
`scripts/risk_model_sim.py` continue to work unchanged.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent
_SCRIPTS = _REPO / 'scripts'
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import ctrader_costs as costs  # noqa: E402
from ctrader_costs import (  # noqa: E402
    CTRADER_COMMISSION,
    SWAP_DERIVED,
    SWAP_PCT_NOTIONAL_DAY,
    SWAP_PER_UNIT_DAY,
    SWAP_SEVEN_DAY_NO_TRIPLE,
    SWAP_SEVEN_DAY_PLUS_TRIPLE,
    TEE_SWAP_FREE,
    commission,
    half_spread,
    is_commission_costed,
    is_swap_costed,
    load_broker_cost_card,
    swap_charge,
)
from oanda_book_simulator import (  # noqa: E402
    DEFAULT_WARMUP_DAYS,
    INDICES,
    MAX_RISK,
    RISK,
    SELECTIVE_FLAT,
    Sleeve,
    historical_swap_pct_override,
    live_carry_scopes,
    load_sleeves,
    roll_flat_scope,
    simulate,
    weekend_flat_scope,
)
import risk_model_sim as _rms  # noqa: E402

config_from = _rms.config_from
run = _rms.run
check_baseline = _rms.check_baseline


def main():
    return _rms.main()


__all__ = [
    'costs',
    'CTRADER_COMMISSION', 'SWAP_DERIVED', 'SWAP_PCT_NOTIONAL_DAY',
    'SWAP_PER_UNIT_DAY', 'SWAP_SEVEN_DAY_NO_TRIPLE',
    'SWAP_SEVEN_DAY_PLUS_TRIPLE', 'TEE_SWAP_FREE',
    'commission', 'half_spread', 'is_commission_costed', 'is_swap_costed',
    'load_broker_cost_card', 'swap_charge',
    'DEFAULT_WARMUP_DAYS', 'INDICES', 'MAX_RISK', 'RISK', 'SELECTIVE_FLAT',
    'Sleeve', 'historical_swap_pct_override', 'live_carry_scopes',
    'load_sleeves', 'roll_flat_scope', 'simulate', 'weekend_flat_scope',
    'config_from', 'run', 'check_baseline', 'main',
]


if __name__ == '__main__':
    main()
