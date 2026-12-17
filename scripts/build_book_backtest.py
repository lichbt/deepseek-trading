#!/usr/bin/env python3
"""Build the historical backtest snapshot for the prop live dashboard.

The backtest is the current PROP book simulated through risk_model_sim on a
$100,000 account with the deployed cTrader sizing config: BASE_RISK * BOOK_SCALE,
FIX_MAXRISK, current portfolio_state weights, cTrader min lots/skip rule, swap +
spread/commission, roll-flat, weekend-flat + Monday re-entry, and the shipped
state decay multipliers. Per-sleeve daily P&L is recorded in dollars from that
same simulation, so the book and sleeve curves reconcile.

Guard is OFF for the history curve: the live prop breaker halts at 80% of the
total-DD limit, which would truncate the backtest at the first 8% drawdown. Live
continuation on the page comes from real broker deals and already carries the
real guard.

Run inside the runner image (it has pandas/numpy/ta and /data/pipeline.db):

    docker exec ctrader-runner python scripts/build_book_backtest.py \
        --out /data/book_backtest.json
"""
import argparse
import json
import math
import os
import pickle
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / 'scripts'):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import oanda_book_simulator as S  # noqa: E402
import risk_model_sim as R  # noqa: E402


def _flag(name, default='1'):
    return os.getenv(name, default).strip().lower() not in ('0', 'false', 'no', 'off', '')


def _scope(flag_name, instruments_env):
    if not _flag(flag_name):
        return 'off'
    return os.getenv(instruments_env, '').strip() or 'all'


def snapshot_from_result(result, start, end, initial_equity=100000.0, meta=None):
    """Turn a risk_model_sim result DataFrame into the compact snapshot payload.

    Per-sleeve dollar P&L is r__sid * day_base (risk_model_sim stores sleeve daily
    P&L as a fraction of the bar-open book equity). Book equity/P&L come straight
    from the simulator's book columns so the book curve stays exact.
    """
    r_cols = {c[3:]: c for c in result.columns if c.startswith('r__')}
    book = []
    sleeves = {sid: [] for sid in r_cols}
    for ts, row in result.iterrows():
        day = pd.Timestamp(ts).strftime('%Y-%m-%d')
        eq = float(row.get('equity', initial_equity))
        pnl = float(row.get('pnl', 0.0))
        if not math.isfinite(eq):
            continue
        if not math.isfinite(pnl):
            pnl = 0.0
        book.append([day, round(eq, 2), round(pnl, 2)])
        day_base = float(row.get('day_base', initial_equity) or initial_equity)
        for sid, col in r_cols.items():
            v = float(row.get(col, 0.0)) * day_base
            if math.isfinite(v) and abs(v) >= 0.005:
                sleeves[sid].append([day, round(v, 2)])
    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'start': start,
        'end': end,
        'initial_equity': float(initial_equity),
        'meta': meta or {},
        'book': book,
        'sleeves': sleeves,
    }


def build(start, end, initial_equity=100000.0, state_path=None, warmup_days=None,
          allow_partial=False, base_risk=None, max_risk=None, halt_fraction=None,
          charge_swap=True, charge_spread=True, monday_reentry=True,
          respect_state_decay=True):
    state_path = state_path or str(ROOT / 'portfolio_state.json')
    warmup_days = int(warmup_days if warmup_days is not None else S.DEFAULT_WARMUP_DAYS)
    base_risk = float(base_risk if base_risk is not None
                      else float(os.getenv('BASE_RISK', '0.005'))
                      * float(os.getenv('BOOK_SCALE', '1')))
    max_risk = float(max_risk if max_risk is not None
                     else os.getenv('FIX_MAXRISK', '0.02'))
    halt_fraction = float(halt_fraction if halt_fraction is not None
                          else os.getenv('PROP_HALT_FRACTION', '0.80'))
    sleeves = S.load_sleeves(start, end, warmup_days, state_path,
                             allow_partial=allow_partial)
    blob = pickle.dumps(sleeves)
    cfg = R.config_from(base_risk, max_risk, halt_fraction, components=())
    roll_flat, weekend_flat = S.live_carry_scopes()
    swap_pct_override = S.historical_swap_pct_override()
    result, summary = R.run(
        cfg, blob, start, end, initial_equity=initial_equity,
        venue='ctrader', skip_min_lot=True, guard=False,
        record_sleeve_pnl=True, charge_swap=charge_swap,
        charge_spread=charge_spread, weekend_flat=weekend_flat,
        roll_flat=roll_flat, monday_reentry=monday_reentry,
        respect_state_decay=respect_state_decay,
        swap_pct_override=swap_pct_override,
    )
    if result.empty:
        raise RuntimeError('no evaluation bars')
    meta = {
        'method': 'risk_model_sim_current_prop_risk_model_100k',
        'base_risk': base_risk,
        'max_risk': max_risk,
        'halt_fraction': halt_fraction,
        'venue': 'ctrader',
        'guard': False,
        'charge_swap': charge_swap,
        'charge_spread': charge_spread,
        'weekend_flat': weekend_flat,
        'roll_flat': roll_flat,
        'monday_reentry': monday_reentry,
        'respect_state_decay': respect_state_decay,
        'swap_pct_override': swap_pct_override,
        'sleeves': sorted(s.sid for s in sleeves),
        'summary': {k: summary.get(k) for k in
                    ('bars', 'end_equity', 'total_return', 'sharpe', 'max_dd',
                     'worst_day_close', 'entries')},
    }
    return snapshot_from_result(result, start, end, initial_equity, meta)


def write_snapshot(payload, out):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, separators=(',', ':')))
    tmp.replace(out)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--start', default='2020-08-01')
    ap.add_argument('--end',
                    default=(datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat())
    ap.add_argument('--initial-equity', type=float, default=100000.0)
    ap.add_argument('--state', default=str(ROOT / 'portfolio_state.json'))
    ap.add_argument('--warmup-days', type=int, default=None)
    ap.add_argument('--allow-partial', action='store_true')
    ap.add_argument('--risk', type=float, default=None)
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    payload = build(a.start, a.end, a.initial_equity, a.state,
                    warmup_days=a.warmup_days, allow_partial=a.allow_partial,
                    base_risk=a.risk)
    path = write_snapshot(payload, a.out)
    print('wrote %s | %d bars | %d sleeves | %s -> %s'
          % (path, len(payload['book']), len(payload['sleeves']),
             a.start, a.end))


if __name__ == '__main__':
    main()
